#!/usr/bin/env python3
"""
グローバルに一貫したバックアップの復元。

マニフェストを確認し、全シャードをまとめて復元する。部分復元を防ぐことが要だ —
シャード 1 つだけを過去へ戻すと、その瞬間にシャードをまたぐ整合が崩れる。

使い方:
  python3 scripts/restore_consistent.py --backup backups/consistent-20260725-153000
  python3 scripts/restore_consistent.py --backup ... --shard shard2   # restore one shard (dangerous)
"""
import argparse
import gzip
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from resharding.db import connect, load_shard_registry  # noqa: E402

TABLES = ["orders", "order_index", "dual_write_repair_log", "index_repair_log"]


def restore_shard(sid, path, registry, truncate=True):
    reg = registry
    stmts, buf = [], ""
    with gzip.open(path, "rt", encoding="utf-8", errors="replace") as f:
        for line in f:
            if line.startswith("--"):
                continue
            buf += line
            if line.rstrip().endswith(";"):
                stmts.append(buf.strip())
                buf = ""
    with connect(sid, reg) as conn:
        cur = conn.cursor()
        cur.execute("SET FOREIGN_KEY_CHECKS=0")
        if truncate:
            for t in TABLES:
                try:
                    cur.execute(f"TRUNCATE TABLE {t}")
                except Exception:  # noqa: BLE001
                    pass
        n = 0
        for s in stmts:
            if not s or s.upper().startswith("SET "):
                continue
            cur.execute(s)
            n += 1
        cur.execute("SET FOREIGN_KEY_CHECKS=1")
        conn.commit()
        cur.close()
    return n


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--backup", required=True)
    ap.add_argument("--shard", help="restore only this shard (global consistency may break)")
    ap.add_argument("--yes", action="store_true", help="proceed without asking")
    args = ap.parse_args()

    d = Path(args.backup)
    mf_path = d / "manifest.json"
    if not mf_path.exists():
        sys.exit(f"no manifest found: {mf_path}")
    mf = json.loads(mf_path.read_text())

    print(f"backup type : {mf.get('type')} (mode={mf.get('mode')})")
    print(f"created at  : {mf.get('created_at')}")
    print(f"shards      : {mf.get('shards')}")
    if mf.get("type") != "globally-consistent":
        print("WARNING this is not a globally consistent backup. cross-shard consistency may break after restoring.")

    targets = [args.shard] if args.shard else mf["shards"]
    if args.shard:
        print(f"\nWARNING restoring only one shard ({args.shard}).")
        print("  the other shards stay at the present moment, so global consistency breaks.")
        print("  after restoring, check with verify_consistency.py, and")
        print("  rebuild the GSI mappings with backfill_index.py if needed.")

    if not args.yes:
        if input(f"\nproceed with restoring {targets}? (yes/no) ").strip().lower() != "yes":
            sys.exit("cancelled")

    registry = load_shard_registry()
    for sid in targets:
        path = d / f"{sid}.sql.gz"
        if not path.exists():
            print(f"  [skip] {sid}: no file")
            continue
        n = restore_shard(sid, path, registry)
        print(f"  [ok] {sid}: executed {n:,} statements")

    print("\nrestore finished. to verify:")
    print("  python3 scripts/verify_consistency.py")


if __name__ == "__main__":
    main()
