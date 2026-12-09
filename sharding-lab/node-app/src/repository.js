const COLUMNS = "id, customer_id, order_date, region, amount, status, created_at";

// 副シャードへ id を保ったまま複製する。再試行や重複送信にも安全なよう upsert にしてある。
const REPLICATE = `
INSERT INTO orders (${COLUMNS})
VALUES (?, ?, ?, ?, ?, ?, ?)
ON DUPLICATE KEY UPDATE
    customer_id = VALUES(customer_id),
    order_date  = VALUES(order_date),
    region      = VALUES(region),
    amount      = VALUES(amount),
    status      = VALUES(status)
`;

const LOG_REPAIR = `
INSERT INTO dual_write_repair_log (order_id, customer_id, target_shard, reason)
VALUES (?, ?, ?, ?)
ON DUPLICATE KEY UPDATE reason = VALUES(reason)
`;

function mapRow(row) {
  return {
    id: row.id,
    customerId: row.customer_id,
    orderDate: row.order_date,
    region: row.region,
    amount: row.amount,
    status: row.status,
    createdAt: row.created_at,
  };
}

export class OrderRepository {
  constructor(pools, router, gsi = null) {
    this.pools = pools;
    this.router = router;
    // グローバルセカンダリインデックス（order_id 参照用）。null ならマッピングは無効。
    this.gsi = gsi;
  }

  /** この customer_id を読むときに見るべきシャード */
  resolveShard(customerId) {
    return this.router.readShard(customerId);
  }

  /** この customer_id を書くときに記録すべきシャードの一覧（dual-write なら 2 つ） */
  writeTargets(customerId) {
    return this.router.writeShards(customerId);
  }

  /**
   * dual-write 区間では 2 つのシャードに同じ行を書く。
   *
   * 順序が重要だ:
   *   1) 主シャード（= 読み取り先）へ先に INSERT して AUTO_INCREMENT の id を確定する
   *   2) その id をそのまま指定して副シャードへ複製する
   * 主シャードを読み取り先と一致させてこそ、今書いたデータをすぐ読むときに必ず見つけられる。
   */
  async insert(req) {
    // バックアップのスナップショット固定中なら、書き込みを一時的に拒否する（読み取りは引き続き許す）
    FENCE.check();
    const targets = this.writeTargets(req.customerId);
    const primary = targets[0];

    const [result] = await this.pools.execute(
      primary,
      "INSERT INTO orders (customer_id, order_date, region, amount, status) VALUES (?, ?, ?, ?, ?)",
      [req.customerId, req.orderDate, req.region, req.amount, req.status]
    );
    const newId = result.insertId;

    const [rows] = await this.pools.execute(primary, `SELECT ${COLUMNS} FROM orders WHERE id = ?`, [
      newId,
    ]);
    const row = rows[0];

    const replicated = [];
    const pendingRepair = [];
    for (const secondary of targets.slice(1)) {
      try {
        await this.pools.execute(secondary, REPLICATE, [
          row.id,
          row.customer_id,
          row.order_date,
          row.region,
          row.amount,
          row.status,
          row.created_at,
        ]);
        replicated.push(secondary);
      } catch (err) {
        // 副シャードの障害。
        // リクエスト全体を失敗させると「リシャーディング中という理由だけで」可用性が落ちる。
        // 代わりに書けなかった事実を主シャードに記録しておき、後で復旧する:
        //   python3 -m resharding.cli repair
        console.warn(`replication to secondary shard ${secondary} failed:`, err.message);
        await this.#logRepair(primary, newId, req.customerId, secondary, err.message);
        pendingRepair.push(secondary);
      }
    }

    // グローバルセカンダリインデックスへ order_id -> customer_id のマッピングを書く。
    // 順序が重要: 注文（上）を先に書き、マッピングを後に書く。
    let indexPending = null;
    if (this.gsi) {
      indexPending = await this.gsi.put(newId, req.customerId, primary);
    }

    return { id: newId, shardId: primary, replicatedTo: replicated, pendingRepair, indexPending };
  }

  /** 非シャードキー参照: order_id だけで注文を引く（GSI、2 シャード）。 */
  async findByOrderId(orderId) {
    if (!this.gsi) throw new Error("GSI is not enabled");
    const routed = await this.gsi.routeOrderId(orderId);
    if (routed === null) return null; // マッピングが無い（未復旧か、存在しない）
    const { customerId, orderShard } = routed;
    const [rows] = await this.pools.execute(
      orderShard,
      `SELECT ${COLUMNS} FROM orders WHERE id = ? AND customer_id = ?`,
      [orderId, customerId]
    );
    return rows.length > 0 ? mapRow(rows[0]) : null;
  }

  /** 非シャードキー参照: status で引く（scatter-gather、全シャード）。 */
  async findByStatusScatter(status, limit = 50) {
    const shards = this.router.activeShards();
    const results = [];
    for (const shardId of shards) {
      try {
        const [rows] = await this.pools.execute(
          shardId,
          `SELECT ${COLUMNS} FROM orders WHERE status = ? LIMIT ?`,
          [status, limit]
        );
        for (const r of rows) results.push(mapRow(r));
      } catch (err) {
        // scatter-gather の弱点: 1 シャード死ぬだけで結果が不完全になる。
        console.warn(`scatter-gather on ${shardId} failed:`, err.message);
      }
    }
    return results.slice(0, limit);
  }

  /** 復旧ログは書き込みが成功した主シャードに残す（障害点を増やさないため）。 */
  async #logRepair(primary, orderId, customerId, target, reason) {
    try {
      await this.pools.execute(primary, LOG_REPAIR, [
        orderId,
        customerId,
        target,
        String(reason).slice(0, 250),
      ]);
    } catch (err) {
      // ここまで失敗すると自動復旧は不可能だ。必ず目に付く形で残す。
      console.error(`failed to write repair log! orderId=${orderId} target=${target}:`, err.message);
    }
  }

  async pendingRepairs(shardId) {
    const [rows] = await this.pools.query(
      shardId,
      "SELECT count(*) AS c FROM dual_write_repair_log WHERE repaired_at IS NULL"
    );
    return rows[0].c;
  }

  async findById(customerId, orderId) {
    const shardId = this.resolveShard(customerId);
    const [rows] = await this.pools.execute(
      shardId,
      `SELECT ${COLUMNS} FROM orders WHERE id = ? AND customer_id = ?`,
      [orderId, customerId]
    );
    return rows.length ? mapRow(rows[0]) : null;
  }

  async findByCustomerId(customerId) {
    const shardId = this.resolveShard(customerId);
    const [rows] = await this.pools.execute(
      shardId,
      `SELECT ${COLUMNS} FROM orders WHERE customer_id = ? ORDER BY order_date DESC`,
      [customerId]
    );
    return rows.map(mapRow);
  }

  async countInShard(shardId) {
    const [rows] = await this.pools.query(shardId, "SELECT count(*) AS c FROM orders");
    return rows[0].c;
  }
}
