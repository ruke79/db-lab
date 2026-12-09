"""
グローバルセカンダリインデックス（GSI）。

order_id -> customer_id のマッピングを管理する。マッピングも order_id でシャーディング
されるので、「マッピングがどのシャードにあるか」は order_id をリングに入れて決める
（循環はしない）。

要となる流れ:
  order_id --[マッピングのリング]--> マッピングシャードで customer_id を得る
           --[注文のリング]------> 注文シャードで実際の orders 行

詳しい設計は GLOBAL_SECONDARY_INDEX.md を参照。
"""
import logging
from typing import List, Optional, Tuple

logger = logging.getLogger(__name__)

_INSERT_MAPPING = """
INSERT INTO order_index (order_id, customer_id)
VALUES (%s, %s)
ON DUPLICATE KEY UPDATE customer_id = VALUES(customer_id)
"""

_LOOKUP_MAPPING = "SELECT customer_id FROM order_index WHERE order_id = %s"

_LOG_INDEX_REPAIR = """
INSERT INTO index_repair_log (order_id, customer_id, target_shard, reason)
VALUES (%s, %s, %s, %s)
ON DUPLICATE KEY UPDATE reason = VALUES(reason)
"""


class GlobalSecondaryIndex:
    def __init__(self, pools, router):
        self._pools = pools
        self._router = router

    # ------------------------------------------------------------------ #
    def mapping_shard(self, order_id: int) -> str:
        """
        マッピングが保存されるシャードを決める。
        order_id をリングに入れる — これが循環依存を解く要だ。
        注意: このシャードは注文の原本があるシャード（customer_id 基準）と違うことがある。
        """
        return self._router.read_shard(order_id)

    # ------------------------------------------------------------------ #
    def put(self, order_id: int, customer_id: int, order_primary_shard: str) -> Optional[str]:
        """
        マッピングを書く。失敗したら復旧ログに残し、最初に失敗したシャードを返す（例外は伝播させない）。

        ★ リシャーディング対応: マッピングも write_shards(order_id) でルーティングする。
        DUAL_WRITE 区間では order_id の v1 の位置と v2 の位置が違うことがあり、
        read_shard だけに書くと v1 にしか書かれず、cutover 後の参照（v2 基準）が失敗する。
        注文データとまったく同じで、マッピングも移動中なら両方に書く。
        """
        targets = self._router.write_shards(order_id)
        first_failed = None
        for target in targets:
            try:
                with self._pools.connection(target) as conn:
                    cur = conn.cursor()
                    cur.execute(_INSERT_MAPPING, (order_id, customer_id))
                    cur.close()
            except Exception as exc:  # noqa: BLE001
                logger.warning("mapping write failed order_id=%s target=%s: %s", order_id, target, exc)
                self._log_repair(order_primary_shard, order_id, customer_id, target, str(exc)[:250])
                if first_failed is None:
                    first_failed = target
        return first_failed

    def _log_repair(self, log_shard: str, order_id: int, customer_id: int,
                    target: str, reason: str) -> None:
        try:
            with self._pools.connection(log_shard) as conn:
                cur = conn.cursor()
                cur.execute(_LOG_INDEX_REPAIR, (order_id, customer_id, target, reason))
                cur.close()
        except Exception as exc:  # noqa: BLE001
            # ここまで失敗するとこのマッピングは自動復旧できない。必ず目に付く形で残す。
            logger.error("failed to write mapping repair log! order_id=%s: %s", order_id, exc)

    # ------------------------------------------------------------------ #
    def resolve_customer(self, order_id: int) -> Optional[int]:
        """order_id から customer_id を引く（マッピングのリングを 1 回参照）。"""
        target = self.mapping_shard(order_id)
        with self._pools.connection(target) as conn:
            cur = conn.cursor()
            cur.execute(_LOOKUP_MAPPING, (order_id,))
            row = cur.fetchone()
            cur.close()
        return int(row[0]) if row else None

    def route_order_id(self, order_id: int) -> Optional[Tuple[int, str]]:
        """
        order_id -> (customer_id, 注文があるシャード)。
        ルーティングは 2 回: マッピングのリングで customer_id、注文のリングで注文シャード。
        マッピングが無ければ None（まだ復旧されていないか、存在しない注文）。
        """
        customer_id = self.resolve_customer(order_id)
        if customer_id is None:
            return None
        order_shard = self._router.read_shard(customer_id)
        return customer_id, order_shard

    # ------------------------------------------------------------------ #
    def pending_repairs(self, shard_id: str) -> int:
        with self._pools.connection(shard_id) as conn:
            cur = conn.cursor()
            cur.execute(
                "SELECT count(*) FROM index_repair_log WHERE repaired_at IS NULL"
            )
            n = cur.fetchone()[0]
            cur.close()
        return n

    def repair(self, shard_ids: List[str]) -> dict:
        """復旧ログを再生して、欠けたマッピングを埋める。再実行しても安全（冪等）。"""
        repaired = 0
        failed = 0
        for source in shard_ids:
            try:
                with self._pools.connection(source) as conn:
                    cur = conn.cursor()
                    cur.execute(
                        "SELECT id, order_id, customer_id, target_shard "
                        "FROM index_repair_log WHERE repaired_at IS NULL ORDER BY id"
                    )
                    entries = cur.fetchall()
                    cur.close()

                    done = []
                    for log_id, order_id, customer_id, target in entries:
                        try:
                            with self._pools.connection(target) as tconn:
                                tcur = tconn.cursor()
                                tcur.execute(_INSERT_MAPPING, (order_id, customer_id))
                                tcur.close()
                            done.append(log_id)
                            repaired += 1
                        except Exception:  # noqa: BLE001
                            failed += 1

                    if done:
                        mcur = conn.cursor()
                        ph = ",".join(["%s"] * len(done))
                        mcur.execute(
                            f"UPDATE index_repair_log SET repaired_at = NOW() "
                            f"WHERE id IN ({ph})", done
                        )
                        conn.commit()
                        mcur.close()
            except Exception as exc:  # noqa: BLE001
                logger.warning("mapping repair could not reach %s: %s", source, exc)

        return {"repaired": repaired, "failed": failed}
