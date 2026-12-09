"""
Expand/Contract マイグレーションの状態機械。

原則: 新旧どちらのコードでも動くスキーマ状態を一度経由してから、古いものを消す。
本質: **各段が独立にロールバックできる。** 常に「いまの一歩前」へ戻れる状態を保つ。
      一度に移行してしまうと、戻す手段がない。

  BASELINE ──expand──▶ EXPANDED ──▶ DUAL_WRITE ──▶ BACKFILLED ──▶ READ_NEW ──▶ CONTRACTED
     ▲                    │             │              │             │            (戻せない)
     └────── rollback ────┴─────────────┴──────────────┴─────────────┘

段ごとのロールバック手段:
  EXPANDED   → BASELINE   : 新しいカラムを DROP（誰も使っていないので安全）
  DUAL_WRITE → EXPANDED   : 新しいカラムへの書き込みを止める（設定変更だけ）
  BACKFILLED → DUAL_WRITE : 何もしない（バックフィルしたデータは無害に残る）
  READ_NEW   → BACKFILLED : 読み取りの設定だけを戻す — デュアルライトが続いているので
                            古いカラムも最新であり、即座に戻してもデータが古くない
  CONTRACTED → (なし)     : point of no return。だからゲートがもっとも厳しい。
"""
import json
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, List, Optional

BASELINE = "BASELINE"
EXPANDED = "EXPANDED"
DUAL_WRITE = "DUAL_WRITE"
BACKFILLED = "BACKFILLED"
READ_NEW = "READ_NEW"
CONTRACTED = "CONTRACTED"

ORDER = [BASELINE, EXPANDED, DUAL_WRITE, BACKFILLED, READ_NEW, CONTRACTED]
_FORWARD = {a: b for a, b in zip(ORDER, ORDER[1:])}
_ROLLBACK = {b: a for a, b in zip(ORDER, ORDER[1:]) if b != CONTRACTED}

# DDL がシャードごとに適用される段 — 全シャード完了まで次へ進めない（ドリフト防止）
_PER_SHARD_DDL = {EXPANDED, CONTRACTED}


class TransitionError(Exception):
    pass


class GateError(Exception):
    """前進の条件を満たしていない。メッセージに何が足りないかを入れる。"""


@dataclass
class ExpandContract:
    name: str                 # 例: "amount_cents"
    old_col: str
    new_col: str
    shards: List[str]
    path: Optional[Path] = None
    state: str = BASELINE
    ddl_applied: Dict[str, List[str]] = field(default_factory=dict)  # stage -> [shard]
    read_new_since: Optional[float] = None
    _clock = staticmethod(time.time)  # テストから差し替えできる

    # ------------------------------------------------------------------ #
    def mark_ddl(self, stage: str, shard: str):
        """シャード 1 つへの DDL 適用完了を記録する（expand / contract の段で使う）。"""
        if stage not in _PER_SHARD_DDL:
            raise TransitionError(f"{stage} is not a per-shard DDL stage")
        if shard not in self.shards:
            raise TransitionError(f"unknown shard: {shard}")
        done = self.ddl_applied.setdefault(stage, [])
        if shard not in done:
            done.append(shard)
        self._save()

    def ddl_pending(self, stage: str) -> List[str]:
        done = set(self.ddl_applied.get(stage, []))
        return [s for s in self.shards if s not in done]

    # ------------------------------------------------------------------ #
    def advance(self, *, backfill_complete: bool = False,
                parity_ok: bool = False,
                legacy_reads_in_window: Optional[int] = None,
                observed_seconds: Optional[float] = None,
                min_observe_seconds: float = 0.0,
                confirm: str = "") -> str:
        """
        一段だけ前進する。各遷移のゲート:
          → DUAL_WRITE : EXPANDED の DDL が全シャードに適用済み（部分適用 = ドリフト）
          → BACKFILLED : backfill_complete=True
          → READ_NEW   : parity_ok=True（新旧カラムの値が一致することの検証）
          → CONTRACTED : 観測期間の経過 + 古いカラムの参照 0 件 + 確認の文言
        """
        nxt = _FORWARD.get(self.state)
        if nxt is None:
            raise TransitionError(f"cannot advance further from {self.state}")

        if nxt == DUAL_WRITE:
            pending = self.ddl_pending(EXPANDED)
            if pending:
                raise GateError(
                    f"shards without the EXPANDED DDL: {pending} — turning on dual-write while "
                    f"only some shards have it makes every new-column write fail on those shards")
        elif nxt == BACKFILLED:
            if not backfill_complete:
                raise GateError("a backfill completion report is required (backfill_complete=True)")
        elif nxt == READ_NEW:
            if not parity_ok:
                raise GateError(
                    "parity between the old and new columns must be verified (parity_ok) — "
                    "this is the real 'deploy'; never switch reads without it")
        elif nxt == CONTRACTED:
            if legacy_reads_in_window is None or observed_seconds is None:
                raise GateError("the legacy-read count and the observation time are required")
            if observed_seconds < min_observe_seconds:
                raise GateError(
                    f"observation window too short: {observed_seconds:.0f}s < {min_observe_seconds:.0f}s — "
                    f"drop the column only after a long enough period with no trouble")
            if legacy_reads_in_window > 0:
                raise GateError(
                    f"{legacy_reads_in_window} legacy column reads seen in the observation window — "
                    f"something still reads it; dropping the column would break that code")
            if confirm != f"CONTRACT {self.name}":
                raise GateError(
                    f"this step cannot be undone; confirm='CONTRACT {self.name}' is required")
            pending = self.ddl_pending(EXPANDED)  # sanity

        self.state = nxt
        if nxt == READ_NEW:
            self.read_new_since = self._clock()
        self._save()
        return self.state

    def rollback(self) -> str:
        """ちょうど一段だけ戻る。CONTRACTED は戻せない。"""
        if self.state == CONTRACTED:
            raise TransitionError(
                "CONTRACTED is the point of no return: the old column is already dropped. "
                "Recovery means restoring from backup and starting a new expand.")
        prev = _ROLLBACK.get(self.state)
        if prev is None:
            raise TransitionError(f"cannot roll back further from {self.state}")
        if self.state == READ_NEW:
            self.read_new_since = None
        self.state = prev
        self._save()
        return self.state

    # ------------------------------------------------------------------ #
    def _save(self):
        if self.path is None:
            return
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps({
            "name": self.name, "old_col": self.old_col, "new_col": self.new_col,
            "shards": self.shards, "state": self.state,
            "ddl_applied": self.ddl_applied, "read_new_since": self.read_new_since,
        }, indent=2))
        tmp.replace(self.path)

    @classmethod
    def load(cls, path: Path) -> "ExpandContract":
        raw = json.loads(Path(path).read_text())
        return cls(name=raw["name"], old_col=raw["old_col"], new_col=raw["new_col"],
                   shards=list(raw["shards"]), path=Path(path), state=raw["state"],
                   ddl_applied=raw.get("ddl_applied", {}),
                   read_new_since=raw.get("read_new_since"))
