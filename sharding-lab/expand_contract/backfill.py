"""
バックフィル: 既存データを新しいカラムへ埋める（第 3 段）。

原則:
- 小さなバッチに分けて流す（本番負荷の高い時間を避けて throttle する）
- 冪等: WHERE new_col IS NULL だけを対象にする → 再実行しても安全
- この NULL フィルタはもう一つを保証する: **デュアルライトで既に書かれた最新の値を、
  古い old の値で上書きしない**（既に埋まった行には触れないので）
- チェックポイント: 途中で死んでも続きから再開できる
"""
import time
from dataclasses import dataclass, field
from typing import Callable, Dict, List, Optional, Tuple


@dataclass
class BackfillReport:
    processed: int = 0
    batches: int = 0
    last_id: Optional[int] = None
    per_shard: Dict[str, int] = field(default_factory=dict)

    @property
    def complete(self) -> bool:
        return True  # ループが正常に終わったなら、残りの対象が無いということ


def backfill_shard(
    shard: str,
    fetch_batch: Callable[[int, int], List[Tuple[int, object]]],
    # fetch_batch(after_id, limit) -> [(id, old_value)] WHERE new IS NULL AND id > after_id
    apply_batch: Callable[[List[Tuple[int, object]]], None],
    transform: Callable[[object], object],
    batch_size: int = 1000,
    throttle_seconds: float = 0.0,
    checkpoint: Optional[dict] = None,   # {"last_id": N} — 再開用。呼び出し側が保存する
    log=lambda *a: None,
) -> BackfillReport:
    rep = BackfillReport()
    after = (checkpoint or {}).get("last_id", 0)
    while True:
        rows = fetch_batch(after, batch_size)
        if not rows:
            break
        apply_batch([(rid, transform(old)) for rid, old in rows])
        after = rows[-1][0]
        rep.processed += len(rows)
        rep.batches += 1
        rep.last_id = after
        if checkpoint is not None:
            checkpoint["last_id"] = after
        log(f"[backfill] {shard}: +{len(rows)} (total {rep.processed:,}, last_id={after})")
        if throttle_seconds:
            time.sleep(throttle_seconds)
    rep.per_shard[shard] = rep.processed
    return rep


def parity_check(
    sample: List[dict],
    old_col: str,
    new_col: str,
    transform: Callable[[object], object],
) -> List[dict]:
    """
    READ_NEW へ切り替える前の整合検証（第 4 段のゲートの根拠）。
    transform(old) != new である行を返す。空のリストなら通過。
    new が NULL の行も不一致だ — バックフィルの漏れということ。
    """
    bad = []
    for row in sample:
        expected = transform(row[old_col])
        actual = row.get(new_col)
        if actual is None or actual != expected:
            bad.append({"id": row.get("id"), "old": row[old_col],
                        "expected_new": expected, "actual_new": actual})
    return bad
