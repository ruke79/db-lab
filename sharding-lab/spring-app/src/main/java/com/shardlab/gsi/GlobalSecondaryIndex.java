package com.shardlab.gsi;

import com.shardlab.resilience.CircuitBreaker;
import com.shardlab.routing.MigrationAwareRouter;
import com.shardlab.routing.ShardExecutor;
import org.slf4j.Logger;
import org.slf4j.LoggerFactory;
import org.springframework.jdbc.core.JdbcTemplate;
import org.springframework.stereotype.Component;

import java.util.List;
import java.util.Optional;

/**
 * グローバルセカンダリインデックス（GSI）— Python app/gsi.py の Spring への移植。
 *
 * <p>order_id -&gt; customer_id のマッピングを管理する。マッピングも order_id でシャーディング
 * されるので、「マッピングがどのシャードにあるか」は order_id をリングに入れて決める（循環はしない）。
 *
 * <pre>
 *   order_id --[マッピングのリング]--> マッピングシャードで customer_id を得る
 *            --[注文のリング]------> 注文シャードで実際の orders 行
 * </pre>
 *
 * 詳しい設計は GLOBAL_SECONDARY_INDEX.md を参照。
 */
@Component
public class GlobalSecondaryIndex {

    private static final Logger log = LoggerFactory.getLogger(GlobalSecondaryIndex.class);

    private static final String INSERT_MAPPING =
            "INSERT INTO order_index (order_id, customer_id) VALUES (?, ?) "
                    + "ON DUPLICATE KEY UPDATE customer_id = VALUES(customer_id)";

    private static final String LOOKUP_MAPPING =
            "SELECT customer_id FROM order_index WHERE order_id = ?";

    private static final String LOG_INDEX_REPAIR =
            "INSERT INTO index_repair_log (order_id, customer_id, target_shard, reason) "
                    + "VALUES (?, ?, ?, ?) ON DUPLICATE KEY UPDATE reason = VALUES(reason)";

    private final JdbcTemplate jdbcTemplate;
    private final MigrationAwareRouter router;
    private final CircuitBreaker.Registry breakers;

    public GlobalSecondaryIndex(JdbcTemplate jdbcTemplate, MigrationAwareRouter router,
                                CircuitBreaker.Registry breakers) {
        this.jdbcTemplate = jdbcTemplate;
        this.router = router;
        this.breakers = breakers;
    }

    /**
     * マッピングが保存されるシャードを決める。
     * order_id をリングに入れる — 循環依存を解く要。
     * このシャードは注文の原本シャード（customer_id 基準）と違うことがある — それが正常。
     */
    public String mappingShard(long orderId) {
        return router.readShard(orderId);
    }

    /**
     * マッピングを書く。失敗したら復旧ログに残し、対象シャードを Optional で返す（例外は伝播させない）。
     *
     * @param orderPrimaryShard 注文が無事に書かれたシャード。復旧ログはここに残す。
     * @return 失敗ならマッピング対象のシャード（復旧が必要）、成功なら empty
     */
    public Optional<String> put(long orderId, long customerId, String orderPrimaryShard) {
        // ★ リシャーディング対応: マッピングも writeShards(order_id) で両方に書く（設計文書を参照）。
        String firstFailed = null;
        for (String target : router.writeShards(orderId)) {
            try {
                ShardExecutor.runOn(target, breakers, () ->
                        jdbcTemplate.update(INSERT_MAPPING, orderId, customerId));
            } catch (RuntimeException e) {
                log.warn("mapping write failed order_id={} target={}: {}", orderId, target, e.toString());
                logRepair(orderPrimaryShard, orderId, customerId, target, e.toString());
                if (firstFailed == null) firstFailed = target;
            }
        }
        return Optional.ofNullable(firstFailed);
    }

    private void logRepair(String logShard, long orderId, long customerId,
                           String target, String reason) {
        try {
            String r = reason.length() > 250 ? reason.substring(0, 250) : reason;
            ShardExecutor.runOn(logShard, breakers, () ->
                    jdbcTemplate.update(LOG_INDEX_REPAIR, orderId, customerId, target, r));
        } catch (RuntimeException e) {
            log.error("failed to write mapping repair log! order_id={}: {}", orderId, e.toString());
        }
    }

    /** order_id から customer_id を引く（マッピングのリングを 1 回参照）。 */
    public Optional<Long> resolveCustomer(long orderId) {
        String target = mappingShard(orderId);
        List<Long> found = ShardExecutor.runOn(target, breakers, () ->
                jdbcTemplate.query(LOOKUP_MAPPING,
                        (rs, n) -> rs.getLong("customer_id"), orderId));
        return found.isEmpty() ? Optional.empty() : Optional.of(found.get(0));
    }

    /**
     * order_id -&gt; (customer_id, 注文シャード)。
     * マッピングのリングで customer_id、注文のリングで注文シャード。マッピングが無ければ empty。
     */
    public Optional<Routed> routeOrderId(long orderId) {
        return resolveCustomer(orderId).map(customerId ->
                new Routed(customerId, router.readShard(customerId)));
    }

    public long pendingRepairs(String shardId) {
        Long n = ShardExecutor.runOn(shardId, breakers, () ->
                jdbcTemplate.queryForObject(
                        "SELECT count(*) FROM index_repair_log WHERE repaired_at IS NULL",
                        Long.class));
        return n == null ? 0 : n;
    }

    /** 復旧ログを再生して、欠けたマッピングを埋める。再実行しても安全（冪等）。 */
    public RepairResult repair(List<String> shardIds) {
        int repaired = 0;
        int failed = 0;
        for (String source : shardIds) {
            try {
                List<java.util.Map<String, Object>> rows = ShardExecutor.runOn(source, breakers, () ->
                        jdbcTemplate.queryForList(
                                "SELECT id, order_id, customer_id, target_shard "
                                        + "FROM index_repair_log WHERE repaired_at IS NULL ORDER BY id"));

                java.util.List<Long> done = new java.util.ArrayList<>();
                for (java.util.Map<String, Object> row : rows) {
                    long logId = ((Number) row.get("id")).longValue();
                    long orderId = ((Number) row.get("order_id")).longValue();
                    long customerId = ((Number) row.get("customer_id")).longValue();
                    String target = (String) row.get("target_shard");
                    try {
                        ShardExecutor.runOn(target, breakers, () ->
                                jdbcTemplate.update(INSERT_MAPPING, orderId, customerId));
                        done.add(logId);
                        repaired++;
                    } catch (RuntimeException e) {
                        failed++;
                    }
                }
                if (!done.isEmpty()) {
                    String ph = String.join(",", done.stream().map(x -> "?").toList());
                    Object[] args = done.toArray();
                    ShardExecutor.runOn(source, breakers, () ->
                            jdbcTemplate.update(
                                    "UPDATE index_repair_log SET repaired_at = NOW() WHERE id IN (" + ph + ")",
                                    args));
                }
            } catch (RuntimeException e) {
                log.warn("mapping repair could not reach {}: {}", source, e.toString());
            }
        }
        return new RepairResult(repaired, failed);
    }

    public record Routed(long customerId, String orderShard) {}

    public record RepairResult(int repaired, int failed) {}
}
