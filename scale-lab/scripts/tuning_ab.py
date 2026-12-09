#!/usr/bin/env python3
"""
サーバパラメータの A/B ハーネス。MySQL / PostgreSQL 共用。

正しさのテスト（run_tests.sh）とは **種類が違う** — これは計測である。
合否がなく、ハードウェアに依存するので、数値は「この機械での相対比較」としてしか使わない。
だから CI には入れず、scale-lab（計測の系統）に置いてある。

計測衛生:
  ① 一度に一つの変数だけを変える — 変数ごとに別の実行にする
  ② 1 回の測定を指標にしない — ウォームアップ 1 回を捨て、R 回繰り返して中央値を報告する
  ③ 変動係数（CV）が 20% を超えたら、その結果は捨てる
  ④ 終わったら元の値に戻す

既定のシナリオ: コミット経路（autocommit の INSERT N 件）— 耐久性 ↔ スループットのトレードオフ。
  MySQL  innodb_flush_log_at_trx_commit 1（コミットごとに fsync）/ 2（1 秒ごと）/ 0（緩い）
  PG     synchronous_commit on（コミットごとに WAL の fsync）/ off（最大 wal_writer_delay×3 ぶん欠落しうる）
対象は計測用のコンテナ（scalelab-mysql / scalelab-pg）である。

変数の当て方
  MySQL  SET GLOBAL
  PG     セッションで変えられる変数（context が user / superuser）は負荷スクリプトの先頭の SET で、
         リロード変数（sighup）は ALTER SYSTEM + pg_reload_conf() で。サーバの起動引数（-c）で固定された
         sighup 変数には ALTER SYSTEM が効かないので、その場合は断る。

使い方:
  python3 tuning_ab.py --var innodb_flush_log_at_trx_commit --values 1,2,0
  python3 tuning_ab.py --var sync_binlog --values 1,0 --rows 1000
  python3 tuning_ab.py --db pg --var synchronous_commit --values on,off
  python3 tuning_ab.py --db pg --var commit_delay --values 0,1000
"""
import argparse
import statistics
import time

from scalelab_db import ENGINES, cli

TABLE = "tuning_ab_t"


def run_insert_workload(engine, rows, run_id, prefix):
    """autocommit の INSERT を一つのセッションで N 件 — コミットと fsync の経路を測る。"""
    rep = "REPEAT('x', 64)" if engine == "mysql" else "repeat('x', 64)"
    stmts = list(prefix)
    stmts += [f"INSERT INTO {TABLE} VALUES ({run_id * 1000000 + i}, {rep});" for i in range(rows)]
    t0 = time.time()
    cli(engine, None, stdin="\n".join(stmts) + "\n")
    return rows / (time.time() - t0)  # rows/s


def pg_setting(name):
    row = cli("pg", f"SELECT setting, context, source FROM pg_settings WHERE name = '{name}'")
    if not row:
        raise SystemExit(f"no such PG variable: {name}")
    return row.split("\t")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", choices=ENGINES, default="mysql")
    ap.add_argument("--var", required=True, help="variable name (one at a time)")
    ap.add_argument("--values", required=True, help="comma-separated values")
    ap.add_argument("--rows", type=int, default=1000, help="INSERTs per run")
    ap.add_argument("--repeats", type=int, default=3)
    args = ap.parse_args()
    engine, var = args.db, args.var

    values = args.values.split(",")
    session_var = False
    if engine == "mysql":
        original = cli(engine, f"SELECT @@global.{var}")
        cli(engine, f"CREATE TABLE IF NOT EXISTS {TABLE} (id BIGINT PRIMARY KEY, v VARCHAR(80)) ENGINE=InnoDB")
    else:
        original, context, source = pg_setting(var)
        if context in ("user", "superuser"):
            session_var = True
        elif context == "sighup":
            if source == "command line":
                raise SystemExit(f"{var} is fixed by a server start argument (-c), so ALTER SYSTEM has no effect - "
                                 "remove it from docker-compose.yml and bring the container up again")
        else:
            raise SystemExit(f"{var} has context={context} - it needs a restart, so this harness does not handle it")
        cli(engine, f"CREATE TABLE IF NOT EXISTS {TABLE} (id BIGINT PRIMARY KEY, v VARCHAR(80))")

    how = "session SET" if session_var else ("SET GLOBAL" if engine == "mysql" else "ALTER SYSTEM + reload")
    print(f"[{engine}] variable: {var} (was {original}, applied with: {how}) / workload: autocommit INSERT "
          f"{args.rows} rows x 1 warm-up + {args.repeats} repeats")
    print(f"{'value':>6} {'median rows/s':>14} {'CV':>7}  verdict")
    print("-" * 46)

    results = {}
    run_id = int(time.time()) % 100000
    try:
        for v in values:
            prefix = []
            if engine == "mysql":
                cli(engine, f"SET GLOBAL {var} = {v}")
            elif session_var:
                prefix = [f"SET {var} = '{v}';"]
            else:
                cli(engine, f"ALTER SYSTEM SET {var} = '{v}'")
                cli(engine, "SELECT pg_reload_conf()")
                time.sleep(0.5)
            cli(engine, f"TRUNCATE {TABLE}")
            run_insert_workload(engine, args.rows, run_id, prefix)  # ウォームアップ — 捨てる（衛生 ②）
            run_id += 1
            samples = []
            for _ in range(args.repeats):
                samples.append(run_insert_workload(engine, args.rows, run_id, prefix))
                run_id += 1
            med = statistics.median(samples)
            cv = statistics.pstdev(samples) / statistics.mean(samples) * 100
            verdict = "OK" if cv <= 20 else "discard (too much variance - measure again)"  # 衛生 ③
            results[v] = med
            print(f"{v:>6} {med:>14,.0f} {cv:>6.1f}%  {verdict}")
    finally:
        # 衛生 ④ 元に戻す
        if engine == "mysql":
            cli(engine, f"SET GLOBAL {var} = {original}")
        elif not session_var:
            cli(engine, f"ALTER SYSTEM RESET {var}")
            cli(engine, "SELECT pg_reload_conf()")
        cli(engine, f"DROP TABLE IF EXISTS {TABLE}")
        print(f"\nrestored: {var} = {original}" + (" (a session variable, so the server setting was never changed)" if session_var else ""))

    if len(results) > 1:
        base = results[values[0]]
        print("\nrelative to the first value:")
        for v, m in results.items():
            print(f"  {var}={v}: {m/base:.2f}x")
        print("\nnote: these numbers are a relative comparison on this machine. Do not carry the absolute values into production.")
        if engine == "mysql":
            print("      durability - 1: fsync per commit (nothing lost) / 2: once a second (about a second lost on an OS crash)")
            print("      / 0: the loosest. Use 1 for anything payment-like; consider 2 or below only for data you can regenerate.")
        else:
            print("      durability - synchronous_commit=on: WAL fsync before the commit returns (nothing lost)")
            print("      / off: returns first, the WAL writer fsyncs later (recent commits can be lost on a crash,")
            print("      but nothing is corrupted). Being able to choose this per table or transaction is what differs from MySQL.")


if __name__ == "__main__":
    main()
