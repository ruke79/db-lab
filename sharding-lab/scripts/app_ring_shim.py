"""backfill_index がアプリと同じリングを使えるようにするアダプタ。"""
import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "python-app"))
from app.ring import ConsistentHashRing


def make_ring(shards, vnodes=150):
    return ConsistentHashRing(list(shards), vnodes)
