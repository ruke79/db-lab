#!/usr/bin/env python3
"""
リシャーディング実習用の大量データシーダ。

アプリの API を通さず、リングの計算で宛先を直接決めて INSERT する。
（数十万件を HTTP で入れるのは遅すぎる）

使い方:
    python3 scripts/seed_shards.py                 # 既定で 200,000 件
    ROWS=1000000 python3 scripts/seed_shards.py
"""
import os
import random
import sys
from datetime import date, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from resharding.db import connect, load_shard_registry  # noqa: E402
from resharding.state import load_state  # noqa: E402
from resharding.router import MigrationAwareRouter  # noqa: E402

ROWS = int(os.environ.get("ROWS", 200_000))
CUSTOMERS = int(os.environ.get("CUSTOMERS", 50_000))
BATCH = int(os.environ.get("BATCH", 1000))
SEED = int(os.environ.get("SEED", 42))

REGIONS = ["US", "EU", "APAC", "LATAM", "MEA"]
STATUSES = ["PENDING", "PAID", "SHIPPED", "DELIVERED", "CANCELLED"]
START = date(2024, 1, 1)

INSERT = (
    "INSERT INTO orders (customer_id, order_date, region, amount, status) "
    "VALUES (%s, %s, %s, %s, %s)"
)


def main():
    random.seed(SEED)
    st = load_state()
    if st.state != "STEADY":
        sys.exit(f"seed only in the STEADY state; current state: {st.state}")

    router = MigrationAwareRouter(st)
    registry = load_shard_registry()
    shard_ids = st.ring_v1.shards

    print(f"[seed] loading {ROWS:,} rows into {len(shard_ids)} shards: {', '.join(shard_ids)}")

    buffers = {sid: [] for sid in shard_ids}
    conns = {}
    counts = {sid: 0 for sid in shard_ids}

    ctxs = []
    try:
        for sid in shard_ids:
            ctx = connect(sid, registry)
            ctxs.append(ctx)
            conns[sid] = ctx.__enter__()

        for i in range(1, ROWS + 1):
            customer_id = random.randint(1, CUSTOMERS)
            row = (
                customer_id,
                START + timedelta(days=random.randint(0, 364)),
                random.choice(REGIONS),
                round(random.uniform(5.0, 5000.0), 2),
                random.choice(STATUSES),
            )
            sid = router.v1_shard(customer_id)
            buffers[sid].append(row)

            if len(buffers[sid]) >= BATCH:
                _flush(conns[sid], buffers[sid])
                counts[sid] += len(buffers[sid])
                buffers[sid].clear()

            if i % 50_000 == 0:
                print(f"  ... {i:,} / {ROWS:,}")

        for sid, buf in buffers.items():
            if buf:
                _flush(conns[sid], buf)
                counts[sid] += len(buf)
    finally:
        for ctx in ctxs:
            ctx.__exit__(None, None, None)

    print("[seed] done. rows loaded per shard:")
    for sid in shard_ids:
        print(f"  {sid:8s} {counts[sid]:>10,}")


def _flush(conn, rows):
    cur = conn.cursor()
    cur.executemany(INSERT, rows)
    conn.commit()
    cur.close()


if __name__ == "__main__":
    main()
