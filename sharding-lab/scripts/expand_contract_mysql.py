#!/usr/bin/env python3
"""
Expand/Contract を **実際の MySQL** で 1 サイクル通して検証するハーネス。

tests/python/test_expand_contract.py がモックで検証したロジックを、
本物の MySQL 8.0 の 4 シャード上で実際の DDL/DML によって再検証する:

  第 1 段 EXPAND     : ALTER TABLE ADD COLUMN（シャードごと、時間を実測）
  第 2 段 DUAL_WRITE : 実際の INSERT による二重書き込み + **本物の SQL エラー** を防御的に飲み込むか
  第 3 段 BACKFILL   : WHERE amount_cents IS NULL のバッチ UPDATE（冪等性・最新値の保存を実証）
  第 4 段 READ_NEW   : 整合の全件検証 → 読み取りの切り替え → **ロールバック後に旧カラムが最新か**
  第 5 段 CONTRACT   : legacy 参照のゲート → ALTER TABLE DROP COLUMN

使い方: python3 scripts/expand_contract_mysql.py [--mysql-args "-uroot"]
前提  : shard0..shard3 の DB に orders テーブルがあること（無ければ案内する）
"""
import argparse
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from expand_contract.backfill import backfill_shard, parity_check  # noqa: E402
from expand_contract.dualwrite import (DualWriter, LegacyReadTracker,  # noqa: E402
                                       read_value)
from expand_contract.state import (BACKFILLED, CONTRACTED, DUAL_WRITE,  # noqa: E402
                                   EXPANDED, READ_NEW, ExpandContract, GateError)

SHARDS = ["shard0", "shard1", "shard2", "shard3"]
MYSQL_ARGS = ["-uroot"]


def sql(shard, query, capture=True):
    """mysql CLI で実行する。返り値: (経過秒, stdout の行リスト)。エラーは例外。"""
    t0 = time.time()
    r = subprocess.run(["mysql", *MYSQL_ARGS, "-N", "-e", query, shard],
                       capture_output=True, text=True)
    el = time.time() - t0
    if r.returncode != 0:
        raise RuntimeError(r.stderr.strip())
    return el, [l.split("\t") for l in r.stdout.strip().splitlines() if l]


def to_cents(amount):
    from decimal import Decimal
    return int(Decimal(str(amount)) * 100)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--mysql-args", default="-uroot")
    args = ap.parse_args()
    global MYSQL_ARGS
    MYSQL_ARGS = args.mysql_args.split()

    # 前提の確認 + 前回の実行の残りの掃除
    for s in SHARDS:
        try:
            sql(s, "SELECT count(*) FROM orders")
        except RuntimeError as e:
            sys.exit(f"no {s}.orders: {e}\nprepare the shard databases and the orders table first.")
        try:
            sql(s, "ALTER TABLE orders DROP COLUMN amount_cents")
        except RuntimeError:
            pass  # 無ければ正常
        sql(s, "DELETE FROM orders WHERE id >= 999000")  # 前回の実行のテスト行を掃除

    ec = ExpandContract(name="amount_cents", old_col="amount",
                        new_col="amount_cents", shards=SHARDS)
    print("═" * 62)
    print("  Expand/Contract - verified against a real MySQL 8.0")
    print("═" * 62)

    # -- 第 1 段: EXPAND ------------------------------------------
    ec.advance()
    assert ec.state == EXPANDED
    print("\n[step 1 EXPAND] ALTER TABLE ADD COLUMN (measured per shard)")
    for s in SHARDS:
        el, _ = sql(s, "ALTER TABLE orders ADD COLUMN amount_cents BIGINT NULL")
        ec.mark_ddl(EXPANDED, s)
        print(f"  {s}: {el*1000:.0f}ms")
    # 既存の読み取りに影響が無いことの確認
    _, rows = sql("shard0", "SELECT count(*) FROM orders WHERE amount IS NOT NULL")
    print(f"  reading the existing column still works: {rows[0][0]} rows")

    # -- ゲートの実証: 一部のシャードにしか DDL が当たっていなければ前進を拒む --
    # （すでに全部に当てたので、新しいインスタンスで未適用の状況を再現する）
    ec_partial = ExpandContract(name="x", old_col="a", new_col="b", shards=SHARDS)
    ec_partial.state = EXPANDED
    ec_partial.mark_ddl(EXPANDED, "shard0")
    try:
        ec_partial.advance()
        print("  [FAIL] the DDL is only partial, yet the advance was allowed!")
    except GateError:
        print("  gate confirmed: with a partial DDL, advancing to DUAL_WRITE is refused OK")

    ec.advance()
    assert ec.state == DUAL_WRITE

    # -- 第 2 段: DUAL_WRITE - 本物の SQL エラーを防げるか --
    print("\n[step 2 DUAL_WRITE] real INSERT dual-write")
    dw = DualWriter()
    new_id = 999001

    def w_old():
        sql("shard0", f"INSERT INTO orders (id, customer_id, order_date, region, amount, status) "
                      f"VALUES ({new_id}, 42, '2026-08-04', 'JP', 123.45, 'PAID')")

    def w_new():
        sql("shard0", f"UPDATE orders SET amount_cents = 12345 WHERE id = {new_id}")

    dw.write(ec.state, w_old, w_new)
    _, rows = sql("shard0", f"SELECT amount, amount_cents FROM orders WHERE id = {new_id}")
    print(f"  dual-write works: amount={rows[0][0]}, amount_cents={rows[0][1]} OK")

    # ★ 本物の MySQL エラー（存在しないカラム）を防御的に飲み込むか
    new_id2 = 999002
    def w_old2():
        sql("shard0", f"INSERT INTO orders (id, customer_id, order_date, region, amount, status) "
                      f"VALUES ({new_id2}, 43, '2026-08-04', 'JP', 55.00, 'PAID')")
    def w_new_broken():
        sql("shard0", f"UPDATE orders SET no_such_column = 1 WHERE id = {new_id2}")  # 本当にエラーになる

    dw.write(ec.state, w_old2, w_new_broken)   # 例外が伝播すればここで落ちる
    _, rows = sql("shard0", f"SELECT amount FROM orders WHERE id = {new_id2}")
    assert rows[0][0] == "55.00"
    print(f"  ★ a real SQL error (Unknown column) was contained - the main INSERT still committed "
          f"(defensive_failures={dw.metrics.defensive_failures}) ✓")

    # -- 第 3 段: BACKFILL - 実際のバッチ UPDATE --
    print("\n[step 3 BACKFILL] WHERE amount_cents IS NULL, in batches (batch=2000)")
    total = 0
    t0 = time.time()
    for s in SHARDS:
        def fetch(after_id, limit, _s=s):
            _, rows = sql(_s, f"SELECT id, amount FROM orders "
                              f"WHERE amount_cents IS NULL AND id > {after_id} "
                              f"ORDER BY id LIMIT {limit}")
            return [(int(r[0]), r[1]) for r in rows]

        def apply(pairs, _s=s):
            # バッチ UPDATE（CASE 方式）— INSERT..ON DUPLICATE は NOT NULL カラムの
            # 既定値の問題で向かない。実務でもバックフィルは UPDATE が定石だ。
            cases = " ".join(f"WHEN {rid} THEN {val}" for rid, val in pairs)
            ids = ",".join(str(rid) for rid, _ in pairs)
            sql(_s, f"UPDATE orders SET amount_cents = CASE id {cases} END "
                    f"WHERE id IN ({ids})")

        rep = backfill_shard(s, fetch, apply, to_cents, batch_size=2000)
        total += rep.processed
        print(f"  {s}: {rep.processed:,} rows / {rep.batches} batches")
    el = time.time() - t0
    print(f"  total {total:,} rows, {el:.1f}s ({total/el:,.0f} rows/s)")

    # 冪等性の実証: 再実行すれば 0 件
    def fetch0(after_id, limit):
        _, rows = sql("shard0", f"SELECT id, amount FROM orders "
                                f"WHERE amount_cents IS NULL AND id > {after_id} LIMIT {limit}")
        return [(int(r[0]), r[1]) for r in rows]
    rep2 = backfill_shard("shard0", fetch0, lambda p: None, to_cents)
    print(f"  idempotent: the rerun processed {rep2.processed} rows OK")

    # 最新値の保存の実証: 二重書き込みが書いた 999001(12345) がバックフィルに上書きされていないか
    _, rows = sql("shard0", "SELECT amount_cents FROM orders WHERE id = 999001")
    assert rows[0][0] == "12345", f"it was overwritten! {rows[0][0]}"
    print(f"  ★ the value the dual-write got there first (12345) survived - that is what the NULL filter buys OK")

    ec.advance(backfill_complete=True)
    assert ec.state == BACKFILLED

    # -- 第 4 段: 整合の全件検証 → READ_NEW → ロールバックの実証 --
    print("\n[step 4 READ_NEW] full parity check")
    mismatch_total = 0
    for s in SHARDS:
        _, rows = sql(s, "SELECT count(*) FROM orders "
                         "WHERE amount_cents IS NULL OR amount_cents <> CAST(amount*100 AS SIGNED)")
        mismatch_total += int(rows[0][0])
    print(f"  new/old mismatches: {mismatch_total} (must be 0 before switching)")
    ec.advance(parity_ok=(mismatch_total == 0))
    assert ec.state == READ_NEW
    print("  reads switched over (a configuration change)")

    # READ_NEW 中の書き込み → ロールバック → 旧カラムが最新かどうか（実 DB で実証）
    # 注意: INSERT は順序に依存する（行が無ければ UPDATE できない）ので二重書き込みの
    # デモには向かない。既存行の値の変更（両方 UPDATE）で検証する — 実務でも
    # 新規 INSERT は 1 文で両カラムを埋め、DualWriter は更新の経路に使う。
    demo_id = 5
    dw.write(ec.state,
             lambda: sql("shard0", f"UPDATE orders SET amount = 77.70 WHERE id = {demo_id}"),
             lambda: sql("shard0", f"UPDATE orders SET amount_cents = 7770 WHERE id = {demo_id}"))
    _, rows = sql("shard0", f"SELECT amount, amount_cents FROM orders WHERE id = {demo_id}")
    row = {"amount": rows[0][0], "amount_cents": int(rows[0][1])}
    assert read_value(row, ec.state, "amount", "amount_cents") == 7770
    ec.rollback()
    assert ec.state == BACKFILLED
    assert read_value(row, ec.state, "amount", "amount_cents") == "77.70"
    print(f"  ★ rollback demonstrated: after reverting the setting, the old column reads 77.70 (current, thanks to the dual-write continuing) OK")
    ec.advance(parity_ok=True)  # back to READ_NEW

    # -- 第 5 段: CONTRACT - ゲート → 実際の DROP --
    print("\n[step 5 CONTRACT] gate -> DROP COLUMN")
    tracker = LegacyReadTracker()
    tracker.record(source="an_imaginary_unmigrated_batch_job")
    try:
        ec.advance(legacy_reads_in_window=tracker.count_and_reset(),
                   observed_seconds=999, min_observe_seconds=0,
                   confirm="CONTRACT amount_cents")
        print("  [FAIL] there is still a legacy reference, yet the gate passed!")
    except GateError as e:
        print(f"  gate confirmed: a reference to the old column was detected -> the drop is refused OK")

    ec.advance(legacy_reads_in_window=tracker.count_and_reset(),
               observed_seconds=999, min_observe_seconds=0,
               confirm="CONTRACT amount_cents")
    assert ec.state == CONTRACTED
    for s in SHARDS:
        el, _ = sql(s, "ALTER TABLE orders DROP COLUMN amount")
        ec.mark_ddl(CONTRACTED, s)
        print(f"  {s}: DROP COLUMN amount {el*1000:.0f}ms")

    # 最終確認: 新しいカラムだけが残り、データは正常
    _, rows = sql("shard0", "SELECT count(*), SUM(amount_cents IS NULL) FROM orders")
    print(f"\nfinal: shard0 {rows[0][0]} rows, amount_cents NULL in {rows[0][1]}")
    _, cols = sql("shard0", "SHOW COLUMNS FROM orders LIKE 'amount%'")
    print(f"remaining columns: {[c[0] for c in cols]}")
    print("\nthe whole cycle finished - every step was verified against a real MySQL")


if __name__ == "__main__":
    main()
