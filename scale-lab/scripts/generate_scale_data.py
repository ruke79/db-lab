#!/usr/bin/env python3
"""
大規模データのバルクロード（パイプライン化）。MySQL / PostgreSQL 共用。

scalelab-mysql（--db pg なら scalelab-pg）コンテナの scalelab.orders_big テーブルを
目標の行数まで埋める。二つのエンジンに、同じシードから同じデータが入る。
すでに行があれば max(id) の次から続けて入れる。だから同じテーブルを
1,000 万 → 1 億と増やしながら、規模ごとに measure_at_scale.py を回せる。

パイプライン化: CSV チャンクの生成（複数プロセス）と LOAD DATA（DB）を重ねる。
  生成プロセス群 ──チャンクファイル──> キュー ──> 投入スレッド（チャンク N の投入中に N+1.. を生成）
チャンクは投入の直後に消すので、ディスクに残るのは最大 (workers + queue) 個だけである。

行の内容は id でシードを固定して生成するので、同じ範囲はいつ作っても同じデータになる。

使い方:
  python3 generate_scale_data.py --rows 10000000
  python3 generate_scale_data.py --rows 100000000      # 続けて 1 億まで
  python3 generate_scale_data.py --rows 100000000 --chunk 2000000 --workers 6
  python3 generate_scale_data.py --db pg --rows 10000000   # PostgreSQL（サーバ側の COPY）
"""
import argparse
import os
import queue
import random
import threading
import time
from concurrent.futures import ProcessPoolExecutor
from datetime import date, timedelta
from pathlib import Path

from scalelab_db import ENGINES, cli

LAB_DIR = Path(__file__).resolve().parent.parent
DATA_DIR = LAB_DIR / "data"   # MySQL コンテナの /var/lib/mysql-files、PG コンテナの /import
TABLE = "orders_big"

DDL_MYSQL = f"""
CREATE TABLE IF NOT EXISTS {TABLE} (
    id           BIGINT NOT NULL,
    customer_id  INT NOT NULL,
    order_date   DATE NOT NULL,
    region       VARCHAR(10) NOT NULL,
    status       VARCHAR(20) NOT NULL,
    amount       DECIMAL(10,2) NOT NULL,
    memo         VARCHAR(100) NOT NULL,
    created_at   DATETIME NOT NULL,
    PRIMARY KEY (id)
) ENGINE=InnoDB
"""
DDL_PG = f"""
CREATE TABLE IF NOT EXISTS {TABLE} (
    id           BIGINT NOT NULL PRIMARY KEY,
    customer_id  INT NOT NULL,
    order_date   DATE NOT NULL,
    region       VARCHAR(10) NOT NULL,
    status       VARCHAR(20) NOT NULL,
    amount       NUMERIC(10,2) NOT NULL,
    memo         VARCHAR(100) NOT NULL,
    created_at   TIMESTAMP NOT NULL
)
"""
# 二次インデックスはわざと置かない: measure_at_scale.py が ADD INDEX 自体を測るし、
# 主キー順に入れるだけなら B+ 木の右端に足すだけなので、投入がいちばん速い。

REGIONS = ["APAC", "EU", "NA", "LATAM", "MEA"]
STATUSES = ["PAID", "SHIPPED", "DELIVERED", "CANCELLED", "REFUNDED"]
WORDS = ["express", "gift", "fragile", "bulk", "repeat", "promo", "priority",
         "standard", "return", "subscription", "weekend", "corporate"]
BASE_DATE = date(2020, 1, 1)
DATES = [(BASE_DATE + timedelta(days=d)).isoformat() for d in range(365 * 5)]


def load_sql(engine, name):
    if engine == "mysql":
        return (f"LOAD DATA INFILE '/var/lib/mysql-files/{name}' INTO TABLE {TABLE} "
                "FIELDS TERMINATED BY ',' LINES TERMINATED BY '\\n'")
    return f"COPY {TABLE} FROM '/import/{name}' WITH (FORMAT csv)"


def make_chunk(start_id, n, path):
    """[start_id, start_id+n) の範囲の行を CSV に書く。別のプロセスで実行される。"""
    rnd = random.Random(start_id)
    ri, rc = rnd.randrange, rnd.choice
    lines = []
    for i in range(start_id, start_id + n):
        d = DATES[ri(len(DATES))]
        memo = " ".join(rc(WORDS) for _ in range(ri(4, 9)))
        lines.append(
            f"{i},{ri(1, 5_000_001)},{d},{rc(REGIONS)},{rc(STATUSES)},"
            f"{ri(100, 1_000_000) / 100:.2f},{memo},{d} {ri(24):02d}:{ri(60):02d}:{ri(60):02d}\n")
    tmp = path.with_suffix(".tmp")
    tmp.write_text("".join(lines))
    tmp.rename(path)  # 書き終わってから初めて投入の対象になるように
    return path.name, n


def loader(engine, q, stats, errors):
    while True:
        item = q.get()
        if item is None:
            return
        name, n = item
        try:
            t0 = time.perf_counter()
            cli(engine, load_sql(engine, name))
            stats["load_s"] += time.perf_counter() - t0
            stats["loaded"] += n
        except Exception as e:  # noqa: BLE001
            errors.append(f"{name}: {e}")
        finally:
            (DATA_DIR / name).unlink(missing_ok=True)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", choices=ENGINES, default="mysql")
    ap.add_argument("--rows", type=int, required=True, help="the final target row count")
    ap.add_argument("--chunk", type=int, default=1_000_000, help="rows per chunk")
    ap.add_argument("--workers", type=int, default=max(2, min(8, (os.cpu_count() or 4) // 3)),
                    help="number of CSV generator processes")
    args = ap.parse_args()

    DATA_DIR.mkdir(exist_ok=True)
    engine = args.db
    cli(engine, DDL_MYSQL if engine == "mysql" else DDL_PG)
    current = int(cli(engine, f"SELECT COALESCE(MAX(id), 0) FROM {TABLE}"))
    if current >= args.rows:
        print(f"already {current:,} rows - target {args.rows:,} is not higher, nothing to do")
        return
    todo = args.rows - current
    print(f"[{engine}] {TABLE}: {current:,} rows now -> target {args.rows:,} (adding {todo:,}, "
          f"chunk {args.chunk:,}, {args.workers} generator processes)")

    q = queue.Queue(maxsize=args.workers + 1)
    stats = {"loaded": 0, "load_s": 0.0}
    errors = []
    th = threading.Thread(target=loader, args=(engine, q, stats, errors), daemon=True)
    th.start()

    t0 = time.perf_counter()
    last_report = t0
    starts = range(current + 1, args.rows + 1, args.chunk)
    with ProcessPoolExecutor(max_workers=args.workers) as pool:
        pending = []
        for s in starts:
            n = min(args.chunk, args.rows + 1 - s)
            pending.append(pool.submit(make_chunk, s, n, DATA_DIR / f"chunk_{s:012d}.csv"))
            # 順番に投入してこそ主キーが右端だけに足される → 前のチャンクから順に待ってキューへ入れる
            while len(pending) > args.workers or (pending and pending[0].done()):
                q.put(pending.pop(0).result())
                if errors:
                    break
            now = time.perf_counter()
            if now - last_report > 30:
                last_report = now
                rate = stats["loaded"] / (now - t0)
                eta = (todo - stats["loaded"]) / rate if rate else 0
                print(f"  {current + stats['loaded']:>13,} rows  {rate:,.0f} rows/s  eta ~{eta / 60:.0f} min",
                      flush=True)
            if errors:
                break
        for f in pending:
            if not errors:
                q.put(f.result())
    q.put(None)
    th.join()

    if errors:
        raise SystemExit("load failed:\n  " + "\n  ".join(errors))
    el = time.perf_counter() - t0
    if engine == "pg":
        cli(engine, f"VACUUM (ANALYZE) {TABLE}")  # ヒントビットと可視性マップの整理 — やらないと最初の計測がこの費用を背負う
    total = int(cli(engine, f"SELECT COUNT(*) FROM {TABLE}"))
    print(f"done: {stats['loaded']:,} rows in {el:.0f}s ({stats['loaded'] / el:,.0f} rows/s, "
          f"of which {stats['load_s']:.0f}s was the load itself (LOAD DATA / COPY)) - {total:,} rows in the table")


if __name__ == "__main__":
    main()
