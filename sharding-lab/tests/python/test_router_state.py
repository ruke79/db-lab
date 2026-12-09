"""MigrationAwareRouter: 状態ごとのルーティング規則と、不完全なファイルへの防御。"""
import json, os, sys, time, tempfile
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "python-app"))
from app.migration import MigrationAwareRouter


def make(state_dict, poll=0.01):
    d = tempfile.mkdtemp()
    sp = os.path.join(d, "st.json")
    json.dump(state_dict, open(sp, "w"))
    return MigrationAwareRouter(state_path=sp, poll_interval=poll), sp


V1 = {"shards": ["shard0", "shard1", "shard2", "shard3"], "virtual_nodes": 150}
V2 = {"shards": ["shard0", "shard1", "shard2", "shard3", "shard4"], "virtual_nodes": 150}


def test_steady_single_write():
    r, _ = make({"state": "STEADY", "ring_v1": V1, "ring_v2": None})
    for k in range(1, 200):
        ws = r.write_shards(k)
        assert len(ws) == 1 and ws[0] == r.read_shard(k)


def test_dual_write_invariant_first_equals_read():
    r, _ = make({"state": "DUAL_WRITE", "ring_v1": V1, "ring_v2": V2})
    for k in range(1, 500):
        ws = r.write_shards(k)
        assert ws[0] == r.read_shard(k)  # 要となる不変条件


def test_cutover_reads_v2():
    r, _ = make({"state": "CUTOVER", "ring_v1": V1, "ring_v2": V2})
    moved = [k for k in range(1, 2000)
             if len(r.write_shards(k)) == 2]
    assert moved, "there should be keys that move"
    # cutover では read が v2 になり、write の最初の要素も v2 になる
    k = moved[0]
    assert r.write_shards(k)[0] == r.read_shard(k)


def test_rejects_empty_shards_file():
    r, sp = make({"state": "STEADY", "ring_v1": V1, "ring_v2": None})
    before = r.read_shard(1)
    json.dump({"state": "STEADY", "ring_v1": {"shards": [], "virtual_nodes": 150}},
              open(sp, "w"))
    time.sleep(0.02); os.utime(sp)
    assert r.read_shard(1) == before  # 既存のスナップショットを保つ


def test_rejects_contradictory_state():
    r, sp = make({"state": "STEADY", "ring_v1": V1, "ring_v2": None})
    json.dump({"state": "DUAL_WRITE", "ring_v1": V1, "ring_v2": None}, open(sp, "w"))
    time.sleep(0.02); os.utime(sp)
    assert r.info()["state"] == "STEADY"  # 矛盾したファイルの反映を拒否する
