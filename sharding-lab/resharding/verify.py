"""
カットオーバ前の整合性検証。

読み取りを v2 へ渡す前に、必ず通らなければならないゲート。
「missing が 0 か」が唯一の通過条件だ。

  - missing   : v2 基準の目的地シャードにあるべき行が無い場合  -> カットオーバするとデータ喪失のように見える
  - mismatched: 両方にあるが中身が違う場合                    -> dual-write のロジックにバグがあるという信号
  - stale     : v2 基準ではあってはならない位置に残っている行  -> 正常。cleanup の段で消す
"""
from dataclasses import dataclass, field
from typing import Dict, List, Tuple

from .db import connect, load_shard_registry
from .router import MigrationAwareRouter

_COLUMNS = "id, customer_id, order_date, region, amount, status"


@dataclass
class VerifyResult:
    checked: int = 0
    missing: List[Tuple[int, str, str]] = field(default_factory=list)  # (id, src, expected_dst)
    mismatched: List[Tuple[int, str, str]] = field(default_factory=list)
    stale: int = 0
    per_shard_counts: Dict[str, int] = field(default_factory=dict)

    @property
    def ok(self) -> bool:
        return not self.missing and not self.mismatched


def verify(
    router: MigrationAwareRouter,
    all_shards: List[str],
    sample_limit: int = 20,
    log=print,
) -> VerifyResult:
    registry = load_shard_registry()
    result = VerifyResult()

    # 1) 各シャードの現在の中身を読み、v2 基準の目的地と比べる
    snapshots: Dict[str, Dict[int, tuple]] = {}
    for sid in all_shards:
        with connect(sid, registry) as conn:
            cur = conn.cursor()
            cur.execute(f"SELECT {_COLUMNS} FROM orders")
            snapshots[sid] = {r[0]: r for r in cur.fetchall()}
            cur.close()
        result.per_shard_counts[sid] = len(snapshots[sid])

    for sid, rows in snapshots.items():
        for row_id, row in rows.items():
            result.checked += 1
            customer_id = row[1]
            expected = router.v2_shard(customer_id)
            if expected == sid:
                continue

            # この行は本来ここにあってはならない -> 目的地に複製があるはずだ
            result.stale += 1
            target_rows = snapshots.get(expected, {})
            if row_id not in target_rows:
                if len(result.missing) < sample_limit:
                    result.missing.append((row_id, sid, expected))
                elif len(result.missing) == sample_limit:
                    result.missing.append((-1, "...", "..."))
            elif target_rows[row_id] != row:
                if len(result.mismatched) < sample_limit:
                    result.mismatched.append((row_id, sid, expected))

    log(f"[verify] rows checked: {result.checked:,}")
    log(f"[verify] rows whose v2 location differs (stale): {result.stale:,}  <- for cleanup, normal")
    log(f"[verify] rows with no copy at the destination (missing): {len(result.missing)}")
    log(f"[verify] rows whose contents differ (mismatched): {len(result.mismatched)}")

    if result.missing:
        log("  missing samples (id, current location, where it should be):")
        for item in result.missing[:sample_limit]:
            log(f"    {item}")
    if result.mismatched:
        log("  mismatched samples:")
        for item in result.mismatched[:sample_limit]:
            log(f"    {item}")

    log(f"[verify] result: {'pass - cutover allowed' if result.ok else 'fail - do not cut over'}")
    return result
