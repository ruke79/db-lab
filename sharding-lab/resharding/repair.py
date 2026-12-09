"""
dual-write 復旧ログの再生。

DUAL_WRITE 区間で副シャードが落ちている場合、アプリはリクエストを失敗させず、
「書けなかった」事実を主シャードの dual_write_repair_log に記録する。
このモジュールがその記録を読み、実際に複製を完了させる。

復旧のあとは必ず verify をもう一度走らせる必要がある。
未復旧の項目が残っていれば 2 つのリングのデータは違うので、cutover してはいけない。
"""
from dataclasses import dataclass, field
from typing import Dict, List

from .db import connect, load_shard_registry

_COLUMNS = "id, customer_id, order_date, region, amount, status, created_at"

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


@dataclass
class RepairResult:
    pending_before: int = 0
    repaired: int = 0
    failed: int = 0
    per_target: Dict[str, int] = field(default_factory=dict)

    @property
    def still_pending(self) -> int:
        return self.pending_before - self.repaired


def count_pending(shards: List[str], log=print) -> Dict[str, int]:
    registry = load_shard_registry()
    out: Dict[str, int] = {}
    for sid in shards:
        try:
            with connect(sid, registry) as conn:
                cur = conn.cursor()
                cur.execute(
                    "SELECT count(*) FROM dual_write_repair_log WHERE repaired_at IS NULL"
                )
                out[sid] = cur.fetchone()[0]
                cur.close()
        except Exception as exc:
            log(f"  [warn] could not query {sid}: {type(exc).__name__}")
            out[sid] = -1
    return out


def repair(shards: List[str], batch_size: int = 500, log=print) -> RepairResult:
    registry = load_shard_registry()
    result = RepairResult()

    for source in shards:
        try:
            with connect(source, registry) as sconn:
                cur = sconn.cursor()
                cur.execute(
                    "SELECT id, order_id, customer_id, target_shard "
                    "FROM dual_write_repair_log WHERE repaired_at IS NULL ORDER BY id"
                )
                entries = cur.fetchall()
                cur.close()

                if not entries:
                    continue

                result.pending_before += len(entries)
                log(f"[repair] {source}: {len(entries):,} pending")

                done_ids = []
                for log_id, order_id, customer_id, target in entries:
                    # 原本の行を主シャードから読む
                    cur = sconn.cursor()
                    cur.execute(f"SELECT {_COLUMNS} FROM orders WHERE id = %s", (order_id,))
                    row = cur.fetchone()
                    cur.close()

                    if row is None:
                        # 原本が既に消えているなら、複製するものもない
                        done_ids.append(log_id)
                        continue

                    try:
                        with connect(target, registry) as tconn:
                            tcur = tconn.cursor()
                            tcur.execute(_REPLICATE, row)
                            tconn.commit()
                            tcur.close()
                        done_ids.append(log_id)
                        result.repaired += 1
                        result.per_target[target] = result.per_target.get(target, 0) + 1
                    except Exception as exc:
                        result.failed += 1
                        log(f"  [fail] order_id={order_id} -> {target}: {type(exc).__name__}")

                # 復旧済みの印をつける
                if done_ids:
                    mcur = sconn.cursor()
                    for i in range(0, len(done_ids), batch_size):
                        chunk = done_ids[i : i + batch_size]
                        ph = ",".join(["%s"] * len(chunk))
                        mcur.execute(
                            f"UPDATE dual_write_repair_log SET repaired_at = NOW() "
                            f"WHERE id IN ({ph})",
                            chunk,
                        )
                    sconn.commit()
                    mcur.close()
        except Exception as exc:
            log(f"[repair] could not reach {source}: {type(exc).__name__} — bring the shard back, then run again")

    log(f"[repair] repaired {result.repaired:,} / failed {result.failed:,}")
    for t, n in sorted(result.per_target.items()):
        log(f"  -> {t}: {n:,}")
    if result.failed:
        log("[repair] failures remain. bring the target shards back, then run again.")
    return result
