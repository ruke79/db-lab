"""
Consistent Hashing のリング — Spring 実装（ConsistentHashRing.java）と完全に同じ結果を出さなければならない。

注意: Java のハッシュ関数は MD5 digest の先頭 8 バイトを *符号つき 64 ビット long* として読む。
Python の int は任意精度なので、素朴に int.from_bytes すると常に正の値になり、
その結果リング上の並び順が Java と変わってルーティング結果がずれる。
そこで下の _hash() で 2^63 以上の値を負に戻し、Java のオーバーフロー挙動を再現する。
"""
import bisect
import hashlib
from typing import Dict, List

_TWO_POW_63 = 1 << 63
_TWO_POW_64 = 1 << 64


def _hash(key: str) -> int:
    digest = hashlib.md5(key.encode("utf-8")).digest()
    value = int.from_bytes(digest[:8], "big")
    # Java の signed long オーバーフローの再現
    return value - _TWO_POW_64 if value >= _TWO_POW_63 else value


class ConsistentHashRing:
    def __init__(self, shard_ids: List[str], virtual_nodes_per_shard: int = 150):
        self.virtual_nodes_per_shard = virtual_nodes_per_shard
        self._ring: Dict[int, str] = {}
        self._sorted_hashes: List[int] = []
        for shard_id in shard_ids:
            self.add_shard(shard_id, rebuild=False)
        self._rebuild()

    def add_shard(self, shard_id: str, rebuild: bool = True) -> None:
        for i in range(self.virtual_nodes_per_shard):
            self._ring[_hash(f"{shard_id}#vnode{i}")] = shard_id
        if rebuild:
            self._rebuild()

    def remove_shard(self, shard_id: str) -> None:
        self._ring = {h: s for h, s in self._ring.items() if s != shard_id}
        self._rebuild()

    def resolve(self, key: str) -> str:
        """このキーがルーティングされる物理シャード id を返す"""
        if not self._sorted_hashes:
            raise RuntimeError("the shard ring is empty")
        h = _hash(str(key))
        # Java の TreeMap.ceilingEntry と同じ: h 以上の最初の仮想ノード
        idx = bisect.bisect_left(self._sorted_hashes, h)
        if idx == len(self._sorted_hashes):
            idx = 0  # リングの末尾を越えたら先頭へ wrap-around
        return self._ring[self._sorted_hashes[idx]]

    def virtual_node_count(self) -> int:
        return len(self._ring)

    def _rebuild(self) -> None:
        self._sorted_hashes = sorted(self._ring.keys())
