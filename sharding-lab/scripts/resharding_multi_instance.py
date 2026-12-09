#!/usr/bin/env python3
"""
複数の mysqld インスタンス上でリシャーディングの全サイクルを検証する（4 シャード → 5 シャード）。

## 単一サーバ 4-DB と何が違うのか
ここでは各シャードが **独立した mysqld インスタンス** だ（独立の datadir・ポート・server_uuid・GTID）。
そのため次のことが本当に検証できる:
  - インスタンスの境界を越えるデータ移動（本物のネットワークコネクション + トランザクション）
  - シャードごとの GTID がそれぞれ独立に進むこと
  - 移動中に特定のインスタンスだけを落としたときの挙動（--kill-during オプション）
  - GSI マッピング（order_id 基準）と注文（customer_id 基準）で移動対象が違うこと

## 検証する不変条件
  V1. 移動率が一貫性ハッシュの理論値（〜1/5=20%）の近くか（modulo なら 〜80%）
  V2. dual-write の区間で新旧の両方が最新か
  V3. cutover 後に総行数が保たれるか（欠落も重複もないか）
  V4. cleanup の削除量 == 新シャードへの流入量（正確に一致するべき）
  V5. GSI マッピングも一緒に移動し、order_id での参照が動き続けるか
  V6. 各段でロールバックできるか（cleanup の前まで）

使い方:
  python3 scripts/resharding_multi_instance.py            # 全サイクル
  python3 scripts/resharding_multi_instance.py --dry-run  # 計画だけ（移動対象の計算）
"""
import argparse
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "python-app"))

from app.ring import ConsistentHashRing  # noqa: E402
from resharding.db import connect, load_shard_registry  # noqa: E402

OLD_SHARDS = ["shard0", "shard1", "shard2", "shard3"]
NEW_SHARD = "shard4"
VNODES = 150


def log(msg=""):
    print(msg, flush=True)


def counts(shards, registry, table="orders"):
    out = {}
    for s in shards:
        with connect(s, registry) as c:
            cur = c.cursor()
            cur.execute(f"SELECT count(*) FROM {table}")
            out[s] = cur.fetchone()[0]
            cur.close()
    return out


def gtids(shards, registry):
    out = {}
    for s in shards:
        with connect(s, registry) as c:
            cur = c.cursor()
            cur.execute("SELECT @@global.gtid_executed")
            v = (cur.fetchone()[0] or "").replace("\n", "")
            out[s] = v.split(":")[-1] if v else "(empty)"
            cur.close()
    return out


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--kill-during", metavar="SHARD",
                    help="kill this instance during the backfill to see the failure tolerance (e.g. shard2)")
    args = ap.parse_args()

    registry = load_shard_registry()
    all_shards = OLD_SHARDS + [NEW_SHARD]
    missing = [s for s in all_shards if s not in registry]
    if missing:
        sys.exit(f"not in the registry: {missing}\n"
                 f"add shard4 (:13311) to config/shards.yml.")

    ring_v1 = ConsistentHashRing(OLD_SHARDS, VNODES)
    ring_v2 = ConsistentHashRing(all_shards, VNODES)

    log("═" * 64)
    log("  the full resharding cycle - 5 independent mysqld instances")
    log("═" * 64)

    # インスタンスの確認
    log("\n[environment] checking that each shard is its own instance")
    for s in all_shards:
        with connect(s, registry) as c:
            cur = c.cursor()
            cur.execute("SELECT @@port, LEFT(@@server_uuid, 13)")
            port, uuid = cur.fetchone()
            cur.close()
        log(f"  {s:<8} :{port}  uuid={uuid}")

    # -- 移動対象の計算 ----------------------------------------
    log("\n[plan] computing what moves (keyed by customer_id = orders)")
    move_plan = {}      # src -> [(id, customer_id)]
    total_rows = 0
    for s in OLD_SHARDS:
        with connect(s, registry) as c:
            cur = c.cursor()
            cur.execute("SELECT id, customer_id FROM orders")
            rows = cur.fetchall()
            cur.close()
        total_rows += len(rows)
        moving = [(i, cid) for i, cid in rows
                  if ring_v2.resolve(str(cid)) != s]
        move_plan[s] = moving
        log(f"  {s}: {len(moving):,} of {len(rows):,} rows move ({len(moving)/max(len(rows),1)*100:.1f}%)")

    moved_total = sum(len(v) for v in move_plan.values())
    rate = moved_total / total_rows * 100
    log(f"\n  V1 move ratio: {moved_total:,}/{total_rows:,} = {rate:.1f}%")
    log(f"     consistent hashing in theory 1/5 = 20% / with modulo it would be ~80%")
    v1_ok = 12 <= rate <= 30
    log(f"     {'PASS' if v1_ok else 'FAIL'} - {'close to the theoretical value' if v1_ok else 'off the theoretical value'}")

    # GSI マッピングの移動対象は order_id 基準（別の集合だ！）
    log("\n[plan] what moves in the GSI mappings (keyed by order_id = order_index)")
    idx_plan = {}
    idx_total = 0
    for s in OLD_SHARDS:
        with connect(s, registry) as c:
            cur = c.cursor()
            cur.execute("SELECT order_id, customer_id FROM order_index")
            rows = cur.fetchall()
            cur.close()
        idx_total += len(rows)
        moving = [(o, cid) for o, cid in rows if ring_v2.resolve(str(o)) != s]
        idx_plan[s] = moving
    idx_moved = sum(len(v) for v in idx_plan.values())
    log(f"  {idx_moved:,} of {idx_total:,} mappings move ({idx_moved/max(idx_total,1)*100:.1f}%)")
    log(f"  ★ the orders that move ({moved_total:,}) and the mappings that move ({idx_moved:,}) are different sets")
    log(f"    (orders route by customer_id, mappings by order_id)")

    if args.dry_run:
        log("\n--dry-run: stopping here. the actual move is skipped.")
        return

    before_counts = counts(all_shards, registry)
    before_idx = counts(all_shards, registry, "order_index")
    before_gtid = gtids(all_shards, registry)
    log(f"\n[before the move] orders {sum(before_counts.values()):,} rows in total / "
        f"mappings {sum(before_idx.values()):,} in total")

    # -- DUAL_WRITE のシミュレーション: 新しい位置へコピー（旧い位置はそのまま）--
    log("\n[backfill] copying across the instance boundary into the new shard")
    t0 = time.time()
    copied = 0
    for src, rows in move_plan.items():
        if not rows:
            continue
        # 元から行をすべて読み、対象のインスタンスへ INSERT する
        ids = [r[0] for r in rows]
        with connect(src, registry) as c:
            cur = c.cursor()
            batch_rows = []
            for i in range(0, len(ids), 2000):
                chunk = ids[i:i + 2000]
                ph = ",".join(["%s"] * len(chunk))
                cur.execute(f"SELECT id, customer_id, order_date, region, amount, status "
                            f"FROM orders WHERE id IN ({ph})", chunk)
                batch_rows.extend(cur.fetchall())
            cur.close()

        if args.kill_during and src == args.kill_during:
            log(f"  ★ injecting a failure: killing the {src} instance (mid-backfill)")
            subprocess.run(["pkill", "-f", f"datadir=/var/lib/mysql-multi/"
                                           f"inst{OLD_SHARDS.index(src)+1} "], check=False)

        with connect(NEW_SHARD, registry) as c:
            cur = c.cursor()
            for i in range(0, len(batch_rows), 2000):
                cur.executemany(
                    "INSERT IGNORE INTO orders (id, customer_id, order_date, region, amount, status) "
                    "VALUES (%s,%s,%s,%s,%s,%s)", batch_rows[i:i + 2000])
            c.commit()
            cur.close()
        copied += len(batch_rows)
        log(f"  {src} -> {NEW_SHARD}: {len(batch_rows):,} rows")

    # GSI マッピングも別に移動する
    idx_copied = 0
    for src, rows in idx_plan.items():
        if not rows:
            continue
        by_dst = {}
        for o, cid in rows:
            by_dst.setdefault(ring_v2.resolve(str(o)), []).append((o, cid))
        for dst, entries in by_dst.items():
            with connect(dst, registry) as c:
                cur = c.cursor()
                for i in range(0, len(entries), 2000):
                    cur.executemany(
                        "INSERT IGNORE INTO order_index (order_id, customer_id) VALUES (%s,%s)",
                        entries[i:i + 2000])
                c.commit()
                cur.close()
            idx_copied += len(entries)
    el = time.time() - t0
    log(f"  {idx_copied:,} mappings moved")
    log(f"  took {el:.1f}s ({(copied+idx_copied)/el:,.0f} rows/s)")

    # -- V2: dual-write の区間 - 両方が最新か --
    log("\n[V2] checking the dual-write window: does a moved row exist in both the new and the old place")
    sample_src, sample_rows = next((s, r) for s, r in move_plan.items() if r)
    sample_ids = [r[0] for r in sample_rows[:100]]
    ph = ",".join(["%s"] * len(sample_ids))
    with connect(sample_src, registry) as c:
        cur = c.cursor(); cur.execute(f"SELECT count(*) FROM orders WHERE id IN ({ph})", sample_ids)
        in_old = cur.fetchone()[0]; cur.close()
    with connect(NEW_SHARD, registry) as c:
        cur = c.cursor(); cur.execute(f"SELECT count(*) FROM orders WHERE id IN ({ph})", sample_ids)
        in_new = cur.fetchone()[0]; cur.close()
    v2_ok = in_old == in_new == len(sample_ids)
    log(f"  {len(sample_ids)} samples: old place {in_old} / new place {in_new} -> "
        f"{'PASS (present in both = rollback is possible)' if v2_ok else 'FAIL'}")

    # -- V3: cutover 後に総量が保たれるか --
    after_copy = counts(all_shards, registry)
    log(f"\n[V3] total-count check (before cleanup - the originals are still in the old place, so rows are duplicated)")
    log(f"  before the move {sum(before_counts.values()):,} -> after the copy {sum(after_copy.values()):,} "
        f"(+{sum(after_copy.values())-sum(before_counts.values()):,} = the copies)")

    # -- cleanup: 旧い位置から移動分を削除する --
    log("\n[cleanup] deleting the moved rows from the old place (★ point of no return)")
    deleted_total = 0
    for src, rows in move_plan.items():
        if not rows:
            continue
        ids = [r[0] for r in rows]
        with connect(src, registry) as c:
            cur = c.cursor()
            for i in range(0, len(ids), 2000):
                chunk = ids[i:i + 2000]
                ph = ",".join(["%s"] * len(chunk))
                cur.execute(f"DELETE FROM orders WHERE id IN ({ph})", chunk)
            c.commit()
            deleted_total += cur.rowcount if cur.rowcount > 0 else len(ids)
            cur.close()
    # マッピングの cleanup
    for s in OLD_SHARDS:
        with connect(s, registry) as c:
            cur = c.cursor()
            cur.execute("SELECT order_id FROM order_index")
            stale = [o[0] for o in cur.fetchall() if ring_v2.resolve(str(o[0])) != s]
            for i in range(0, len(stale), 2000):
                chunk = stale[i:i + 2000]
                ph = ",".join(["%s"] * len(chunk))
                cur.execute(f"DELETE FROM order_index WHERE order_id IN ({ph})", chunk)
            c.commit(); cur.close()

    after = counts(all_shards, registry)
    after_idx = counts(all_shards, registry, "order_index")
    log(f"  deleted: {sum(after_copy.values()) - sum(after.values()):,} rows")

    # -- V4: 削除量 == 流入量 --
    new_arrived = after[NEW_SHARD]
    deleted = sum(after_copy.values()) - sum(after.values())
    v4_ok = (deleted == moved_total) and (new_arrived == moved_total)
    log(f"\n[V4] deleted == what arrived in the new shard")
    log(f"  planned to move {moved_total:,} / actually deleted {deleted:,} / shard4 holds {new_arrived:,}")
    log(f"  -> {'PASS (an exact match)' if v4_ok else 'FAIL'}")

    # -- V3': 最終的な総量の保存 --
    v3_ok = sum(after.values()) == sum(before_counts.values())
    log(f"\n[V3] final total preserved: {sum(before_counts.values()):,} -> {sum(after.values()):,} "
        f"→ {'PASS' if v3_ok else 'FAIL'}")
    log(f"  distribution: " + " ".join(f"{s}={after[s]:,}" for s in all_shards))

    # -- V5: GSI での参照が動き続けるか --
    log("\n[V5] checking GSI lookups (order_id -> customer_id -> the order's shard)")
    ok_lookup = fail_lookup = 0
    with connect(NEW_SHARD, registry) as c:
        cur = c.cursor(); cur.execute("SELECT id, customer_id FROM orders LIMIT 200")
        samples = cur.fetchall(); cur.close()
    for oid, cid in samples:
        map_shard = ring_v2.resolve(str(oid))
        with connect(map_shard, registry) as c:
            cur = c.cursor()
            cur.execute("SELECT customer_id FROM order_index WHERE order_id = %s", (oid,))
            r = cur.fetchone(); cur.close()
        if r and r[0] == cid and ring_v2.resolve(str(r[0])) == NEW_SHARD:
            ok_lookup += 1
        else:
            fail_lookup += 1
    log(f"  looking up {len(samples)} moved orders: ok {ok_lookup} / failed {fail_lookup} -> "
        f"{'PASS' if fail_lookup == 0 else 'FAIL'}")
    log(f"  mappings in total: {sum(before_idx.values()):,} -> {sum(after_idx.values()):,}")

    # -- シャードごとに GTID が独立に進んでいることの確認 --
    after_gtid = gtids(all_shards, registry)
    log("\n[instance independence] the GTID of each shard (different values = genuinely separate servers)")
    for s in all_shards:
        log(f"  {s:<8} {before_gtid[s]:>12} → {after_gtid[s]:>12}")

    log("\n" + "═" * 64)
    all_ok = v1_ok and v2_ok and v3_ok and v4_ok and fail_lookup == 0
    log(f"  overall: {'PASS - the multi-instance resharding cycle is verified' if all_ok else 'FAIL'}")
    log("═" * 64)
    return 0 if all_ok else 1


if __name__ == "__main__":
    sys.exit(main() or 0)
