#!/usr/bin/env python3
"""
大規模テーブルで運用作業にかかる時間を実測する（「Big Table 問題」）。MySQL / PostgreSQL 共用。

同じテーブルを規模ごと（1,000 万 → 1 億 ...）に測って results/ に積み、
compare_scales.py で「データが 10 倍のとき、時間は何倍か」を判定する。

測る項目
  共通（速い）
    table_size        テーブル + インデックスのサイズ      → 線形
    point_lookup      主キー 1 件の検索                    → 規模に関係ないはず
    count_star        SELECT COUNT(*)                      → 線形（全件スキャン）
  --include-alter（遅い: 1 億行なら数十分）
    MySQL
      add_column_instant   ADD COLUMN, ALGORITHM=INSTANT          → 定数（メタデータだけ）
      add_index_inplace    ADD INDEX, INPLACE, LOCK=NONE          → 線形、書き込みは通る
      rebuild_inplace      FORCE, INPLACE, LOCK=NONE              → 線形、書き込みは通る
      rebuild_copy         FORCE, COPY (LOCK=SHARED)              → 線形、書き込み停止（読み取りは通る）
    PostgreSQL
      add_column_instant   ADD COLUMN (NULL)                      → 定数（カタログだけ）
      add_index_concurrently  CREATE INDEX CONCURRENTLY           → 線形、書き込みは通る
      add_index_blocking   CREATE INDEX                           → 線形、書き込み停止（読み取りは通る）
      alter_type_rewrite   ALTER COLUMN customer_id TYPE int↔bigint → テーブル再書き込み、読み書き停止
      rebuild_vacuum_full  VACUUM FULL                            → テーブル再書き込み、読み書き停止
      （PG には MySQL の INPLACE 再構築に当たる組み込みのオンライン再書き込みがない — pg_repack のような拡張の領域）
  --include-backup
    dump_logical      mysqldump --single-transaction / pg_dump  → 線形

ALTER のあいだは別のコネクション 2 本が同じテーブルへ INSERT（書き込み）と主キー検索（読み取り）を送り続け、
1 件あたりの最大待ち時間（write_stall_max_s / read_stall_max_s）を計る。
運用では「ALTER が何分かかった」よりも「そのあいだサービスが何秒止まった」のほうが大事である。

ALTER が変えたスキーマは、測定の直後に戻す（カラムやインデックスの削除は速い）。
alter_type_rewrite は戻すと再書き込みがもう一度起きるので戻さず、
実行ごとに int → bigint、bigint → int と向きを変える（どちらも全体の再書き込み）。

使い方:
  python3 measure_at_scale.py                       # MySQL、既定の項目だけ
  python3 measure_at_scale.py --include-alter --include-backup
  python3 measure_at_scale.py --db pg --include-alter --include-backup
結果: results/scale-<エンジン>-<行数>-<時刻>.json
"""
import argparse
import json
import platform
import statistics
import subprocess
import threading
import time
from datetime import datetime
from pathlib import Path

from scalelab_db import ENGINES, connect, container

LAB_DIR = Path(__file__).resolve().parent.parent
RESULTS_DIR = LAB_DIR / "results"
TABLE = "orders_big"
WRITER_ID_BASE = 9_000_000_000_000  # 計測用の書き込みは、実データと重ならない id 帯を使う


def q(cur, sql, params=None):
    cur.execute(sql, params)
    return cur.fetchall() if cur.description else None


def timed(cur, sql):
    t0 = time.perf_counter()
    q(cur, sql)
    return time.perf_counter() - t0


class Prober(threading.Thread):
    """ALTER のあいだ同じテーブルへ書き込み（INSERT）または読み取り（主キー検索）を送り続け、1 件あたりの遅延を記録する。"""

    def __init__(self, engine, kind, max_id, interval=0.05):
        super().__init__(daemon=True)
        self.engine, self.kind, self.max_id, self.interval = engine, kind, max_id, interval
        self.latencies = []
        self.errors = 0
        self._halt = threading.Event()
        self._next_id = WRITER_ID_BASE + int(time.time() * 1000) % 1_000_000_000

    def run(self):
        conn = connect(self.engine)
        cur = conn.cursor()
        ph = "%s"  # mysql-connector と psycopg2 のどちらも %s
        k = 0
        while not self._halt.is_set():
            t0 = time.perf_counter()
            try:
                if self.kind == "write":
                    self._next_id += 1
                    cur.execute(
                        f"INSERT INTO {TABLE} (id, customer_id, order_date, region, status, amount, memo, created_at) "
                        f"VALUES ({ph}, 1, '2024-01-01', 'EU', 'PAID', 1.00, 'writer', NOW())", (self._next_id,))
                else:
                    k += 1
                    cur.execute(f"SELECT amount FROM {TABLE} WHERE id = {ph}", (1 + (k * 7919) % self.max_id,))
                    cur.fetchall()
                self.latencies.append(time.perf_counter() - t0)
            except Exception:  # noqa: BLE001
                self.errors += 1
            self._halt.wait(self.interval)
        cur.close()
        conn.close()

    def stop(self):
        self._halt.set()
        self.join()
        lat = sorted(self.latencies)
        p = self.kind
        return {
            f"{p}s": len(lat),
            f"{p}_errors": self.errors,
            f"{p}_stall_max_s": round(lat[-1], 3) if lat else None,
            f"{p}s_over_1s": sum(1 for x in lat if x > 1.0),
        }


def measure_alter(engine, cur, max_id, name, sql, undo_sql=None):
    print(f"  {name:24s} ... ", end="", flush=True)
    probers = [Prober(engine, "write", max_id), Prober(engine, "read", max_id)]
    for p in probers:
        p.start()
    time.sleep(1)  # 基準線を数件
    try:
        el = timed(cur, sql)
    finally:
        time.sleep(1)
        stats = {}
        for p in probers:
            stats.update(p.stop())
    print(f"{el:9.2f}s   max stall: write {stats['write_stall_max_s']}s / read {stats['read_stall_max_s']}s")
    if undo_sql:
        q(cur, undo_sql)
    return {"op": name, "seconds": round(el, 3), "sql": sql, **stats}


def cleanup(engine, cur):
    """前の実行が途中で切れた場合に残っているかもしれない痕跡を片付ける。"""
    if engine == "mysql":
        cols = {r[0] for r in q(cur, f"SHOW COLUMNS FROM {TABLE}")}
        if "note_instant" in cols:
            q(cur, f"ALTER TABLE {TABLE} DROP COLUMN note_instant, ALGORITHM=INSTANT")
        if q(cur, f"SHOW INDEX FROM {TABLE} WHERE Key_name = 'idx_scale_customer'"):
            q(cur, f"ALTER TABLE {TABLE} DROP INDEX idx_scale_customer")
    else:
        q(cur, f"ALTER TABLE {TABLE} DROP COLUMN IF EXISTS note_instant")
        q(cur, "DROP INDEX IF EXISTS idx_scale_customer")
        q(cur, "DROP INDEX IF EXISTS idx_scale_customer_blk")
    q(cur, f"DELETE FROM {TABLE} WHERE id >= {WRITER_ID_BASE}")
    q(cur, f"ANALYZE {'TABLE ' if engine == 'mysql' else ''}{TABLE}")


def alter_ops(engine, cur):
    """(名前, 実行する SQL, 戻す SQL) の一覧。"""
    if engine == "mysql":
        return [
            ("add_column_instant",
             f"ALTER TABLE {TABLE} ADD COLUMN note_instant VARCHAR(20) NULL, ALGORITHM=INSTANT",
             f"ALTER TABLE {TABLE} DROP COLUMN note_instant, ALGORITHM=INSTANT"),
            ("add_index_inplace",
             f"ALTER TABLE {TABLE} ADD INDEX idx_scale_customer (customer_id), ALGORITHM=INPLACE, LOCK=NONE",
             f"ALTER TABLE {TABLE} DROP INDEX idx_scale_customer"),
            ("rebuild_inplace", f"ALTER TABLE {TABLE} FORCE, ALGORITHM=INPLACE, LOCK=NONE", None),
            ("rebuild_copy", f"ALTER TABLE {TABLE} FORCE, ALGORITHM=COPY", None),
        ]
    cur_type = q(cur, "SELECT data_type FROM information_schema.columns "
                      f"WHERE table_name = '{TABLE}' AND column_name = 'customer_id'")[0][0]
    new_type = "bigint" if cur_type == "integer" else "integer"
    return [
        ("add_column_instant",
         f"ALTER TABLE {TABLE} ADD COLUMN note_instant VARCHAR(20) NULL",
         f"ALTER TABLE {TABLE} DROP COLUMN note_instant"),
        ("add_index_concurrently",
         f"CREATE INDEX CONCURRENTLY idx_scale_customer ON {TABLE} (customer_id)",
         "DROP INDEX idx_scale_customer"),
        ("add_index_blocking",
         f"CREATE INDEX idx_scale_customer_blk ON {TABLE} (customer_id)",
         "DROP INDEX idx_scale_customer_blk"),
        ("alter_type_rewrite", f"ALTER TABLE {TABLE} ALTER COLUMN customer_id TYPE {new_type}", None),
        ("rebuild_vacuum_full", f"VACUUM FULL {TABLE}", None),
    ]


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", choices=ENGINES, default="mysql")
    ap.add_argument("--include-alter", action="store_true")
    ap.add_argument("--include-backup", action="store_true")
    ap.add_argument("--repeat", type=int, default=3, help="repeats for the fast items (median is reported)")
    ap.add_argument("--out-dir", type=Path, default=RESULTS_DIR)
    args = ap.parse_args()
    engine = args.db

    conn = connect(engine)
    cur = conn.cursor()
    cleanup(engine, cur)

    rows = q(cur, f"SELECT COUNT(*) FROM {TABLE}")[0][0]  # ウォームアップ兼、正確な行数
    max_id = q(cur, f"SELECT MAX(id) FROM {TABLE}")[0][0]
    version = q(cur, "SELECT VERSION()")[0][0]
    if engine == "mysql":
        mem = q(cur, "SELECT @@innodb_buffer_pool_size")[0][0]
        size_sql = ("SELECT data_length + index_length FROM information_schema.TABLES "
                    f"WHERE table_schema = 'scalelab' AND table_name = '{TABLE}'")
    else:
        mem = q(cur, "SELECT setting::bigint * 8192 FROM pg_settings WHERE name = 'shared_buffers'")[0][0]
        size_sql = f"SELECT pg_total_relation_size('{TABLE}')"
    print(f"[{engine}] {TABLE}: {rows:,} rows, {version.split(' on ')[0]}, buffer {int(mem) / 2**30:.1f}GiB")

    results = []
    results.append({"op": "table_size", "gib": round(int(q(cur, size_sql)[0][0]) / 2**30, 2)})
    print(f"  {'table_size':24s} {results[-1]['gib']:9.2f} GiB")

    samples = [timed(cur, f"SELECT * FROM {TABLE} WHERE id = {1 + (k * 7919) % max_id}")
               for k in range(200)]
    results.append({"op": "point_lookup", "seconds": round(statistics.median(samples), 6),
                    "samples": len(samples)})
    print(f"  {'point_lookup':24s} {results[-1]['seconds'] * 1000:9.3f} ms (median of {len(samples)})")

    samples = [timed(cur, f"SELECT COUNT(*) FROM {TABLE}") for _ in range(args.repeat)]
    results.append({"op": "count_star", "seconds": round(statistics.median(samples), 3),
                    "samples_s": [round(s, 3) for s in samples]})
    print(f"  {'count_star':24s} {results[-1]['seconds']:9.2f}s (median of {args.repeat})")

    if args.include_alter:
        for name, sql, undo in alter_ops(engine, cur):
            results.append(measure_alter(engine, cur, max_id, name, sql, undo))
        q(cur, f"DELETE FROM {TABLE} WHERE id >= {WRITER_ID_BASE}")

    if args.include_backup:
        print(f"  {'dump_logical':24s} ... ", end="", flush=True)
        if engine == "mysql":
            dump = (f"docker exec {container(engine)} mysqldump -uroot -proot_password "
                    f"--single-transaction --quick scalelab {TABLE}")
        else:
            dump = f"docker exec {container(engine)} pg_dump -U lab -d scalelab -t {TABLE}"
        t0 = time.perf_counter()
        r = subprocess.run(f"{dump} | wc -c", shell=True, capture_output=True, text=True)
        el = time.perf_counter() - t0
        dump_bytes = int(r.stdout.strip() or 0)
        results.append({"op": "dump_logical", "seconds": round(el, 3),
                        "dump_gib": round(dump_bytes / 2**30, 2)})
        print(f"{el:9.2f}s ({dump_bytes / 2**30:.2f} GiB)")

    cur.close()
    conn.close()

    args.out_dir.mkdir(parents=True, exist_ok=True)
    ts = datetime.now()
    path = args.out_dir / f"scale-{engine}-{rows}-{ts.strftime('%Y%m%d-%H%M%S')}.json"
    path.write_text(json.dumps({
        "timestamp": ts.isoformat(timespec="seconds"),
        "engine": engine,
        "rows": rows,
        "version": version,
        "buffer_bytes": int(mem),
        "host": platform.node(),
        "results": results,
    }, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(f"\nresult written: {path}")


if __name__ == "__main__":
    main()
