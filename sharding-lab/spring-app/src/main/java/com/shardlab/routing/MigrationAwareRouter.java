package com.shardlab.routing;

import com.fasterxml.jackson.databind.JsonNode;
import com.fasterxml.jackson.databind.ObjectMapper;
import jakarta.annotation.PostConstruct;
import com.shardlab.config.ShardProperties;
import org.springframework.beans.factory.annotation.Value;
import org.springframework.stereotype.Component;

import java.io.IOException;
import java.nio.file.Files;
import java.nio.file.Path;
import java.nio.file.Paths;
import java.util.ArrayList;
import java.util.LinkedHashMap;
import java.util.List;
import java.util.Map;
import java.util.Set;

/**
 * マイグレーションを認識するルータ。
 *
 * コーディネータ CLI が config/migration_state.json を書き換えたら、アプリは<b>再起動なしで</b>追従する。
 * 無停止リシャーディングなのに、状態を変えるたびにアプリを落とすのでは意味がないからだ。
 * （本番では etcd / Consul の watch を使う。原理は同じだ:
 *  ルーティングトポロジはコードではなく、ランタイムに変わる設定である）
 *
 * <p>要となる規則:
 * <ul>
 *   <li>readShard(key)   : 読むときに見るべきシャード（常に 1 つ）</li>
 *   <li>writeShards(key) : 書くときに記録すべきシャードの一覧（1 つまたは 2 つ）</li>
 * </ul>
 * writeShards の最初の要素は<b>常に</b> readShard と同じ。
 * INSERT のときこのシャードで AUTO_INCREMENT の id を作り、残りへ複製するからであり、
 * 今書いたデータをすぐ読むときに必ず見つけられなければならないからだ。
 */
@Component
public class MigrationAwareRouter {

    public static final String STEADY = "STEADY";
    public static final String DUAL_WRITE = "DUAL_WRITE";
    public static final String VERIFIED = "VERIFIED";
    public static final String CUTOVER = "CUTOVER";
    public static final String COMPLETED = "COMPLETED";

    private static final Set<String> READ_FROM_V2 = Set.of(CUTOVER, COMPLETED);
    private static final Set<String> WRITE_BOTH = Set.of(DUAL_WRITE, VERIFIED, CUTOVER);

    private final ObjectMapper objectMapper = new ObjectMapper();
    private final Path statePath;
    private final long pollIntervalMillis;
    private final List<String> fallbackShards;
    private final int fallbackVirtualNodes;

    /**
     * ルーティング状態の全体を 1 つの不変オブジェクトに束ねる。
     * 個別の volatile フィールドに分けると、リロードがフィールドを 1 つずつ更新する間に、
     * 読み手が「state=CUTOVER なのに ringV2 は前のもの」のような裂けた組み合わせを見てしまう。
     * スナップショットの参照 1 つだけをアトミックに差し替えれば、読み手は常に一貫した組み合わせを見る。
     */
    record Snapshot(String state, ConsistentHashRing ringV1, ConsistentHashRing ringV2,
                    List<String> v1Shards, List<String> v2Shards) {}

    private volatile Snapshot snap =
            new Snapshot(STEADY, null, null, List.of(), List.of());
    private volatile long lastModified = -1L;
    private final java.util.concurrent.atomic.AtomicLong lastCheck =
            new java.util.concurrent.atomic.AtomicLong(0L);

    /**
     * ShardProperties を注入してもらう。
     * List&lt;String&gt; を直接注入させると、Spring が「すべての String Bean の一覧」と解釈する余地があり、
     * 注入が曖昧になる。設定オブジェクトを受け取って、ここで id を取り出すほうが安全だ。
     */
    public MigrationAwareRouter(
            ShardProperties shardProperties,
            @Value("${app.migration.state-path:../config/migration_state.json}") String statePath,
            @Value("${app.migration.poll-interval-ms:2000}") long pollIntervalMillis) {
        String override = System.getenv("MIGRATION_STATE");
        this.statePath = Paths.get(override != null ? override : statePath);
        this.pollIntervalMillis = pollIntervalMillis;
        this.fallbackShards = shardProperties.shards().stream()
                .map(ShardProperties.ShardDef::id).toList();
        this.fallbackVirtualNodes =
                shardProperties.ring() != null ? shardProperties.ring().virtualNodes() : 150;
    }

    @PostConstruct
    public void init() {
        reload(true);
    }

    // ---------------- ルーティング ---------------- //
    public String readShard(Object key) {
        maybeReload();
        Snapshot s = snap;  // 一度読んでローカル変数へ -> 一貫した組み合わせを保証する
        if (READ_FROM_V2.contains(s.state()) && s.ringV2() != null) {
            return s.ringV2().resolve(String.valueOf(key));
        }
        return s.ringV1().resolve(String.valueOf(key));
    }

    public List<String> writeShards(Object key) {
        maybeReload();
        Snapshot s = snap;
        String primary = READ_FROM_V2.contains(s.state()) && s.ringV2() != null
                ? s.ringV2().resolve(String.valueOf(key)) : s.ringV1().resolve(String.valueOf(key));
        if (!WRITE_BOTH.contains(s.state()) || s.ringV2() == null) {
            return List.of(primary);
        }
        ConsistentHashRing other = READ_FROM_V2.contains(s.state()) ? s.ringV1() : s.ringV2();
        String secondary = other.resolve(String.valueOf(key));
        return secondary.equals(primary) ? List.of(primary) : List.of(primary, secondary);
    }

    /** いまトラフィックを受けているシャードの一覧（管理画面用） */
    public List<String> activeShards() {
        maybeReload();
        Snapshot s = snap;
        return s.v2Shards().isEmpty() ? s.v1Shards() : s.v2Shards();
    }

    public Map<String, Object> info() {
        maybeReload();
        Snapshot s = snap;
        Map<String, Object> m = new LinkedHashMap<>();
        m.put("state", s.state());
        m.put("ringV1", s.v1Shards());
        m.put("ringV2", s.v2Shards().isEmpty() ? null : s.v2Shards());
        m.put("readsFrom", READ_FROM_V2.contains(s.state()) ? "ring_v2" : "ring_v1");
        m.put("dualWrite", WRITE_BOTH.contains(s.state()) && s.ringV2() != null);
        return m;
    }

    // ---------------- 内部 ---------------- //
    private void maybeReload() {
        long now = System.currentTimeMillis();
        long prev = lastCheck.get();
        if (now - prev < pollIntervalMillis) return;
        // CAS に成功した 1 スレッドだけがリロードする。残りは既存のスナップショットでサービスを続ける。
        if (!lastCheck.compareAndSet(prev, now)) return;
        reload(false);
    }

    private synchronized void reload(boolean force) {
        try {
            if (!Files.exists(statePath)) {
                if (force) applyFallback();
                return;
            }
            long mtime = Files.getLastModifiedTime(statePath).toMillis();
            if (!force && mtime == lastModified) return;

            JsonNode root;
            try {
                root = objectMapper.readTree(statePath.toFile());
            } catch (IOException parseError) {
                // コーディネータがファイルを書き込み中かもしれない -> 次のポーリングで再試行
                return;
            }

            // すべてローカルに作ってから検証し、最後にスナップショット 1 つだけを差し替える。
            // 途中で何が失敗しても、既存のスナップショットがそのまま保たれる。
            String newState = root.path("state").asText(STEADY);

            JsonNode v1 = root.path("ring_v1");
            List<String> newV1 = toList(v1.path("shards"));
            if (newV1.isEmpty()) {
                // 有効な JSON だが中身が空（書き込み途中など）。既存の状態を保つ。
                return;
            }
            ConsistentHashRing newRingV1 =
                    new ConsistentHashRing(newV1, v1.path("virtual_nodes").asInt(150));

            List<String> newV2 = List.of();
            ConsistentHashRing newRingV2 = null;
            JsonNode v2 = root.path("ring_v2");
            if (v2 != null && !v2.isNull() && !v2.isMissingNode()) {
                newV2 = toList(v2.path("shards"));
                if (newV2.isEmpty()) return;  // v2 が宣言されているのに空 -> 不完全なファイル
                newRingV2 = new ConsistentHashRing(newV2, v2.path("virtual_nodes").asInt(150));
            }
            // dual-write / cutover 状態なのに v2 のリングが無いのは矛盾 -> 反映を拒否
            if (WRITE_BOTH.contains(newState) && newRingV2 == null) return;
            if (READ_FROM_V2.contains(newState) && newRingV2 == null) return;

            lastModified = mtime;
            this.snap = new Snapshot(newState, newRingV1, newRingV2, newV1, newV2);
        } catch (IOException e) {
            if (force) applyFallback();
        }
    }

    private void applyFallback() {
        this.snap = new Snapshot(STEADY,
                new ConsistentHashRing(fallbackShards, fallbackVirtualNodes), null,
                fallbackShards, List.of());
    }

    private static List<String> toList(JsonNode arr) {
        List<String> out = new ArrayList<>();
        arr.forEach(n -> out.add(n.asText()));
        return List.copyOf(out);
    }
}
