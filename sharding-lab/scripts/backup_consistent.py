#!/usr/bin/env python3
"""
グローバルに一貫したバックアップのコーディネータ。

設計の背景と、なぜこうするのかは CONSISTENT_BACKUP.md を参照。

中心の流れ:
  1. 書き込みフェンス ON（読み取りは許可したまま）
  2. ドレイン待ち      （進行中だった書き込みが終わるのを待つ）
  3. 停止の確認        （全シャードの gtid_executed が安定したか 2 回比べる）
  4. スナップショットの固定 ★（全シャードで START TRANSACTION WITH CONSISTENT SNAPSHOT）
  5. フェンス OFF      （← ここまでがダウンタイム。普通は 1〜3 秒）
  6. ダンプ            （固定した MVCC スナップショットから読むので新しい書き込みは見えない）

mysqldump を使わない理由: トランザクションの開始時点をこちらで制御できないので、
「全シャードで同時に」固定できない。だから自分でコネクションを開き SELECT でダンプする
（mydumper がやっているのと同じやり方）。

使い方:
  python3 scripts/backup_consistent.py
  python3 scripts/backup_consistent.py --mode fence-full   # ダンプの間ずっとフェンスを維持
  python3 scripts/backup_consistent.py --ttl 60 --drain 3
"""
import argparse
import gzip
import json
import sys
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "python-app"))

from app import fence as fencemod  # noqa: E402
from resharding.db import connect, load_shard_registry  # noqa: E402
from resharding.state import load_state  # noqa: E402

# バックアップ対象のテーブル。並びがそのまま復元の順序だ（FK が無いので自由だが明示的に固定する）。
TABLES = ["orders", "order_index", "dual_write_repair_log", "index_repair_log"]


def log(msg):
    print(f"[{datetime.now().strftime('%H:%M:%S')}] {msg}", flush=True)


def gtid_of(conn) -> str:
    cur = conn.cursor()
    cur.execute("SELECT @@global.gtid_executed")
    v = cur.fetchone()[0] or ""
    cur.close()
    return v.replace("\n", "")


def wait_for_quiescence(conns, attempts: int, interval: float) -> dict:
    """
    書き込みが実際に止まったかを確認する。

    フェンスを張っても、すでに始まっているトランザクションは進行中かもしれない。
    gtid_executed を 2 回読み、値が変わらなければコミットが止まったと判断する。
    この確認なしにスナップショットを取ると「半分だけのトランザクション」を
    バックアップしてしまうことがある。
    """
    for i in range(1, attempts + 1):
        first = {sid: gtid_of(c) for sid, c in conns.items()}
        time.sleep(interval)
        second = {sid: gtid_of(c) for sid, c in conns.items()}
        moved = [sid for sid in first if first[sid] != second[sid]]
        if not moved:
            log(f"  quiesce check OK (attempt {i}/{attempts}) - GTID is stable on every shard")
            return second
        log(f"  writes still in flight: {moved} (attempt {i}/{attempts}) rechecking...")
    raise RuntimeError(
        "writes did not stop. check for a client that ignores the fence "
        "(a batch job or a manual connection that bypasses the app)."
    )


def dump_table(conn, table: str, out, chunk: int = 5000) -> int:
    """固定したスナップショットトランザクションからテーブルをダンプする。INSERT 文として出力。"""
    cur = conn.cursor()
    try:
        cur.execute(f"SELECT * FROM {table}")
    except Exception as e:  # noqa: BLE001
        cur.close()
        log(f"    [skip] {table}: {type(e).__name__} (no such table, etc.)")
        return 0
    cols = [d[0] for d in cur.description]
    collist = ", ".join(f"`{c}`" for c in cols)
    n = 0
    out.write(f"-- table: {table}\n".encode())
    while True:
        rows = cur.fetchmany(chunk)
        if not rows:
            break
        values = []
        for r in rows:
            vals = []
            for v in r:
                if v is None:
                    vals.append("NULL")
                elif isinstance(v, (int, float)):
                    vals.append(str(v))
                else:
                    esc = str(v).replace("\\", "\\\\").replace("'", "\\'")
                    vals.append(f"'{esc}'")
            values.append("(" + ",".join(vals) + ")")
        out.write(
            (f"INSERT INTO `{table}` ({collist}) VALUES\n"
             + ",\n".join(values) + ";\n").encode()
        )
        n += len(rows)
    cur.close()
    return n


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--mode", choices=["snapshot", "fence-full"], default="snapshot",
                    help="snapshot=release the fence once the snapshot is pinned (recommended) / fence-full=hold the fence through the dump")
    ap.add_argument("--ttl", type=float, default=30.0, help="fence TTL in seconds (expires on its own)")
    ap.add_argument("--drain", type=float, default=1.0, help="seconds to wait for draining after fencing")
    ap.add_argument("--quiesce-attempts", type=int, default=5)
    ap.add_argument("--quiesce-interval", type=float, default=0.4)
    ap.add_argument("--out", default=None)
    args = ap.parse_args()

    st = load_state()
    ring = st.ring_v2 or st.ring_v1
    shards = list(ring.shards)
    registry = load_shard_registry()

    stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
    outdir = Path(args.out or (ROOT / "backups" / f"consistent-{stamp}"))
    outdir.mkdir(parents=True, exist_ok=True)

    fence_id = f"backup-{uuid.uuid4().hex[:8]}"
    log(f"starting a globally consistent backup (mode={args.mode}, shards={shards})")
    log(f"output: {outdir}")

    conns = {}
    fence_held = False
    t_fence_on = t_fence_off = None
    try:
        # シャードごとにコーディネータ専用のコネクション（autocommit=False）
        for sid in shards:
            ctx = connect(sid, registry)
            conns[sid] = ctx.__enter__()
            conns[sid]._ctx = ctx  # 後片付け用

        # -- 1. フェンス ON --
        fencemod.acquire(fence_id, args.ttl, reason="global consistent backup")
        fence_held = True
        t_fence_on = time.time()
        log(f"  [1] fence ON (id={fence_id}, ttl={args.ttl}s) - writes paused, reads continue")

        # -- 2. ドレイン待ち --
        # アプリがフェンスファイルをポーリングして気づくまでの時間 + 進行中のトランザクションが終わる時間
        log(f"  [2] draining for {args.drain}s (app polling + in-flight writes finishing)")
        time.sleep(args.drain)

        # -- 3. 停止の確認 --
        log("  [3] quiesce check (is gtid_executed stable)")
        gtid_before = wait_for_quiescence(conns, args.quiesce_attempts, args.quiesce_interval)

        # -- 4. スナップショットの同時固定 ★ --
        log("  [4] pinning the snapshot on every shard (START TRANSACTION WITH CONSISTENT SNAPSHOT)")
        consistency_point = {}
        for sid, c in conns.items():
            cur = c.cursor()
            cur.execute("SET SESSION TRANSACTION ISOLATION LEVEL REPEATABLE READ")
            cur.execute("START TRANSACTION WITH CONSISTENT SNAPSHOT")
            cur.close()
            consistency_point[sid] = gtid_of(c)
        log(f"      global consistency point taken: {len(consistency_point)} shards")

        # 停止確認の時点とスナップショット時点の GTID が同じでなければならない（その間に書き込みが無かった証拠）
        drifted = [s for s in shards if consistency_point[s] != gtid_before[s]]
        if drifted:
            raise RuntimeError(f"a write landed while pinning the snapshot: {drifted} - aborting the backup")

        # -- 5. フェンス OFF（snapshot モード）--
        if args.mode == "snapshot":
            fencemod.release()
            fence_held = False
            t_fence_off = time.time()
            log(f"  [5] fence OFF - writes resume. downtime {t_fence_off - t_fence_on:.2f}s")
            log("      (the dump that follows reads the pinned snapshot, so new writes do not affect it)")
        else:
            log("  [5] fence-full mode: holding the fence until the dump finishes")

        # -- 6. ダンプ --
        log("  [6] starting the dump")
        counts = {}
        for sid, c in conns.items():
            path = outdir / f"{sid}.sql.gz"
            total = 0
            with gzip.open(path, "wb") as out:
                out.write(f"-- shard: {sid}\n".encode())
                out.write(f"-- consistency_point(gtid): {consistency_point[sid]}\n".encode())
                out.write(b"SET FOREIGN_KEY_CHECKS=0;\n")
                for t in TABLES:
                    total += dump_table(c, t, out)
                out.write(b"SET FOREIGN_KEY_CHECKS=1;\n")
            counts[sid] = total
            log(f"      {sid}: {total:,} rows -> {path.name}")
            # in fence-full mode, renew the lease if the dump runs long
            if fence_held and (time.time() - t_fence_on) > args.ttl * 0.5:
                fencemod.renew(fence_id, args.ttl)
                log(f"      fence lease renewed (+{args.ttl}s)")

        # スナップショットトランザクションの終了
        for c in conns.values():
            c.rollback()  # 読み取り専用だったのでロールバックで片付ける

        if fence_held:
            fencemod.release()
            fence_held = False
            t_fence_off = time.time()
            log(f"  fence OFF - downtime {t_fence_off - t_fence_on:.2f}s")

        # -- 7. マニフェスト --
        manifest = {
            "type": "globally-consistent",
            "mode": args.mode,
            "created_at": datetime.now(timezone.utc).isoformat(),
            "fence_id": fence_id,
            "write_downtime_seconds": round((t_fence_off or time.time()) - t_fence_on, 3),
            "shards": shards,
            "consistency_point": consistency_point,   # シャードごとの GTID = グローバルな一貫点
            "row_counts": counts,
            "tables": TABLES,
            "ring": {"shards": list(ring.shards), "virtual_nodes": ring.virtual_nodes},
        }
        (outdir / "manifest.json").write_text(
            json.dumps(manifest, indent=2, ensure_ascii=False), encoding="utf-8")

        log(f"done: {outdir}")
        log(f"  write downtime: {manifest['write_downtime_seconds']}s")
        log(f"  total {sum(counts.values()):,} rows")
        log("verify with: python3 scripts/verify_consistency.py --backup " + str(outdir))

    finally:
        if fence_held:
            # どんな例外が出てもフェンスは必ず外す。
            # （外せなくても TTL があるので最大 args.ttl 後に自動で解除される）
            try:
                fencemod.release()
                log("  [cleanup] fence released")
            except Exception:  # noqa: BLE001
                log(f"  [warning] failed to release the fence! it expires on its own in {args.ttl}s.")
        for c in conns.values():
            try:
                c._ctx.__exit__(None, None, None)
            except Exception:  # noqa: BLE001
                pass


if __name__ == "__main__":
    main()
