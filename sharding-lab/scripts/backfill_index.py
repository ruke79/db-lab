#!/usr/bin/env python3
"""
既存の注文のマッピングを order_index へ埋める（GSI を導入するとき 1 回だけ実行する）。

GSI を後から追加すると、それ以前に作られた注文にはマッピングが無い。
このスクリプトが全シャードの既存 orders を走査して order_index を埋める。

各注文の order_id をリングに入れてマッピングがあるべきシャードを決め、そこへ書く。
再実行しても安全（冪等）: ON DUPLICATE KEY UPDATE。

使い方:
  python3 scripts/backfill_index.py
"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from resharding.db import connect, load_shard_registry  # noqa: E402
from resharding.state import load_state  # noqa: E402
from app_ring_shim import make_ring  # noqa: E402


def main():
    registry = load_shard_registry()
    state = load_state()
    shards = state.ring_v2.shards if state.ring_v2 else state.ring_v1.shards
    ring = make_ring(shards)

    print(f"[backfill-index] target shards: {shards}")
    total_mapped = 0

    for src in shards:
        # 各シャードのすべての注文を読む
        with connect(src, registry) as conn:
            cur = conn.cursor()
            cur.execute("SELECT id, customer_id FROM orders")
            rows = cur.fetchall()
            cur.close()

        print(f"[backfill-index] {src}: {len(rows):,} orders")

        # order_id でマッピングシャードを決め、グループ化する
        by_target = {}
        for order_id, customer_id in rows:
            target = ring.resolve(str(order_id))
            by_target.setdefault(target, []).append((order_id, customer_id))

        # 対象シャードごとにバッチで挿入する
        for target, entries in by_target.items():
            with connect(target, registry) as tconn:
                tcur = tconn.cursor()
                tcur.executemany(
                    "INSERT INTO order_index (order_id, customer_id) VALUES (%s, %s) "
                    "ON DUPLICATE KEY UPDATE customer_id = VALUES(customer_id)",
                    entries,
                )
                tconn.commit()
                tcur.close()
            total_mapped += len(entries)

    print(f"[backfill-index] done: created {total_mapped:,} mappings")


if __name__ == "__main__":
    main()
