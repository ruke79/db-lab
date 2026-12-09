"""
GSI（order_index）のリシャーディング移動。

注文（orders）は customer_id でルーティングされるが、マッピング（order_index）は order_id で
ルーティングされる。したがってリシャーディングの際、2 つのテーブルの「移動の対象」は互いに異なる:
  - orders     : v1(customer_id) != v2(customer_id) である顧客の行
  - order_index: v1(order_id)    != v2(order_id)    であるマッピングの行

このモジュールは order_index 側を担う。backfill / cleanup は再実行しても安全（冪等）。
ランタイムの新規マッピングは gsi.put が write_shards(order_id) で両方に書く（dual-write）ので、
ここでは過去のマッピングの移動だけを処理すればよい。
"""
import sys
from pathlib import Path
from typing import Dict, List

from .db import connect, load_shard_registry

# アプリと同じリング実装を再利用する（router.py と同じ理由: 複製はずれる危険がある）。
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "python-app"))
from app.ring import ConsistentHashRing  # noqa: E402


def _ring(spec):
    return ConsistentHashRing(list(spec.shards), spec.virtual_nodes)

_UPSERT = ("INSERT INTO order_index (order_id, customer_id) VALUES (%s, %s) "
           "ON DUPLICATE KEY UPDATE customer_id = VALUES(customer_id)")


def backfill_index(spec_v1, spec_v2, batch: int = 2000, log=print) -> Dict[str, int]:
    """v1 の位置にあるマッピングのうち、v2 の位置が違うものを v2 の位置へコピーする。"""
    registry = load_shard_registry()
    r2 = _ring(spec_v2)
    moved: Dict[str, int] = {}
    for src in spec_v1.shards:
        with connect(src, registry) as conn:
            cur = conn.cursor()
            cur.execute("SELECT order_id, customer_id FROM order_index")
            rows = cur.fetchall()
            cur.close()

        by_target: Dict[str, List] = {}
        for oid, cid in rows:
            dst = r2.resolve(str(oid))
            if dst != src:
                by_target.setdefault(dst, []).append((oid, cid))

        for dst, entries in by_target.items():
            with connect(dst, registry) as tconn:
                tcur = tconn.cursor()
                for i in range(0, len(entries), batch):
                    tcur.executemany(_UPSERT, entries[i:i + batch])
                tconn.commit()
                tcur.close()
            moved[dst] = moved.get(dst, 0) + len(entries)
            log(f"[index-backfill] {src} -> {dst}: {len(entries):,}")

    total = sum(moved.values())
    log(f"[index-backfill] mappings moved: {total:,}")
    return moved


def cleanup_index(current_spec, log=print) -> Dict[str, int]:
    """現在のリング基準で、自分のシャードに属さないマッピング行を削除する（COMPLETED 以降）。"""
    registry = load_shard_registry()
    ring = _ring(current_spec)
    removed: Dict[str, int] = {}
    for shard in current_spec.shards:
        with connect(shard, registry) as conn:
            cur = conn.cursor()
            cur.execute("SELECT order_id FROM order_index")
            ids = [r[0] for r in cur.fetchall()]
            stale = [oid for oid in ids if ring.resolve(str(oid)) != shard]
            if stale:
                for i in range(0, len(stale), 1000):
                    chunk = stale[i:i + 1000]
                    ph = ",".join(["%s"] * len(chunk))
                    cur.execute(f"DELETE FROM order_index WHERE order_id IN ({ph})", chunk)
                conn.commit()
            cur.close()
        removed[shard] = len(stale)
        if stale:
            log(f"[index-cleanup] {shard}: deleted {len(stale):,}")
    return removed


def pending_index_repairs(shards: List[str], log=print) -> Dict[str, int]:
    """シャードごとの未復旧マッピング数。verify が cutover のゲートとして使う。"""
    registry = load_shard_registry()
    out: Dict[str, int] = {}
    for sid in shards:
        try:
            with connect(sid, registry) as conn:
                cur = conn.cursor()
                cur.execute("SELECT count(*) FROM index_repair_log WHERE repaired_at IS NULL")
                out[sid] = cur.fetchone()[0]
                cur.close()
        except Exception as exc:  # noqa: BLE001
            log(f"  [warn] could not query {sid}: {type(exc).__name__}")
            out[sid] = -1
    return out
