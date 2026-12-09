"""
リシャーディングの状態機械。

無停止リシャーディングの要点は「読み取りと書き込みを別の時点で切り替える」ことだ。
まず書き込みを両方へ送っておき（dual-write）、過去のデータを移し（backfill）、
検証が終わってはじめて読み取りを新しいリングへ渡す（cutover）。

    STEADY
      | begin-dual-write        読み: v1   書き: v1
      v
    DUAL_WRITE                  読み: v1   書き: v1 + v2
      |                         (この時点から「新しく入ってくる」データは既に両方にある)
      | backfill                (過去のデータを v1 -> v2 へコピーする。ルーティングはそのまま)
      v
    VERIFIED                    読み: v1   書き: v1 + v2
      | cutover                 (検証に通った。ここで読み取りを渡す)
      v
    CUTOVER                     読み: v2   書き: v1 + v2
      |                         (まだ v1 にも書いているので即座にロールバックできる — もっとも重要な安全弁)
      | complete
      v
    COMPLETED                   読み: v2   書き: v2
      | cleanup                 (v2 基準で誤った位置に残った行を v1 から削除する)
      v
    STEADY (ring_v1 := ring_v2)

ロールバックできる区間: DUAL_WRITE / VERIFIED / CUTOVER
  - この区間では v1 が最新のまま保たれるので、読み取りを v1 へ戻すだけでよい。
COMPLETED 以降: v1 への書き込みが絶たれるので、戻すには逆方向のバックフィルが必要になる。
"""
import json
import os
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import List, Optional

STEADY = "STEADY"
DUAL_WRITE = "DUAL_WRITE"
VERIFIED = "VERIFIED"
CUTOVER = "CUTOVER"
COMPLETED = "COMPLETED"

ALL_STATES = [STEADY, DUAL_WRITE, VERIFIED, CUTOVER, COMPLETED]

# 読み取りを新しいリング（v2）で行う状態
_READ_FROM_V2 = {CUTOVER, COMPLETED}
# 2 つのリングの両方に書く状態
_WRITE_BOTH = {DUAL_WRITE, VERIFIED, CUTOVER}
# 戻すことができる状態
ROLLBACK_SAFE = {DUAL_WRITE, VERIFIED, CUTOVER}

DEFAULT_STATE_PATH = Path(__file__).resolve().parent.parent / "config" / "migration_state.json"


@dataclass(frozen=True)
class RingSpec:
    shards: List[str]
    virtual_nodes: int

    @staticmethod
    def from_dict(d) -> Optional["RingSpec"]:
        if not d:
            return None
        return RingSpec(shards=list(d["shards"]), virtual_nodes=int(d["virtual_nodes"]))

    def to_dict(self):
        return {"shards": list(self.shards), "virtual_nodes": self.virtual_nodes}


@dataclass
class MigrationState:
    state: str
    ring_v1: RingSpec
    ring_v2: Optional[RingSpec]
    updated_at: Optional[str] = None

    @property
    def reads_from_v2(self) -> bool:
        return self.state in _READ_FROM_V2

    @property
    def writes_both(self) -> bool:
        return self.state in _WRITE_BOTH and self.ring_v2 is not None

    @property
    def rollback_safe(self) -> bool:
        return self.state in ROLLBACK_SAFE

    def to_dict(self):
        return {
            "state": self.state,
            "ring_v1": self.ring_v1.to_dict(),
            "ring_v2": self.ring_v2.to_dict() if self.ring_v2 else None,
            "updated_at": self.updated_at,
            "note": "the coordinator CLI updates this file; do not edit it by hand.",
        }


def state_path() -> Path:
    return Path(os.environ.get("MIGRATION_STATE", DEFAULT_STATE_PATH))


def load_state(path: Optional[Path] = None) -> MigrationState:
    p = path or state_path()
    with open(p, "r", encoding="utf-8") as f:
        raw = json.load(f)
    return MigrationState(
        state=raw["state"],
        ring_v1=RingSpec.from_dict(raw["ring_v1"]),
        ring_v2=RingSpec.from_dict(raw.get("ring_v2")),
        updated_at=raw.get("updated_at"),
    )


def save_state(st: MigrationState, path: Optional[Path] = None) -> None:
    p = path or state_path()
    st.updated_at = datetime.now(timezone.utc).isoformat()
    tmp = Path(str(p) + ".tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(st.to_dict(), f, indent=2, ensure_ascii=False)
        f.write("\n")
    # アトミックな差し替え: アプリが書きかけのファイルを読むのを防ぐ
    os.replace(tmp, p)
