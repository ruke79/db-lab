package com.shardlab.backup;

import com.fasterxml.jackson.databind.JsonNode;
import com.fasterxml.jackson.databind.ObjectMapper;
import org.slf4j.Logger;
import org.slf4j.LoggerFactory;
import org.springframework.beans.factory.annotation.Value;
import org.springframework.stereotype.Component;

import java.nio.file.Files;
import java.nio.file.Path;
import java.nio.file.Paths;
import java.util.LinkedHashMap;
import java.util.Map;
import java.util.concurrent.atomic.AtomicLong;

/**
 * 書き込みフェンス — Python app/fence.py の Spring への移植。
 *
 * <p>バックアップコーディネータが全シャードでスナップショットを同時に固定する短い瞬間
 * （1〜3 秒）だけ書き込みを止める。読み取りは引き続き許す。設計の背景は CONSISTENT_BACKUP.md を参照。
 *
 * <p><b>3 つのアプリがすべてこのフェンスを守らなければならない。</b>1 つでも無視すれば
 * コーディネータの静止確認（quiescence check）が失敗し、バックアップは中断される。
 * それが安全な失敗だ — 静かに壊れたバックアップを作るよりましだ。
 *
 * <p>要となる安全弁: <b>TTL の自動失効</b>。コーディネータが死んでも expires_at を過ぎれば
 * アプリがフェンスを無視するので、バックアップのためにサービスを永久に止めることはない（lease パターン）。
 */
@Component
public class WriteFence {

    private static final Logger log = LoggerFactory.getLogger(WriteFence.class);

    /** フェンス状態のスナップショット。ルータと同じ不変オブジェクト差し替えのパターン。 */
    private record Snapshot(boolean fenced, String fenceId, long expiresAtMillis) {}

    private final Path statePath;
    private final long pollIntervalMillis;
    private final ObjectMapper objectMapper = new ObjectMapper();

    private volatile Snapshot snap = new Snapshot(false, "", 0L);
    private volatile long lastModified = -1L;
    private final AtomicLong lastCheck = new AtomicLong(0L);

    public WriteFence(
            @Value("${shardlab.fence.state-path:../config/fence_state.json}") String path,
            @Value("${shardlab.fence.poll-interval-millis:250}") long pollIntervalMillis) {
        this.statePath = Paths.get(path);
        this.pollIntervalMillis = pollIntervalMillis;
    }

    private void maybeReload() {
        long now = System.currentTimeMillis();
        long prev = lastCheck.get();
        if (now - prev < pollIntervalMillis) return;
        if (!lastCheck.compareAndSet(prev, now)) return;  // リロードするのは 1 スレッドだけ
        reload();
    }

    private void reload() {
        try {
            if (!Files.exists(statePath)) {
                this.snap = new Snapshot(false, "", 0L);
                this.lastModified = -1L;
                return;
            }
            long mtime = Files.getLastModifiedTime(statePath).toMillis();
            if (mtime == lastModified) return;

            JsonNode root;
            try {
                root = objectMapper.readTree(statePath.toFile());
            } catch (Exception parseError) {
                return;  // コーディネータが書き込み中 -> 次のポーリングで再試行
            }
            this.lastModified = mtime;
            // Python 側は秒単位で記録するのでミリ秒へ変換する（単位の食い違いに注意）。
            long expiresMillis = (long) (root.path("expires_at").asDouble(0.0) * 1000.0);
            this.snap = new Snapshot(
                    root.path("fenced").asBoolean(false),
                    root.path("fence_id").asText(""),
                    expiresMillis);
        } catch (Exception e) {
            log.debug("could not read fence state: {}", e.toString());
        }
    }

    /** 書き込み経路の入口で呼ぶ。フェンス中なら例外を投げる。 */
    public void check() {
        maybeReload();
        Snapshot s = snap;
        if (!s.fenced()) return;
        long remaining = s.expiresAtMillis() - System.currentTimeMillis();
        if (remaining <= 0) return;  // ★ 失効したフェンスは通過させる
        throw new WriteFencedException(remaining / 1000.0, s.fenceId());
    }

    public boolean isFenced() {
        maybeReload();
        Snapshot s = snap;
        return s.fenced() && System.currentTimeMillis() < s.expiresAtMillis();
    }

    public Map<String, Object> info() {
        maybeReload();
        Snapshot s = snap;
        boolean active = s.fenced() && System.currentTimeMillis() < s.expiresAtMillis();
        Map<String, Object> m = new LinkedHashMap<>();
        m.put("fenced", active);
        m.put("fenceId", active ? s.fenceId() : null);
        m.put("expiresInSeconds", active
                ? Math.round((s.expiresAtMillis() - System.currentTimeMillis()) / 100.0) / 10.0 : 0);
        m.put("staleFencePresent", s.fenced() && !active);
        return m;
    }

    /** 書き込みが一時的に遮断された状態。コントローラが 503 + Retry-After に変換する。 */
    public static class WriteFencedException extends RuntimeException {
        private final double retryAfterSeconds;
        private final String fenceId;

        public WriteFencedException(double retryAfterSeconds, String fenceId) {
            super(String.format("backup snapshot in progress (fence=%s); retry in %.1fs",
                    fenceId, retryAfterSeconds));
            this.retryAfterSeconds = Math.max(0.1, retryAfterSeconds);
            this.fenceId = fenceId;
        }

        public double getRetryAfterSeconds() { return retryAfterSeconds; }

        public String getFenceId() { return fenceId; }
    }
}
