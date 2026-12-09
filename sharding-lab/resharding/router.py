"""
マイグレーションを認識するルータ。

3 つのアプリ（Spring / Python / Node）がすべて同じように実装しなければならない
ルーティング規則を、Python の参照実装として定義する。

要となる規則:
  - read_shard(key)  : このキーを読むときに見るべきシャード（常にちょうど 1 つ）
  - write_shards(key): このキーを書くときに記録すべきシャードの一覧（1 つまたは 2 つ）

write_shards の最初の要素は常に read_shard と同じ。
それが重要な理由: INSERT のとき AUTO_INCREMENT で id を作る「主シャード」でなければならず、
その id を残りのシャードへそのまま複製してこそ両方のデータが一致するからだ。
（主シャードが読み取り先と違うと、今書いたデータをすぐ読むときに見つけられないことがある）
"""
import sys
from pathlib import Path
from typing import List

from .state import MigrationState

# python-app のリング実装をそのまま再利用する。
# 複製を作ると 2 つの実装が互いにずれる危険があるので、意図して import している。
_PYTHON_APP = Path(__file__).resolve().parent.parent / "python-app"
if str(_PYTHON_APP) not in sys.path:
    sys.path.insert(0, str(_PYTHON_APP))

from app.ring import ConsistentHashRing  # noqa: E402


class MigrationAwareRouter:
    def __init__(self, migration_state: MigrationState):
        self.state = migration_state
        self.ring_v1 = ConsistentHashRing(
            migration_state.ring_v1.shards, migration_state.ring_v1.virtual_nodes
        )
        self.ring_v2 = (
            ConsistentHashRing(
                migration_state.ring_v2.shards, migration_state.ring_v2.virtual_nodes
            )
            if migration_state.ring_v2
            else None
        )

    def read_shard(self, key) -> str:
        if self.state.reads_from_v2 and self.ring_v2:
            return self.ring_v2.resolve(str(key))
        return self.ring_v1.resolve(str(key))

    def write_shards(self, key) -> List[str]:
        primary = self.read_shard(key)
        if not self.state.writes_both or self.ring_v2 is None:
            return [primary]

        other_ring = self.ring_v1 if self.state.reads_from_v2 else self.ring_v2
        secondary = other_ring.resolve(str(key))
        # 2 つのリングが同じシャードを指すなら、書くのは一度だけ
        return [primary] if secondary == primary else [primary, secondary]

    def v1_shard(self, key) -> str:
        return self.ring_v1.resolve(str(key))

    def v2_shard(self, key) -> str:
        if self.ring_v2 is None:
            raise RuntimeError("ring_v2 is not configured")
        return self.ring_v2.resolve(str(key))

    def moves(self, key) -> bool:
        """リシャーディングでこのキーの所属シャードが変わるか"""
        if self.ring_v2 is None:
            return False
        return self.v1_shard(key) != self.v2_shard(key)
