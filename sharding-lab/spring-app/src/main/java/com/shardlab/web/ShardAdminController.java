package com.shardlab.web;

import com.shardlab.repository.OrderRepository;
import com.shardlab.backup.WriteFence;
import com.shardlab.gsi.GlobalSecondaryIndex;
import com.shardlab.resilience.CircuitBreaker;
import com.shardlab.routing.MigrationAwareRouter;
import org.springframework.http.ResponseEntity;
import org.springframework.web.bind.annotation.ExceptionHandler;
import org.springframework.web.bind.annotation.GetMapping;
import org.springframework.web.bind.annotation.PostMapping;
import org.springframework.web.bind.annotation.RestController;

import java.util.LinkedHashMap;
import java.util.List;
import java.util.Map;

@RestController
public class ShardAdminController {

    private final OrderRepository orderRepository;
    private final MigrationAwareRouter router;
    private final CircuitBreaker.Registry breakers;
    private final GlobalSecondaryIndex gsi;
    private final WriteFence fence;

    public ShardAdminController(OrderRepository orderRepository, MigrationAwareRouter router,
                                CircuitBreaker.Registry breakers, GlobalSecondaryIndex gsi,
                                WriteFence fence) {
        this.orderRepository = orderRepository;
        this.router = router;
        this.breakers = breakers;
        this.gsi = gsi;
        this.fence = fence;
    }

    /** 各シャードに実際どれだけのデータがあるか */
    @GetMapping("/api/admin/distribution")
    public Map<String, Long> distribution() {
        Map<String, Long> result = new LinkedHashMap<>();
        for (String shardId : router.activeShards()) {
            result.put(shardId, orderRepository.countInShard(shardId));
        }
        return result;
    }

    /** 現在のリシャーディング状態（コーディネータが変えれば再起動なしで反映される） */
    @GetMapping("/api/admin/migration")
    public Map<String, Object> migration() {
        return router.info();
    }

    /** シャードごとのサーキットブレーカの状態 — どのシャードが隔離されたかを確認する */
    @GetMapping("/api/admin/circuits")
    public Map<String, Object> circuits() {
        return breakers.snapshot();
    }

    /** シャードごとの未復旧 dual-write 項目数。cutover の前に 0 でなければならない。 */
    @GetMapping("/api/admin/repairs")
    public Map<String, Object> repairs() {
        Map<String, Object> out = new LinkedHashMap<>();
        for (String shardId : router.activeShards()) {
            try {
                out.put(shardId, orderRepository.pendingRepairs(shardId));
            } catch (RuntimeException e) {
                out.put(shardId, "ERROR: " + e.getClass().getSimpleName());
            }
        }
        return out;
    }

    /** 現在の書き込みフェンスの状態（バックアップ中かどうかの確認用）。 */
    @GetMapping("/api/admin/fence")
    public Map<String, Object> fenceStatus() {
        return fence.info();
    }

    /**
     * フェンスはエラーではなくバックプレッシャだ。503 + Retry-After で応答して再試行を促す
     * （4xx を返すとクライアントは諦めてしまう）。
     */
    @ExceptionHandler(WriteFence.WriteFencedException.class)
    public ResponseEntity<Map<String, Object>> handleFenced(WriteFence.WriteFencedException e) {
        Map<String, Object> body = new LinkedHashMap<>();
        body.put("error", "write_fenced");
        body.put("message", e.getMessage());
        body.put("fenceId", e.getFenceId());
        return ResponseEntity.status(503)
                .header("Retry-After", String.valueOf(Math.max(1, (long) Math.ceil(e.getRetryAfterSeconds()))))
                .body(body);
    }

    /** シャードごとの未復旧マッピング数。 */
    @GetMapping("/api/admin/index-repairs")
    public Map<String, Object> indexRepairs() {
        Map<String, Object> out = new LinkedHashMap<>();
        for (String shardId : router.activeShards()) {
            try {
                out.put(shardId, gsi.pendingRepairs(shardId));
            } catch (RuntimeException e) {
                out.put(shardId, "ERROR: " + e.getClass().getSimpleName());
            }
        }
        return out;
    }

    /** 未復旧のマッピングを再生する。 */
    @PostMapping("/api/admin/index-repairs/run")
    public GlobalSecondaryIndex.RepairResult runIndexRepairs() {
        return gsi.repair(router.activeShards());
    }

    /**
     * シャードごとの状態を個別に報告する。
     *
     * <p>重要: シャードが 1 つ死んだからといって全体を DOWN と報告してはいけない。
     * ロードバランサが無事なアプリインスタンスまで全部外してしまい、残りの顧客まで
     * サービスを受けられなくなる。障害を自分で広げることになる。
     */
    @GetMapping("/api/admin/health")
    public Map<String, Object> health() {
        List<String> shards = router.activeShards();
        Map<String, String> perShard = new LinkedHashMap<>();
        int healthy = 0;
        for (String sid : shards) {
            try {
                orderRepository.countInShard(sid);
                perShard.put(sid, "UP");
                healthy++;
            } catch (RuntimeException e) {
                perShard.put(sid, "DOWN (" + e.getClass().getSimpleName() + ")");
            }
        }
        Map<String, Object> out = new LinkedHashMap<>();
        out.put("status", healthy > 0 ? "UP" : "DOWN");
        out.put("degraded", healthy < shards.size());
        out.put("healthyShards", healthy + "/" + shards.size());
        out.put("shards", perShard);
        return out;
    }
}
