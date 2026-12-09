"""
バックアップ一貫性のシミュレーション。

MySQL なしで「なぜ逐次バックアップは壊れ、フェンスバックアップは壊れないのか」を実際に再現する。

モデル:
  - シャード 4 つ。各シャードは（時刻 -> その時刻までにコミットされた行の集合）で表す
  - シャードをまたぐ書き込み: 注文は shardA へ、GSI のマッピングは shardB へ（ほぼ常に別のシャード）
  - 逐次バックアップ: シャードごとにスナップショットの時刻が違う（t, t+1, t+2, t+3）
  - フェンスバックアップ: すべてのシャードのスナップショット時刻が同じ（t_fixed）

検証の基準は verify_consistency.py と同じ不変条件（I1 / I2）だ。
"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "scripts"))
from verify_consistency import verify  # noqa: E402


class FakeCluster:
    """時間が流れるシャードクラスタ。各書き込みは（時刻, シャード, 種類, order_id, customer_id）。"""

    def __init__(self, shard_count=4):
        self.shard_count = shard_count
        self.writes = []  # (t, shard, kind, order_id, customer_id)
        self.clock = 0

    def _order_shard(self, customer_id):
        return f"shard{customer_id % self.shard_count}"

    def _mapping_shard(self, order_id):
        # order_id のハッシュにもとづく（実際の GSI と同じ原理: 注文シャードとは普通異なる）
        return f"shard{(order_id * 7 + 3) % self.shard_count}"

    def place_order(self, order_id, customer_id):
        """シャードをまたぐ書き込み: 注文とマッピングが別々のシャードへ順に記録される。"""
        self.clock += 1
        self.writes.append((self.clock, self._order_shard(customer_id),
                            "order", order_id, customer_id))
        self.clock += 1
        self.writes.append((self.clock, self._mapping_shard(order_id),
                            "mapping", order_id, customer_id))

    def snapshot(self, shard_cutoffs):
        """
        shard_cutoffs: {shard -> そのシャードのスナップショット時刻}
        各シャードは自分の cutoff 以下の書き込みだけを含む（= その時点の MVCC ビュー）。
        """
        orders, mappings = {}, {}
        for t, shard, kind, oid, cid in self.writes:
            if t <= shard_cutoffs[shard]:
                (orders if kind == "order" else mappings)[oid] = cid
        return orders, mappings


def _build_cluster(n_orders=300):
    c = FakeCluster()
    for i in range(1, n_orders + 1):
        c.place_order(order_id=1000 + i, customer_id=(i * 37) % 5000)
    return c


def test_sequential_backup_produces_inconsistency():
    """逐次バックアップ（シャードごとにスナップショット時刻が違う）-> 不変条件の違反が起きるはず。"""
    c = _build_cluster()
    last = c.clock
    # shard0 は早く、shard3 は遅くダンプされる（実際の逐次バックアップの時差）
    cutoffs = {f"shard{i}": last - (3 - i) * 40 for i in range(4)}
    orders, mappings = c.snapshot(cutoffs)
    results = verify(orders, mappings)
    failed = [name for name, ok, _ in results if not ok]
    assert failed, "a sequential backup produced no inconsistency (check the simulation setup)"


def test_fenced_backup_is_consistent():
    """フェンスバックアップ（全シャードが同じ時刻のスナップショット）-> 不変条件をすべて満たすはず。"""
    c = _build_cluster()
    # フェンスで書き込みを止めたうえで、全シャードで同じ時点を固定する
    fixed = c.clock
    cutoffs = {f"shard{i}": fixed for i in range(4)}
    orders, mappings = c.snapshot(cutoffs)
    for name, ok, detail in verify(orders, mappings):
        assert ok, f"fenced backup still violated {name}: {detail}"


def test_fence_must_stop_writes_before_snapshot():
    """
    フェンスは掛けたが、書き込みが実際には止まっていなかった場合（静止確認を省いた場合）を再現する。
    -> 半分だけのトランザクションが捉えられ、不変条件が崩れる。だから quiescence の確認が必要だ。
    """
    c = _build_cluster()
    # 注文だけが書かれ、マッピングがまだ書かれていない瞬間にスナップショットを固定する
    c.clock += 1
    c.writes.append((c.clock, c._order_shard(42), "order", 99999, 42))
    mid = c.clock  # マッピング書き込みの直前
    c.clock += 1
    c.writes.append((c.clock, c._mapping_shard(99999), "mapping", 99999, 42))

    cutoffs = {f"shard{i}": mid for i in range(4)}
    orders, mappings = c.snapshot(cutoffs)
    results = dict((name, ok) for name, ok, _ in verify(orders, mappings))
    assert not results["I1 every order has a GSI mapping"], \
        "a half-written transaction was captured, yet I1 passed"


def test_verify_detects_orphan_mapping():
    """孤児マッピング（注文の無いマッピング）も捉えられるか。"""
    orders = {1: 100, 2: 200}
    mappings = {1: 100, 2: 200, 3: 300}  # 3 番の注文は存在しない
    results = dict((name, ok) for name, ok, _ in verify(orders, mappings))
    assert not results["I2 no orphan mappings (dangling pointer)"]


def test_verify_detects_customer_mismatch():
    """マッピングが誤った顧客を指している場合。"""
    orders = {1: 100}
    mappings = {1: 999}  # 実際の注文の customer_id は 100 なのに 999 を指している
    results = dict((name, ok) for name, ok, _ in verify(orders, mappings))
    assert not results["I3 mapping customer_id matches"]
