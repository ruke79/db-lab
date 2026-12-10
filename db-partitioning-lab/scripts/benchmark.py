#!/usr/bin/env python3
"""
baseline / range / hash / list の 4 つのテーブルに同じクエリの組を流して、
実行時間を比べる。PostgreSQL と MySQL をそれぞれ実行する。

使い方:
  python3 benchmark.py            # postgres と mysql の両方
  python3 benchmark.py --db pg    # postgres だけ
  python3 benchmark.py --db mysql # mysql だけ
  python3 benchmark.py --repeat 5 # クエリごとの繰り返し回数（既定 5、中央値を使う）
"""
import argparse
import os
import statistics
import time

TABLES = ["orders_baseline", "orders_range", "orders_hash", "orders_list"]

# {クエリの名前: (SQL のひな形, どのパーティショニングに有利かの説明)}
QUERIES = {
    "date_range_scan (1 か月分の照会 -> range に有利)": (
        "SELECT count(*), avg(amount) FROM {table} "
        "WHERE order_date BETWEEN '2024-06-01' AND '2024-06-30'"
    ),
    "point_lookup_by_customer (-> hash に有利)": (
        "SELECT * FROM {table} WHERE customer_id = 12345"
    ),
    "region_filter (-> list に有利)": (
        "SELECT count(*), avg(amount) FROM {table} WHERE region = 'APAC'"
    ),
    "full_group_by (パーティショニングと無関係・全件走査の比較用)": (
        "SELECT region, status, count(*), avg(amount) FROM {table} GROUP BY region, status"
    ),
}


def timed_query(execute_fn, sql, repeat):
    samples = []
    for _ in range(repeat):
        t0 = time.perf_counter()
        execute_fn(sql)
        samples.append(time.perf_counter() - t0)
    return statistics.median(samples)


def run_postgres(repeat):
    import psycopg2

    conn = psycopg2.connect(
        host=os.environ.get("PARTLAB_PG_HOST", "localhost"),
        port=int(os.environ.get("PARTLAB_PG_PORT", 15432)),
        dbname="partlab", user="lab", password="lab_password",
    )
    conn.autocommit = True
    cur = conn.cursor()

    def execute(sql):
        cur.execute(sql)
        cur.fetchall()

    print("\n=== PostgreSQL のベンチマーク ===")
    print_results(execute, repeat)
    cur.close()
    conn.close()


def run_mysql(repeat):
    import mysql.connector

    conn = mysql.connector.connect(
        host=os.environ.get("PARTLAB_MYSQL_HOST", "127.0.0.1"),
        port=int(os.environ.get("PARTLAB_MYSQL_PORT", 13306)),
        database="partlab", user="lab", password="lab_password",
    )
    cur = conn.cursor()

    def execute(sql):
        cur.execute(sql)
        cur.fetchall()

    print("\n=== MySQL のベンチマーク ===")
    print_results(execute, repeat)
    cur.close()
    conn.close()


def print_results(execute_fn, repeat):
    header = f"{'query':45s} | " + " | ".join(f"{t:16s}" for t in TABLES)
    print(header)
    print("-" * len(header))
    for qname, sql_template in QUERIES.items():
        row = [f"{qname:45s}"]
        for table in TABLES:
            sql = sql_template.format(table=table)
            try:
                med = timed_query(execute_fn, sql, repeat)
                row.append(f"{med*1000:14.1f} ms")
            except Exception:  # noqa: BLE001
                row.append(f"{'ERROR':16s}")
        print(" | ".join(row))


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--db", choices=["pg", "mysql", "both"], default="both")
    parser.add_argument("--repeat", type=int, default=5)
    args = parser.parse_args()

    if args.db in ("pg", "both"):
        run_postgres(args.repeat)
    if args.db in ("mysql", "both"):
        run_mysql(args.repeat)


if __name__ == "__main__":
    main()
