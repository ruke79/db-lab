#!/usr/bin/env python3
"""
シャードをまたぐ一貫性の検証。

バックアップが「グローバルに一貫」しているかを判定する基準を、コードとして固定する。

検査する不変条件（orders ↔ order_index）:
  I1. すべての注文に対応する GSI のマッピングが存在する  （参照できない注文が無い）
  I2. すべてのマッピングが指す注文が実際に存在する      （孤児マッピング = dangling pointer が無い）
  I3. マッピングの customer_id が注文の customer_id と同じ（誤った方向を指していない）

従来の逐次バックアップ（backup_shards.sh）はシャードごとのダンプ時点が違うため、この検査に
失敗しうる。新しいバックアップ（backup_consistent.py）は通らなければならない。
それが設計変更の検証基準だ。

使い方:
  python3 scripts/verify_consistency.py                      # ライブクラスタを検査する
  python3 scripts/verify_consistency.py --backup backups/... # バックアップファイルを検査する
"""
import argparse
import gzip
import json
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "python-app"))

INSERT_RE = re.compile(r"INSERT INTO `(\w+)` \(([^)]+)\) VALUES", re.I)


def parse_dump(path):
    """バックアップのダンプから orders / order_index の行を取り出す。"""
    orders = {}       # order_id -> customer_id
    mappings = {}     # order_id -> customer_id
    current = None
    cols = []
    with gzip.open(path, "rt", encoding="utf-8", errors="replace") as f:
        buf = ""
        for line in f:
            m = INSERT_RE.search(line)
            if m:
                current = m.group(1)
                cols = [c.strip().strip("`") for c in m.group(2).split(",")]
                buf = ""
                continue
            if current in ("orders", "order_index"):
                buf += line
                if line.rstrip().endswith(";"):
                    for tup in re.findall(r"\(([^()]*)\)", buf):
                        vals = _split_vals(tup)
                        if len(vals) != len(cols):
                            continue
                        row = dict(zip(cols, vals))
                        try:
                            oid = int(row.get("id") or row.get("order_id"))
                            cid = int(row["customer_id"])
                        except (TypeError, ValueError):
                            continue
                        (orders if current == "orders" else mappings)[oid] = cid
                    buf = ""
                    current = None
    return orders, mappings


def _split_vals(tup):
    out, cur, inq, esc = [], "", False, False
    for ch in tup:
        if esc:
            cur += ch; esc = False; continue
        if ch == "\\":
            esc = True; continue
        if ch == "'":
            inq = not inq; continue
        if ch == "," and not inq:
            out.append(cur.strip()); cur = ""; continue
        cur += ch
    out.append(cur.strip())
    return [None if v == "NULL" else v for v in out]


def collect_from_backup(backup_dir):
    d = Path(backup_dir)
    manifest = json.loads((d / "manifest.json").read_text()) if (d / "manifest.json").exists() else {}
    orders, mappings = {}, {}
    for f in sorted(d.glob("*.sql.gz")):
        o, m = parse_dump(f)
        orders.update(o)
        mappings.update(m)
    return orders, mappings, manifest


def collect_from_live():
    from resharding.db import connect, load_shard_registry
    from resharding.state import load_state
    st = load_state()
    shards = list((st.ring_v2 or st.ring_v1).shards)
    reg = load_shard_registry()
    orders, mappings = {}, {}
    for sid in shards:
        with connect(sid, reg) as c:
            cur = c.cursor()
            cur.execute("SELECT id, customer_id FROM orders")
            orders.update({int(a): int(b) for a, b in cur.fetchall()})
            try:
                cur.execute("SELECT order_id, customer_id FROM order_index")
                mappings.update({int(a): int(b) for a, b in cur.fetchall()})
            except Exception:  # noqa: BLE001
                pass
            cur.close()
    return orders, mappings, {"source": "live", "shards": shards}


def verify(orders, mappings, sample_limit=10):
    results = []

    missing = [oid for oid in orders if oid not in mappings]
    results.append((
        "I1 every order has a GSI mapping",
        len(missing) == 0,
        f"{len(missing):,} orders without a mapping" + (f" e.g. {missing[:sample_limit]}" if missing else ""),
    ))

    orphan = [oid for oid in mappings if oid not in orders]
    results.append((
        "I2 no orphan mappings (dangling pointer)",
        len(orphan) == 0,
        f"{len(orphan):,} mappings without an order" + (f" e.g. {orphan[:sample_limit]}" if orphan else ""),
    ))

    mismatch = [oid for oid, cid in mappings.items()
                if oid in orders and orders[oid] != cid]
    results.append((
        "I3 mapping customer_id matches",
        len(mismatch) == 0,
        f"{len(mismatch):,} mismatches" + (f" e.g. {mismatch[:sample_limit]}" if mismatch else ""),
    ))

    return results


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--backup", help="backup directory (without it, the live cluster is checked)")
    args = ap.parse_args()

    if args.backup:
        orders, mappings, manifest = collect_from_backup(args.backup)
        src = f"backup {args.backup}"
        if manifest.get("type") == "globally-consistent":
            print(f"manifest: globally consistent backup (write downtime "
                  f"{manifest.get('write_downtime_seconds')}s, mode={manifest.get('mode')})")
        elif manifest:
            print("manifest: per-shard backup (global consistency not guaranteed)")
    else:
        orders, mappings, manifest = collect_from_live()
        src = "the live cluster"

    print(f"\nchecking: {src}")
    print(f"  {len(orders):,} orders / {len(mappings):,} mappings\n")

    ok = True
    for name, passed, detail in verify(orders, mappings):
        print(f"  [{'PASS' if passed else 'FAIL'}] {name}")
        if not passed:
            print(f"         {detail}")
            ok = False

    print()
    if ok:
        print("cross-shard consistency verified - this backup stays consistent when restored.")
    else:
        print("consistency violations found. for a sequential backup, the cause is the gap between per-shard dump times.")
        print("fix: python3 scripts/backup_consistent.py (fence + simultaneous snapshot)")
    sys.exit(0 if ok else 1)


if __name__ == "__main__":
    main()
