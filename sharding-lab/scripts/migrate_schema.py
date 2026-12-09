#!/usr/bin/env python3
"""
N 個のシャードにまたがるスキーママイグレーション。

問題: シャードが 4 つなら ALTER も 4 回、5 つなら 5 回だ。一部にしか当たらないと
     「スキーマドリフト」が生まれ、同じクエリがシャードごとに違う動きをする。必ず
     (a) 全シャードへ、(b) 同じ順序で、(c) どこまで当たったかを追いながら適用する。

方式: 各シャードに schema_migrations(version) テーブルを置き、
     migrations/NNNN_*.sql をファイル名順に、未適用のものだけ適用する。冪等。

使い方:
  python3 scripts/migrate_schema.py --status   # シャードごとの適用バージョン + ドリフトの検出
  python3 scripts/migrate_schema.py --apply    # 未適用のマイグレーションを全シャードへ適用
"""
import argparse
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from resharding.db import connect, load_shard_registry  # noqa: E402
from resharding.state import load_state  # noqa: E402

MIG_DIR = Path(__file__).resolve().parent.parent / "migrations"
ENSURE = ("CREATE TABLE IF NOT EXISTS schema_migrations ("
          "version VARCHAR(64) PRIMARY KEY, applied_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP)")


def list_migrations():
    files = sorted(MIG_DIR.glob("[0-9][0-9][0-9][0-9]_*.sql"))
    out = []
    for f in files:
        m = re.match(r"(\d{4})_", f.name)
        if m:
            out.append((f.name.rsplit(".", 1)[0], f))
    return out  # [(version, path)] ファイル名順 = 適用順


def shards():
    s = load_state()
    r = s.ring_v2 or s.ring_v1
    return list(r.shards)


def applied_versions(conn):
    cur = conn.cursor()
    cur.execute(ENSURE)
    cur.execute("SELECT version FROM schema_migrations ORDER BY version")
    vs = [r[0] for r in cur.fetchall()]
    cur.close()
    return vs


def cmd_status():
    registry = load_shard_registry()
    all_migs = [v for v, _ in list_migrations()]
    per = {}
    for sh in shards():
        with connect(sh, registry) as conn:
            per[sh] = applied_versions(conn)
            conn.commit()
    print(f"migrations defined: {all_migs or '(none)'}")
    baseline = None
    drift = False
    for sh, vs in per.items():
        print(f"  {sh}: {vs or '(none applied)'}")
        if baseline is None:
            baseline = vs
        elif vs != baseline:
            drift = True
    if drift:
        print("WARNING drift detected: the applied versions differ between shards. run --apply to line them up.")
        sys.exit(2)
    print("no drift (every shard is at the same version)")


def cmd_apply():
    registry = load_shard_registry()
    migs = list_migrations()
    if not migs:
        print("no migrations to apply (migrations/NNNN_*.sql)")
        return
    for sh in shards():
        with connect(sh, registry) as conn:
            done = set(applied_versions(conn))
            cur = conn.cursor()
            for version, path in migs:
                if version in done:
                    continue
                sql = path.read_text()
                # コメントは「行単位」で先に取り除かなければならない。
                # 文単位でふるい落とすと "-- コメント\nALTER ..." のチャンク全体が捨てられ、
                # ALTER が静かに抜けるバグになる（テストで実際に捕まえたバグ）。
                clean = "\n".join(l for l in sql.splitlines()
                                  if not l.strip().startswith("--"))
                # セミコロンで分割して実行する（文字列内にセミコロンが無い DDL を前提 — 複雑な SQL はファイルを分ける）
                for stmt in [x.strip() for x in clean.split(";") if x.strip()]:
                    cur.execute(stmt)
                cur.execute("INSERT INTO schema_migrations (version) VALUES (%s)", (version,))
                conn.commit()
                print(f"  [{sh}] applied {version}")
            cur.close()
    print("applied to every shard. checking for drift with --status is recommended.")


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    g = ap.add_mutually_exclusive_group(required=True)
    g.add_argument("--status", action="store_true")
    g.add_argument("--apply", action="store_true")
    a = ap.parse_args()
    cmd_status() if a.status else cmd_apply()
