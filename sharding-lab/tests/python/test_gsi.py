"""GSI: ルーティング、dual-write、障害時の復旧ログ。"""
import sys
from pathlib import Path
from contextlib import contextmanager
sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "python-app"))
from app.gsi import GlobalSecondaryIndex
from app.ring import ConsistentHashRing


class FakePool:
    def __init__(self):
        self.stores, self.dead = {}, set()

    @contextmanager
    def connection(self, sid):
        st = self.stores.setdefault(sid, {"map": {}, "repairs": []})
        dead = sid in self.dead
        class Cur:
            def execute(s, sql, params=None):
                if dead:
                    raise RuntimeError("down")
                if "INSERT INTO order_index" in sql:
                    st["map"][params[0]] = params[1]
                elif "SELECT customer_id" in sql:
                    s._r = (st["map"][params[0]],) if params[0] in st["map"] else None
                elif "index_repair_log" in sql and "INSERT" in sql:
                    st["repairs"].append(params)
            def fetchone(s): return getattr(s, "_r", None)
            def close(s): pass
        class Conn:
            def cursor(s): return Cur()
            def commit(s): pass
        yield Conn()


class SteadyRouter:
    def __init__(self):
        self.ring = ConsistentHashRing(["shard0","shard1","shard2","shard3"], 150)
    def read_shard(self, k): return self.ring.resolve(str(k))
    def write_shards(self, k): return [self.read_shard(k)]


class DualRouter(SteadyRouter):
    def __init__(self):
        super().__init__()
        self.ring2 = ConsistentHashRing(["shard0","shard1","shard2","shard3","shard4"], 150)
    def write_shards(self, k):
        a, b = self.ring.resolve(str(k)), self.ring2.resolve(str(k))
        return [a] if a == b else [a, b]


def test_roundtrip():
    pool, gsi = FakePool(), None
    gsi = GlobalSecondaryIndex(pool, SteadyRouter())
    assert gsi.put(200, 12345, "x") is None
    assert gsi.route_order_id(200) == (12345, SteadyRouter().read_shard(12345))


def test_dual_write_writes_both_positions():
    pool = FakePool()
    r = DualRouter()
    gsi = GlobalSecondaryIndex(pool, r)
    moved = next(k for k in range(1, 5000) if len(r.write_shards(k)) == 2)
    a, b = r.write_shards(moved)
    gsi.put(moved, 1, "x")
    assert pool.stores[a]["map"][moved] == 1
    assert pool.stores[b]["map"][moved] == 1  # cutover 後の参照を保証する


def test_failure_logs_repair_on_order_shard():
    pool = FakePool()
    r = SteadyRouter()
    gsi = GlobalSecondaryIndex(pool, r)
    target = gsi.mapping_shard(300)
    pool.dead.add(target)
    assert gsi.put(300, 7, "orderShard") == target
    assert len(pool.stores["orderShard"]["repairs"]) == 1
    pool.dead.clear()
    assert gsi.route_order_id(300) is None  # 未復旧 -> 見つからない（dangling を防ぐ）
