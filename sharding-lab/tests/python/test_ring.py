"""ConsistentHashRing の単体テスト: 決定性、分布、最小の移動。"""
import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "python-app"))
from app.ring import ConsistentHashRing

SHARDS4 = ["shard0", "shard1", "shard2", "shard3"]


def test_deterministic():
    r1 = ConsistentHashRing(SHARDS4, 150)
    r2 = ConsistentHashRing(SHARDS4, 150)
    assert all(r1.resolve(str(k)) == r2.resolve(str(k)) for k in range(1000))


def test_distribution_within_tolerance():
    r = ConsistentHashRing(SHARDS4, 150)
    counts = {}
    n = 20000
    for k in range(1, n + 1):
        counts[r.resolve(str(k))] = counts.get(r.resolve(str(k)), 0) + 1
    for c in counts.values():
        assert 0.15 * n <= c <= 0.35 * n, f"distribution is skewed: {counts}"


def test_minimal_movement_on_add():
    r1 = ConsistentHashRing(SHARDS4, 150)
    r2 = ConsistentHashRing(SHARDS4 + ["shard4"], 150)
    moved = sum(1 for k in range(1, 20001)
                if r1.resolve(str(k)) != r2.resolve(str(k)))
    # 一貫性ハッシュ: 理論値 1/5=20% の近くになるはず（modulo なら ~80%）
    assert 0.15 <= moved / 20000 <= 0.30, f"move rate {moved/200:.1f}%"


def test_moved_keys_only_go_to_new_shard():
    r1 = ConsistentHashRing(SHARDS4, 150)
    r2 = ConsistentHashRing(SHARDS4 + ["shard4"], 150)
    for k in range(1, 20001):
        a, b = r1.resolve(str(k)), r2.resolve(str(k))
        if a != b:
            assert b == "shard4", f"key {k}: {a}->{b} (moved somewhere other than the new shard)"


def test_empty_ring_raises():
    import pytest
    r = ConsistentHashRing([], 150)
    with pytest.raises(Exception):
        r.resolve("1")
