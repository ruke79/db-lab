"""
マイグレーション状態の監視。

コーディネータ CLI が config/migration_state.json を書き換えたら、アプリは
**再起動なしで**その変化に追従しなければならない。無停止リシャーディングなのに
状態を変えるたびにアプリを落とすのでは意味がない。

ここではファイルの mtime を短い周期で確認する方式で実装した。
（本番では etcd / Consul のような設定ストアの watch を使う。原理は同じだ:
 「ルーティングトポロジはコードではなく、ランタイムに変わる設定である」）
"""
import os
import threading
import time
from pathlib import Path
from typing import List, Optional

from .ring import ConsistentHashRing

_DEFAULT_STATE_PATH = Path(__file__).resolve().parent.parent.parent / "config" / "migration_state.json"

# 状態の名前（resharding/state.py と必ず一致していなければならない）
STEADY = "STEADY"
DUAL_WRITE = "DUAL_WRITE"
VERIFIED = "VERIFIED"
CUTOVER = "CUTOVER"
COMPLETED = "COMPLETED"

_READ_FROM_V2 = {CUTOVER, COMPLETED}
_WRITE_BOTH = {DUAL_WRITE, VERIFIED, CUTOVER}


class MigrationAwareRouter:
    """
    read_shard(key)  : 読むときに見るべきシャード（常に 1 つ）
    write_shards(key): 書くときに記録すべきシャードの一覧（1 つまたは 2 つ）

    write_shards[0] は常に read_shard と同じ。
    INSERT のときこのシャードで AUTO_INCREMENT の id を生成し、残りへそのまま複製する
    からであり、また今書いたデータをすぐ読むとき必ず見つけられなければならないからだ。
    """

    def __init__(self, state_path: Optional[Path] = None, poll_interval: float = 2.0,
                 fallback_shards: Optional[List[str]] = None, fallback_vnodes: int = 150):
        self._path = Path(os.environ.get("MIGRATION_STATE", state_path or _DEFAULT_STATE_PATH))
        self._poll_interval = poll_interval
        self._fallback_shards = fallback_shards
        self._fallback_vnodes = fallback_vnodes

        self._lock = threading.Lock()
        self._mtime = None
        self._state = STEADY
        self._ring_v1: Optional[ConsistentHashRing] = None
        self._ring_v2: Optional[ConsistentHashRing] = None
        self._v1_shards: List[str] = []
        self._v2_shards: List[str] = []
        self._last_check = 0.0
        # (state, ring_v1, ring_v2, v1_shards, v2_shards)
        self._snap = (STEADY, None, None, [], [])

        self._reload(force=True)

    # ---------------- ルーティング ---------------- #
    def read_shard(self, key) -> str:
        self._maybe_reload()
        # スナップショットをローカル変数へ一度に読む。
        # フィールドを個別に読むと、リロード途中で「state は新しく ring は古い」組み合わせを見てしまう。
        state, r1, r2, _, _ = self._snap
        if state in _READ_FROM_V2 and r2:
            return r2.resolve(str(key))
        return r1.resolve(str(key))

    def write_shards(self, key) -> List[str]:
        self._maybe_reload()
        state, r1, r2, _, _ = self._snap
        primary = (r2 if state in _READ_FROM_V2 and r2 else r1).resolve(str(key))
        if state not in _WRITE_BOTH or r2 is None:
            return [primary]
        other = r1 if state in _READ_FROM_V2 else r2
        secondary = other.resolve(str(key))
        return [primary] if secondary == primary else [primary, secondary]

    # ---------------- 状態の参照 ---------------- #
    def info(self) -> dict:
        self._maybe_reload()
        state, _, r2, v1, v2 = self._snap
        return {
            "state": state,
            "ringV1": v1,
            "ringV2": v2 or None,
            "readsFrom": "ring_v2" if state in _READ_FROM_V2 else "ring_v1",
            "dualWrite": state in _WRITE_BOTH and r2 is not None,
        }

    # ---------------- 内部 ---------------- #
    def _maybe_reload(self):
        now = time.time()
        if now - self._last_check < self._poll_interval:
            return
        self._last_check = now
        self._reload()

    def _reload(self, force: bool = False):
        import json

        with self._lock:
            try:
                mtime = self._path.stat().st_mtime
            except FileNotFoundError:
                if force:
                    self._apply_fallback()
                return

            if not force and mtime == self._mtime:
                return

            try:
                with open(self._path, "r", encoding="utf-8") as f:
                    raw = json.load(f)
            except (json.JSONDecodeError, OSError):
                # コーディネータが書き込み中かもしれない -> 次のポーリングで再試行
                return

            # すべてローカルに作って検証したあと、スナップショットのタプル 1 つだけを代入する。
            new_state = raw.get("state", STEADY)
            v1 = raw.get("ring_v1") or {}
            new_v1 = list(v1.get("shards") or [])
            if not new_v1:
                return  # 有効な JSON だが中身が無い（書き込み途中など）-> 既存を保つ

            new_r1 = ConsistentHashRing(new_v1, int(v1.get("virtual_nodes", 150)))
            v2 = raw.get("ring_v2")
            new_v2, new_r2 = [], None
            if v2:
                new_v2 = list(v2.get("shards") or [])
                if not new_v2:
                    return
                new_r2 = ConsistentHashRing(new_v2, int(v2.get("virtual_nodes", 150)))
            # dual-write / cutover 状態なのに v2 が無いのは矛盾 -> 反映を拒否
            if new_state in (_WRITE_BOTH | _READ_FROM_V2) and new_r2 is None:
                return

            self._mtime = mtime
            self._snap = (new_state, new_r1, new_r2, new_v1, new_v2)

    def _apply_fallback(self):
        r1 = ConsistentHashRing(self._fallback_shards, self._fallback_vnodes)
        self._snap = (STEADY, r1, None, list(self._fallback_shards), [])
