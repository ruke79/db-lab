"""
リシャーディングのコーディネータ CLI。

使用例:
    python -m resharding.cli status
    python -m resharding.cli analyze --simulate 50000
    python -m resharding.cli plan
    python -m resharding.cli begin-dual-write --add-shard shard4
    python -m resharding.cli backfill
    python -m resharding.cli repair
    python -m resharding.cli verify
    python -m resharding.cli cutover
    python -m resharding.cli complete
    python -m resharding.cli cleanup
    python -m resharding.cli rollback
"""
import argparse
import sys

from . import state as st
from .analyze import (
    compare_strategies,
    format_comparison,
    format_vnode_table,
    vnode_sensitivity,
)
from .plan import compute_plan, format_plan
from .router import MigrationAwareRouter


def _load_router():
    s = st.load_state()
    return s, MigrationAwareRouter(s)


def _require_ring_v2(s):
    if s.ring_v2 is None:
        sys.exit("no ring_v2; run 'begin-dual-write --add-shard <id>' first")


def _all_customer_ids(shard_ids):
    from .db import fetch_all_customer_ids

    per_shard = fetch_all_customer_ids(shard_ids)
    seen = set()
    for ids in per_shard.values():
        seen.update(ids)
    return sorted(seen)


# --------------------------------------------------------------------------- #
def cmd_status(args):
    s = st.load_state()
    print(f"state          : {s.state}")
    print(f"ring v1        : {', '.join(s.ring_v1.shards)} (vnode {s.ring_v1.virtual_nodes})")
    if s.ring_v2:
        print(f"ring v2        : {', '.join(s.ring_v2.shards)} (vnode {s.ring_v2.virtual_nodes})")
    else:
        print("ring v2        : (none)")
    print(f"reads from     : {'ring_v2' if s.reads_from_v2 else 'ring_v1'}")
    print(f"writes to      : {'ring_v1 + ring_v2 (dual-write)' if s.writes_both else 'a single ring'}")
    print(f"rollback safe  : {'yes' if s.rollback_safe else 'no'}")
    print(f"last changed   : {s.updated_at or '-'}")


def cmd_analyze(args):
    if args.simulate:
        keys = list(range(1, args.simulate + 1))
        source = f"simulated keys 1..{args.simulate:,}"
    else:
        s = st.load_state()
        keys = _all_customer_ids(s.ring_v1.shards)
        source = f"{len(keys):,} real customer_id values read from the database"

    n_before = args.before
    n_after = args.after
    print(f"[input] {source}\n")
    res = compare_strategies(keys, n_before, n_after, args.virtual_nodes)
    print(format_comparison(res, n_before, n_after))
    print()
    print(format_vnode_table(vnode_sensitivity(keys, n_before, [1, 5, 20, 50, 150, 500])))


def cmd_plan(args):
    s, router = _load_router()
    _require_ring_v2(s)
    if args.simulate:
        keys = list(range(1, args.simulate + 1))
        print(f"[simulated] keys 1..{args.simulate:,}\n")
    else:
        keys = _all_customer_ids(s.ring_v1.shards)
        print(f"[real data] {len(keys):,} customer_id values\n")
    plan = compute_plan(router, keys)
    print(format_plan(plan, s.ring_v1.shards, s.ring_v2.shards))


def cmd_begin_dual_write(args):
    s = st.load_state()
    if s.state != st.STEADY:
        sys.exit(f"this can only start from STEADY; current state: {s.state}")
    if args.add_shard in s.ring_v1.shards:
        sys.exit(f"'{args.add_shard}' is already in the ring")

    s.ring_v2 = st.RingSpec(
        shards=list(s.ring_v1.shards) + [args.add_shard],
        virtual_nodes=s.ring_v1.virtual_nodes,
    )
    s.state = st.DUAL_WRITE
    st.save_state(s)
    print(f"state -> DUAL_WRITE ({args.add_shard} added to ring v2)")
    print("reads still go to v1; writes go to both v1 and v2.")
    print("next: run backfill")


def cmd_backfill(args):
    from .migrate import backfill

    s, router = _load_router()
    _require_ring_v2(s)
    if s.state not in (st.DUAL_WRITE, st.VERIFIED):
        sys.exit(f"this must run in the DUAL_WRITE state; current state: {s.state}")
    backfill(router, s.ring_v1.shards, batch_size=args.batch_size)
    # GSI のマッピング（order_index）も一緒に移す。
    # 注文は customer_id、マッピングは order_id でルーティングされるので、移動の対象が互いに異なる。
    from .index_migrate import backfill_index
    print()
    backfill_index(s.ring_v1, s.ring_v2)
    print("next: run verify")


def cmd_repair(args):
    """dual-write の失敗で溜まった復旧ログを再生する。"""
    from .repair import count_pending, repair as run_repair

    s = st.load_state()
    shards = sorted(set(s.ring_v1.shards) | set(s.ring_v2.shards if s.ring_v2 else []))

    pending = count_pending(shards)
    total = sum(v for v in pending.values() if v > 0)
    print("pending items:")
    for sid, n in sorted(pending.items()):
        print(f"  {sid:8s} {n if n >= 0 else 'unreachable':>11}")

    if total == 0:
        print("\nnothing to repair.")
        return

    print()
    run_repair(shards)


def cmd_verify(args):
    from .repair import count_pending
    from .verify import verify

    s, router = _load_router()
    _require_ring_v2(s)
    all_shards = sorted(set(s.ring_v1.shards) | set(s.ring_v2.shards))

    # 未復旧の dual-write が残っていれば 2 つのリングのデータは違う -> cutover は禁止
    from .index_migrate import pending_index_repairs
    idx_pending = pending_index_repairs(all_shards)
    idx_total = sum(v for v in idx_pending.values() if v > 0)
    if idx_total:
        print(f"[verify] {idx_total:,} GSI mappings still pending -> do not cut over. repair, then retry.")
        sys.exit(1)

    pending = count_pending(all_shards)
    pending_total = sum(v for v in pending.values() if v > 0)
    if pending_total:
        print(f"[verify] {pending_total:,} dual-write items are still pending.")
        for sid, n in sorted(pending.items()):
            if n > 0:
                print(f"  {sid:8s} {n:,}")
        sys.exit("\nrun 'repair' first. do not cut over.")

    result = verify(router, all_shards)

    print()
    for sid, cnt in sorted(result.per_shard_counts.items()):
        print(f"  {sid:8s} {cnt:>10,} rows")

    if result.ok and s.state == st.DUAL_WRITE:
        s.state = st.VERIFIED
        st.save_state(s)
        print("\nstate -> VERIFIED. next: run cutover")
    elif not result.ok:
        sys.exit("\nverification failed. do not cut over. try running backfill again.")


def cmd_cutover(args):
    s = st.load_state()
    if s.state != st.VERIFIED:
        sys.exit(f"cutover is only allowed from VERIFIED; current state: {s.state}")
    s.state = st.CUTOVER
    st.save_state(s)
    print("state -> CUTOVER")
    print("reads now go to v2; writes still go to both rings.")
    print("if anything looks wrong, 'rollback' works immediately. once stable, run 'complete'.")


def cmd_complete(args):
    s = st.load_state()
    if s.state != st.CUTOVER:
        sys.exit(f"complete is only allowed from CUTOVER; current state: {s.state}")
    s.state = st.COMPLETED
    st.save_state(s)
    print("state -> COMPLETED. writes to v1 have stopped.")
    print("from this point a simple rollback is no longer possible (it would need a reverse backfill).")
    print("next: run cleanup")


def cmd_cleanup(args):
    from .index_migrate import cleanup_index
    from .migrate import cleanup_stale

    s, router = _load_router()
    if s.state != st.COMPLETED:
        sys.exit(f"run this only in the COMPLETED state; current state: {s.state}")
    if not args.yes:
        sys.exit("this deletes data. if you are sure, run it again with --yes.")

    cleanup_stale(router, s.ring_v1.shards)
    cleanup_index(s.ring_v1)

    # リングの昇格: v2 が新しい v1 になる
    s.ring_v1 = s.ring_v2
    s.ring_v2 = None
    s.state = st.STEADY
    st.save_state(s)
    print("\nring v2 has been promoted to v1. state -> STEADY (resharding done)")


def cmd_rollback(args):
    s = st.load_state()
    if not s.rollback_safe:
        sys.exit(
            f"a simple rollback is not possible from {s.state}.\n"
            "after COMPLETED, writes to v1 have stopped, so a reverse backfill would be needed."
        )
    s.state = st.STEADY
    s.ring_v2 = None
    st.save_state(s)
    print("state -> STEADY (rollback done)")
    print("both reads and writes are back on v1.")
    print("the data copied to v2 is still there, but it is out of the ring, so it takes no traffic.")


# --------------------------------------------------------------------------- #
def main():
    p = argparse.ArgumentParser(prog="resharding.cli", description="resharding coordinator")
    sub = p.add_subparsers(dest="cmd", required=True)

    sub.add_parser("status", help="show the current state").set_defaults(func=cmd_status)

    a = sub.add_parser("analyze", help="compare sharding strategies")
    a.add_argument("--simulate", type=int, default=0, help="simulate with keys 1..N instead of reading the database")
    a.add_argument("--before", type=int, default=4)
    a.add_argument("--after", type=int, default=5)
    a.add_argument("--virtual-nodes", type=int, default=150)
    a.set_defaults(func=cmd_analyze)

    pl = sub.add_parser("plan", help="compute the migration plan")
    pl.add_argument("--simulate", type=int, default=0)
    pl.set_defaults(func=cmd_plan)

    b = sub.add_parser("begin-dual-write", help="start dual-write")
    b.add_argument("--add-shard", required=True)
    b.set_defaults(func=cmd_begin_dual_write)

    bf = sub.add_parser("backfill", help="copy the historical data")
    bf.add_argument("--batch-size", type=int, default=1000)
    bf.set_defaults(func=cmd_backfill)

    sub.add_parser("repair", help="repair the items dual-write failed to write").set_defaults(func=cmd_repair)
    sub.add_parser("verify", help="verify consistency").set_defaults(func=cmd_verify)
    sub.add_parser("cutover", help="switch reads to v2").set_defaults(func=cmd_cutover)
    sub.add_parser("complete", help="stop writing to v1").set_defaults(func=cmd_complete)

    cl = sub.add_parser("cleanup", help="delete the rows left at their old locations")
    cl.add_argument("--yes", action="store_true")
    cl.set_defaults(func=cmd_cleanup)

    sub.add_parser("rollback", help="roll back to STEADY").set_defaults(func=cmd_rollback)

    args = p.parse_args()
    args.func(args)


if __name__ == "__main__":
    main()
