import logging
from typing import List, Optional

from .fence import FENCE
from .migration import MigrationAwareRouter
from .models import Order, OrderCreateRequest, OrderCreateResult
from .shards import ShardPools

_COLUMNS = "id, customer_id, order_date, region, amount, status, created_at"

# 副シャードへ id を保ったまま複製するときに使う。
# 再試行や重複送信にも安全なよう upsert にしてある。
_REPLICATE = f"""
INSERT INTO orders ({_COLUMNS})
VALUES (%s, %s, %s, %s, %s, %s, %s)
ON DUPLICATE KEY UPDATE
    customer_id = VALUES(customer_id),
    order_date  = VALUES(order_date),
    region      = VALUES(region),
    amount      = VALUES(amount),
    status      = VALUES(status)
"""


_LOG_REPAIR = """
INSERT INTO dual_write_repair_log (order_id, customer_id, target_shard, reason)
VALUES (%s, %s, %s, %s)
ON DUPLICATE KEY UPDATE reason = VALUES(reason)
"""

logger = logging.getLogger(__name__)


def _map_row(row) -> Order:
    return Order(
        id=row[0], customerId=row[1], orderDate=row[2], region=row[3],
        amount=row[4], status=row[5], createdAt=row[6],
    )


class OrderRepository:
    def __init__(self, pools: ShardPools, router: MigrationAwareRouter, gsi=None):
        self._pools = pools
        self._router = router
        # グローバルセカンダリインデックス（order_id 参照用）。None ならマッピング機能は無効。
        self._gsi = gsi

    def resolve_shard(self, customer_id: int) -> str:
        return self._router.read_shard(customer_id)

    def write_targets(self, customer_id: int) -> List[str]:
        return self._router.write_shards(customer_id)

    def insert(self, req: OrderCreateRequest) -> OrderCreateResult:
        # バックアップのスナップショット固定中なら、書き込みを一時的に拒否する（読み取りは引き続き許す）。
        # クライアントは 503 + Retry-After を受けて再試行する。
        FENCE.check()
        """
        dual-write 区間では 2 つのシャードに同じ行を書く。

        順序が重要だ:
          1) 主シャード（= 読み取り先）へ先に INSERT して AUTO_INCREMENT の id を確定する。
          2) その id をそのまま指定して副シャードへ複製する。
        主シャードを読み取り先と一致させてこそ、今書いたデータをすぐ読むときに必ず見つけられる。
        """
        targets = self.write_targets(req.customerId)
        primary = targets[0]

        with self._pools.connection(primary) as conn:
            cur = conn.cursor()
            cur.execute(
                "INSERT INTO orders (customer_id, order_date, region, amount, status) "
                "VALUES (%s, %s, %s, %s, %s)",
                (req.customerId, req.orderDate, req.region, req.amount, req.status),
            )
            new_id = cur.lastrowid
            cur.execute(f"SELECT {_COLUMNS} FROM orders WHERE id = %s", (new_id,))
            row = cur.fetchone()
            cur.close()

        replicated = []
        pending = []
        for secondary in targets[1:]:
            try:
                with self._pools.connection(secondary) as conn:
                    cur = conn.cursor()
                    cur.execute(_REPLICATE, row)
                    cur.close()
                replicated.append(secondary)
            except Exception as exc:
                # 副シャードの障害。
                # リクエスト全体を失敗させると「リシャーディング中という理由だけで」可用性が落ちる。
                # 代わりに書けなかった事実を主シャードに記録しておき、後で復旧する。
                #   python3 -m resharding.cli repair
                # この記録が残っている間は 2 つのリングが一致しないので、
                # verify が pending を確認して cutover を止める。
                logger.warning("replication to secondary shard %s failed: %s", secondary, exc)
                self._log_repair(primary, new_id, req.customerId, secondary, str(exc)[:250])
                pending.append(secondary)

        # グローバルセカンダリインデックスへ order_id -> customer_id のマッピングを書く。
        # 順序が重要: 注文（上）を先に書き、マッピングを後に書く。
        # マッピングシャードが落ちていれば復旧ログに残り、注文自体は成功と認められる。
        index_pending = None
        if self._gsi is not None:
            index_pending = self._gsi.put(new_id, req.customerId, primary)

        return OrderCreateResult(
            id=new_id, shardId=primary, replicatedTo=replicated, pendingRepair=pending,
            indexPending=index_pending,
        )

    def _log_repair(self, primary: str, order_id: int, customer_id: int,
                    target: str, reason: str) -> None:
        """復旧ログは書き込みが成功した主シャードに残す（障害点を増やさないため）。"""
        try:
            with self._pools.connection(primary) as conn:
                cur = conn.cursor()
                cur.execute(_LOG_REPAIR, (order_id, customer_id, target, reason))
                cur.close()
        except Exception as exc:
            # ここまで失敗すると自動復旧は不可能だ。必ず目に付く形で残す。
            logger.error(
                "failed to write repair log! order_id=%s target=%s: %s", order_id, target, exc
            )

    def pending_repairs(self, shard_id: str) -> int:
        """このシャードに溜まった未復旧の項目数"""
        with self._pools.connection(shard_id) as conn:
            cur = conn.cursor()
            cur.execute(
                "SELECT count(*) FROM dual_write_repair_log WHERE repaired_at IS NULL"
            )
            n = cur.fetchone()[0]
            cur.close()
        return n

    def find_by_id(self, customer_id: int, order_id: int) -> Optional[Order]:
        shard_id = self.resolve_shard(customer_id)
        with self._pools.connection(shard_id) as conn:
            cur = conn.cursor()
            cur.execute(
                f"SELECT {_COLUMNS} FROM orders WHERE id = %s AND customer_id = %s",
                (order_id, customer_id),
            )
            row = cur.fetchone()
            cur.close()
        return _map_row(row) if row else None

    def find_by_order_id(self, order_id: int) -> Optional[Order]:
        """
        非シャードキー参照: order_id だけで注文を引く（GSI を使う）。
        マッピングのリングで customer_id を引き、注文のリングで実際の注文を引く。
        触るのはちょうど 2 シャードだけ（scatter-gather ではない）。
        """
        if self._gsi is None:
            raise RuntimeError("GSI is not enabled")
        routed = self._gsi.route_order_id(order_id)
        if routed is None:
            return None  # マッピングが無い（未復旧か、存在しない注文）
        customer_id, order_shard = routed
        with self._pools.connection(order_shard) as conn:
            cur = conn.cursor()
            cur.execute(
                f"SELECT {_COLUMNS} FROM orders WHERE id = %s AND customer_id = %s",
                (order_id, customer_id),
            )
            row = cur.fetchone()
            cur.close()
        return _map_row(row) if row else None

    def find_by_status_scatter(self, status: str, limit: int = 50) -> List[Order]:
        """
        非シャードキー参照: status で引く（scatter-gather）。
        status はマッピングできない（重複し、変わる）。だから全シャードに問い合わせて束ねる。
        GSI では解けない種類の参照 — シャード数に比例して遅くなる。
        """
        info = self._router.info()
        shards = info["ringV2"] or info["ringV1"]
        results: List[Order] = []
        for shard_id in shards:
            try:
                with self._pools.connection(shard_id) as conn:
                    cur = conn.cursor()
                    cur.execute(
                        f"SELECT {_COLUMNS} FROM orders WHERE status = %s LIMIT %s",
                        (status, limit),
                    )
                    rows = cur.fetchall()
                    cur.close()
                results.extend(_map_row(r) for r in rows)
            except Exception as exc:  # noqa: BLE001
                # scatter-gather の弱点: 1 シャード死ぬだけで結果が不完全になる。
                logger.warning("scatter-gather on %s failed: %s", shard_id, exc)
        return results[:limit]

    def find_by_customer_id(self, customer_id: int) -> List[Order]:
        shard_id = self.resolve_shard(customer_id)
        with self._pools.connection(shard_id) as conn:
            cur = conn.cursor()
            cur.execute(
                f"SELECT {_COLUMNS} FROM orders WHERE customer_id = %s ORDER BY order_date DESC",
                (customer_id,),
            )
            rows = cur.fetchall()
            cur.close()
        return [_map_row(r) for r in rows]

    def count_in_shard(self, shard_id: str) -> int:
        with self._pools.connection(shard_id) as conn:
            cur = conn.cursor()
            cur.execute("SELECT count(*) FROM orders")
            count = cur.fetchone()[0]
            cur.close()
        return count
