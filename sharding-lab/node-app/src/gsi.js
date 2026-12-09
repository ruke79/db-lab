// グローバルセカンダリインデックス（GSI）— Python app/gsi.py の Node への移植。
//
// order_id -> customer_id のマッピングを管理する。マッピングも order_id でシャーディング
// されるので、「マッピングがどのシャードにあるか」は order_id をリングに入れて決める（循環はしない）。
//
//   order_id --[マッピングのリング]--> マッピングシャードで customer_id を得る
//            --[注文のリング]------> 注文シャードで実際の orders 行
//
// 詳しい設計は GLOBAL_SECONDARY_INDEX.md を参照。

const INSERT_MAPPING = `
INSERT INTO order_index (order_id, customer_id)
VALUES (?, ?)
ON DUPLICATE KEY UPDATE customer_id = VALUES(customer_id)
`;

const LOOKUP_MAPPING = "SELECT customer_id FROM order_index WHERE order_id = ?";

const LOG_INDEX_REPAIR = `
INSERT INTO index_repair_log (order_id, customer_id, target_shard, reason)
VALUES (?, ?, ?, ?)
ON DUPLICATE KEY UPDATE reason = VALUES(reason)
`;

export class GlobalSecondaryIndex {
  constructor(pools, router) {
    this.pools = pools;
    this.router = router;
  }

  /**
   * マッピングが保存されるシャードを決める。
   * order_id をリングに入れる — これが循環依存を解く要だ。
   * このシャードは注文の原本があるシャード（customer_id 基準）と違うことがある — それが正常。
   */
  mappingShard(orderId) {
    return this.router.readShard(orderId);
  }

  /**
   * マッピングを書く。失敗したら復旧ログに残し、対象シャードを返す（例外は伝播させない）。
   * orderPrimaryShard: 注文が無事に書かれたシャード。復旧ログはここに残す。
   * 返り値: 失敗ならマッピング対象のシャード id、成功なら null
   */
  async put(orderId, customerId, orderPrimaryShard) {
    // ★ リシャーディング対応: マッピングも writeShards(order_id) で両方に書く（Python gsi.py 参照）。
    const targets = this.router.writeShards(orderId);
    let firstFailed = null;
    for (const target of targets) {
      try {
        await this.pools.execute(target, INSERT_MAPPING, [orderId, customerId]);
      } catch (err) {
        console.warn(`mapping write failed order_id=${orderId} target=${target}: ${err.message}`);
        await this.#logRepair(orderPrimaryShard, orderId, customerId, target, err.message);
        if (firstFailed === null) firstFailed = target;
      }
    }
    return firstFailed;
  }

  async #logRepair(logShard, orderId, customerId, target, reason) {
    try {
      await this.pools.execute(logShard, LOG_INDEX_REPAIR, [
        orderId,
        customerId,
        target,
        String(reason).slice(0, 250),
      ]);
    } catch (err) {
      // ここまで失敗するとこのマッピングは自動復旧できない。必ず目に付く形で残す。
      console.error(`failed to write mapping repair log! order_id=${orderId}: ${err.message}`);
    }
  }

  /** order_id から customer_id を引く（マッピングのリングを 1 回参照）。 */
  async resolveCustomer(orderId) {
    const target = this.mappingShard(orderId);
    const [rows] = await this.pools.execute(target, LOOKUP_MAPPING, [orderId]);
    return rows.length > 0 ? rows[0].customer_id : null;
  }

  /**
   * order_id -> { customerId, orderShard }.
   * ルーティングは 2 回: マッピングのリングで customer_id、注文のリングで注文シャード。
   * マッピングが無ければ null（未復旧か、存在しない注文）。
   */
  async routeOrderId(orderId) {
    const customerId = await this.resolveCustomer(orderId);
    if (customerId === null) return null;
    const orderShard = this.router.readShard(customerId);
    return { customerId, orderShard };
  }

  async pendingRepairs(shardId) {
    const [rows] = await this.pools.query(
      shardId,
      "SELECT count(*) AS c FROM index_repair_log WHERE repaired_at IS NULL"
    );
    return rows[0].c;
  }

  /** 復旧ログを再生して、欠けたマッピングを埋める。再実行しても安全（冪等）。 */
  async repair(shardIds) {
    let repaired = 0;
    let failed = 0;
    for (const source of shardIds) {
      try {
        const [entries] = await this.pools.query(
          source,
          "SELECT id, order_id, customer_id, target_shard " +
            "FROM index_repair_log WHERE repaired_at IS NULL ORDER BY id"
        );
        const done = [];
        for (const e of entries) {
          try {
            await this.pools.execute(e.target_shard, INSERT_MAPPING, [
              e.order_id,
              e.customer_id,
            ]);
            done.push(e.id);
            repaired++;
          } catch {
            failed++;
          }
        }
        if (done.length > 0) {
          const ph = done.map(() => "?").join(",");
          await this.pools.execute(
            source,
            `UPDATE index_repair_log SET repaired_at = NOW() WHERE id IN (${ph})`,
            done
          );
        }
      } catch (err) {
        console.warn(`mapping repair could not reach ${source}: ${err.message}`);
      }
    }
    return { repaired, failed };
  }
}
