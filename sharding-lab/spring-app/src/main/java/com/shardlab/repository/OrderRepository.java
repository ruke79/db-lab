package com.shardlab.repository;

import com.shardlab.domain.Order;
import com.shardlab.backup.WriteFence;
import com.shardlab.gsi.GlobalSecondaryIndex;
import com.shardlab.resilience.CircuitBreaker;
import com.shardlab.routing.MigrationAwareRouter;
import com.shardlab.routing.ShardExecutor;
import org.slf4j.Logger;
import org.slf4j.LoggerFactory;
import org.springframework.jdbc.core.JdbcTemplate;
import org.springframework.jdbc.support.GeneratedKeyHolder;
import org.springframework.jdbc.support.KeyHolder;
import org.springframework.stereotype.Repository;

import java.sql.PreparedStatement;
import java.sql.Statement;
import java.util.ArrayList;
import java.util.List;
import java.util.Optional;

@Repository
public class OrderRepository {

    private static final String COLUMNS =
            "id, customer_id, order_date, region, amount, status, created_at";

    /** 副シャードへ id を保ったまま複製する。再試行にも安全なよう upsert にしてある。 */
    private static final String REPLICATE =
            "INSERT INTO orders (" + COLUMNS + ") VALUES (?, ?, ?, ?, ?, ?, ?) "
                    + "ON DUPLICATE KEY UPDATE "
                    + "customer_id = VALUES(customer_id), order_date = VALUES(order_date), "
                    + "region = VALUES(region), amount = VALUES(amount), status = VALUES(status)";

    private static final Logger log = LoggerFactory.getLogger(OrderRepository.class);

    private static final String LOG_REPAIR =
            "INSERT INTO dual_write_repair_log (order_id, customer_id, target_shard, reason) "
                    + "VALUES (?, ?, ?, ?) ON DUPLICATE KEY UPDATE reason = VALUES(reason)";

    private final JdbcTemplate jdbcTemplate;
    private final MigrationAwareRouter router;
    private final CircuitBreaker.Registry breakers;
    private final GlobalSecondaryIndex gsi;
    private final WriteFence fence;

    public OrderRepository(JdbcTemplate jdbcTemplate, MigrationAwareRouter router,
                           CircuitBreaker.Registry breakers, GlobalSecondaryIndex gsi,
                           WriteFence fence) {
        this.jdbcTemplate = jdbcTemplate;
        this.router = router;
        this.breakers = breakers;
        this.gsi = gsi;
        this.fence = fence;
    }

    /** この customer_id を読むときに見るべきシャード */
    public String resolveShard(Long customerId) {
        return router.readShard(customerId);
    }

    /** この customer_id を書くときに記録すべきシャードの一覧（dual-write なら 2 つ） */
    public List<String> writeTargets(Long customerId) {
        return router.writeShards(customerId);
    }

    /**
     * dual-write 区間では 2 つのシャードに同じ行を書く。
     *
     * 順序が重要だ:
     *   1) 主シャード（= 読み取り先）へ先に INSERT して AUTO_INCREMENT の id を確定する
     *   2) その id をそのまま指定して副シャードへ複製する
     * 主シャードを読み取り先と一致させてこそ、今書いたデータをすぐ読むときに必ず見つけられる。
     */
    public Order.CreateResult insert(Order.CreateRequest req) {
        // バックアップのスナップショット固定中なら、書き込みを一時的に拒否する（読み取りは引き続き許す）
        fence.check();
        List<String> targets = writeTargets(req.customerId());
        String primary = targets.get(0);

        Order written = ShardExecutor.runOn(primary, breakers, () -> {
            KeyHolder keyHolder = new GeneratedKeyHolder();
            jdbcTemplate.update(con -> {
                PreparedStatement ps = con.prepareStatement(
                        "INSERT INTO orders (customer_id, order_date, region, amount, status) "
                                + "VALUES (?, ?, ?, ?, ?)",
                        Statement.RETURN_GENERATED_KEYS);
                ps.setLong(1, req.customerId());
                ps.setObject(2, req.orderDate());
                ps.setString(3, req.region());
                ps.setBigDecimal(4, req.amount());
                ps.setString(5, req.status());
                return ps;
            }, keyHolder);
            long id = keyHolder.getKey().longValue();
            return jdbcTemplate.queryForObject(
                    "SELECT " + COLUMNS + " FROM orders WHERE id = ?",
                    (rs, n) -> mapRow(rs), id);
        });

        List<String> replicated = new ArrayList<>();
        List<String> pendingRepair = new ArrayList<>();
        for (String secondary : targets.subList(1, targets.size())) {
            try {
                ShardExecutor.runOn(secondary, breakers, () -> jdbcTemplate.update(
                        REPLICATE,
                        written.id(), written.customerId(), written.orderDate(), written.region(),
                        written.amount(), written.status(), written.createdAt()));
                replicated.add(secondary);
            } catch (RuntimeException e) {
                // 副シャードの障害。
                // リクエスト全体を失敗させると「リシャーディング中という理由だけで」可用性が落ちる。
                // 代わりに書けなかった事実を主シャードに記録しておき、後で復旧する:
                //   python3 -m resharding.cli repair
                log.warn("replication to secondary shard {} failed: {}", secondary, e.toString());
                logRepair(primary, written.id(), written.customerId(), secondary, e.toString());
                pendingRepair.add(secondary);
            }
        }

        // グローバルセカンダリインデックスへ order_id -> customer_id のマッピングを書く。
        // 順序が重要: 注文（上）を先に書き、マッピングを後に書く。
        String indexPending = gsi.put(written.id(), written.customerId(), primary).orElse(null);

        return new Order.CreateResult(written.id(), primary, replicated, pendingRepair, indexPending);
    }

    /** 非シャードキー参照: order_id だけで注文を引く（GSI、2 シャード）。 */
    public Optional<Order> findByOrderId(Long orderId) {
        Optional<GlobalSecondaryIndex.Routed> routed = gsi.routeOrderId(orderId);
        if (routed.isEmpty()) {
            return Optional.empty();  // マッピングが無い（未復旧か、存在しない）
        }
        String orderShard = routed.get().orderShard();
        long customerId = routed.get().customerId();
        List<Order> found = ShardExecutor.runOn(orderShard, breakers, () -> jdbcTemplate.query(
                "SELECT " + COLUMNS + " FROM orders WHERE id = ? AND customer_id = ?",
                (rs, n) -> mapRow(rs), orderId, customerId));
        return found.isEmpty() ? Optional.empty() : Optional.of(found.get(0));
    }

    /** 非シャードキー参照: status で引く（scatter-gather、全シャード）。 */
    public List<Order> findByStatusScatter(String status, int limit) {
        List<Order> results = new ArrayList<>();
        for (String shardId : router.activeShards()) {
            try {
                List<Order> rows = ShardExecutor.runOn(shardId, breakers, () -> jdbcTemplate.query(
                        "SELECT " + COLUMNS + " FROM orders WHERE status = ? LIMIT ?",
                        (rs, n) -> mapRow(rs), status, limit));
                results.addAll(rows);
            } catch (RuntimeException e) {
                // scatter-gather の弱点: 1 シャード死ぬだけで結果が不完全になる。
                log.warn("scatter-gather on {} failed: {}", shardId, e.toString());
            }
        }
        return results.size() > limit ? results.subList(0, limit) : results;
    }

    /** 復旧ログは書き込みが成功した主シャードに残す（障害点を増やさないため）。 */
    private void logRepair(String primary, Long orderId, Long customerId,
                           String target, String reason) {
        try {
            ShardExecutor.runOn(primary, breakers, () -> jdbcTemplate.update(
                    LOG_REPAIR, orderId, customerId, target,
                    reason.length() > 250 ? reason.substring(0, 250) : reason));
        } catch (RuntimeException e) {
            // ここまで失敗すると自動復旧は不可能だ。必ず目に付く形で残す。
            log.error("failed to write repair log! orderId={} target={}: {}", orderId, target, e.toString());
        }
    }

    /** このシャードに溜まった未復旧の項目数 */
    public long pendingRepairs(String shardId) {
        return ShardExecutor.runOn(shardId, breakers, () -> jdbcTemplate.queryForObject(
                "SELECT count(*) FROM dual_write_repair_log WHERE repaired_at IS NULL", Long.class));
    }

    public Optional<Order> findById(Long customerId, Long id) {
        return ShardExecutor.runOn(resolveShard(customerId), breakers, () -> jdbcTemplate.query(
                "SELECT " + COLUMNS + " FROM orders WHERE id = ? AND customer_id = ?",
                (rs, rowNum) -> mapRow(rs), id, customerId).stream().findFirst());
    }

    public List<Order> findByCustomerId(Long customerId) {
        return ShardExecutor.runOn(resolveShard(customerId), breakers, () -> jdbcTemplate.query(
                "SELECT " + COLUMNS + " FROM orders WHERE customer_id = ? ORDER BY order_date DESC",
                (rs, rowNum) -> mapRow(rs), customerId));
    }

    public long countInShard(String shardId) {
        return ShardExecutor.runOn(shardId, breakers, () ->
                jdbcTemplate.queryForObject("SELECT count(*) FROM orders", Long.class));
    }

    private Order mapRow(java.sql.ResultSet rs) throws java.sql.SQLException {
        return new Order(
                rs.getLong("id"),
                rs.getLong("customer_id"),
                rs.getDate("order_date").toLocalDate(),
                rs.getString("region"),
                rs.getBigDecimal("amount"),
                rs.getString("status"),
                rs.getTimestamp("created_at").toLocalDateTime());
    }
}
