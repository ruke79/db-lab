#!/usr/bin/env python3
"""
シャードキー候補の評価ツール（"shadow readiness"）。

Figma が実際に使ったアプローチを道具にしたもの。彼らは候補のシャードキーごとに
「実際の本番トラフィックがどう振る舞うか」を事前に予測するフレームワークを作った。

四つの問いに数字で答える:
  Q1. このキーでシャーディングすると、クエリの何 % が単一シャードで終わるか（最重要）
  Q2. データは均等に分散するか                      （容量の偏り）
  Q3. 負荷は均等に分散するか                        （ホットスポット — データとは別物）
  Q4. どのクエリがクロスシャードになるか            （再設計の対象を特定する）

入力: クエリログのサンプル（JSONL）
  {"op":"get_orders","filters":{"customer_id":123},"weight":1}
  {"op":"search","filters":{"status":"PAID"},"weight":1}

使い方:
  python3 analyze_shard_key.py --log samples/workload.jsonl --keys customer_id,order_id,region
  python3 analyze_shard_key.py --log ... --keys customer_id --shards 8
"""
import argparse
import hashlib
import json
import sys
from collections import Counter, defaultdict
from pathlib import Path


def h(key: str, shards: int) -> int:
    return int(hashlib.md5(str(key).encode()).hexdigest()[:8], 16) % shards


def analyze(entries, candidate: str, shards: int):
    single = cross = 0
    cross_ops = Counter()
    rows_per_shard = Counter()      # データ分布（ユニークキー基準）
    load_per_shard = Counter()      # 負荷分布（リクエストの重み基準）
    seen_keys = set()
    hot_keys = Counter()

    for e in entries:
        w = e.get("weight", 1)
        filters = e.get("filters", {})
        val = filters.get(candidate)

        if val is None:
            # このクエリは候補キーを条件に持たない -> 全シャードへのスキャッター
            cross += w
            cross_ops[e.get("op", "?")] += w
            continue

        single += w
        s = h(val, shards)
        load_per_shard[s] += w
        hot_keys[val] += w
        if val not in seen_keys:
            seen_keys.add(val)
            rows_per_shard[s] += 1

    total = single + cross
    return {
        "candidate": candidate,
        "single_pct": (single / total * 100) if total else 0,
        "cross_pct": (cross / total * 100) if total else 0,
        "cross_ops": cross_ops.most_common(5),
        "rows_per_shard": dict(rows_per_shard),
        "load_per_shard": dict(load_per_shard),
        "distinct_keys": len(seen_keys),
        "top_keys": hot_keys.most_common(5),
        "total_weight": total,
    }


def skew(counter: dict, shards: int) -> float:
    """最大 / 平均の比。1.0 が完璧で、2.0 なら一つのシャードが平均の 2 倍。"""
    if not counter:
        return 0.0
    vals = [counter.get(i, 0) for i in range(shards)]
    avg = sum(vals) / shards
    return (max(vals) / avg) if avg else 0.0


def verdict(r, shards):
    """定量的な結果を、実務上の判断に翻訳する。"""
    notes = []
    if r["single_pct"] >= 90:
        notes.append(("GOOD", f"{r['single_pct']:.0f}% of queries hit a single shard - matches the access pattern"))
    elif r["single_pct"] >= 70:
        notes.append(("WARN", f"single-shard {r['single_pct']:.0f}% - the rest scatter; needs a GSI or a separate index"))
    else:
        notes.append(("BAD", f"single-shard only {r['single_pct']:.0f}% - sharding on this key means most queries hit every shard"))

    ds = skew(r["rows_per_shard"], shards)
    ls = skew(r["load_per_shard"], shards)
    if ds <= 1.3:
        notes.append(("GOOD", f"data skew {ds:.2f}x - evenly spread"))
    else:
        notes.append(("WARN" if ds < 2 else "BAD", f"data skew {ds:.2f}x - uneven capacity"))

    if ls <= 1.3:
        notes.append(("GOOD", f"load skew {ls:.2f}x - no hotspot"))
    else:
        notes.append(("WARN" if ls < 2 else "BAD",
                      f"load skew {ls:.2f}x - hotspot risk (data is even but load is not)"))

    if r["distinct_keys"] < shards * 10:
        notes.append(("BAD", f"only {r['distinct_keys']} distinct keys - insufficient cardinality for {shards} shards"))

    # 上位のキーが全体の負荷の大きな割合を占めるなら、単一キーのホットスポット
    if r["top_keys"]:
        top_val, top_w = r["top_keys"][0]
        share = top_w / r["total_weight"] * 100 if r["total_weight"] else 0
        if share > 5:
            notes.append(("BAD", f"the single key '{top_val}' carries {share:.1f}% of the load - "
                                 f"one key alone can burn down a shard"))
    return notes


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--log", required=True, help="query log in JSONL")
    ap.add_argument("--keys", required=True, help="candidate shard keys (comma separated)")
    ap.add_argument("--shards", type=int, default=4)
    args = ap.parse_args()

    entries = []
    with open(args.log, encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if line:
                entries.append(json.loads(line))

    candidates = [k.strip() for k in args.keys.split(",")]
    print(f"Workload: {len(entries):,} queries / {args.shards} shards\n")

    results = []
    for c in candidates:
        r = analyze(entries, c, args.shards)
        results.append(r)

    # サマリ表
    print(f"{'candidate':<18} {'single-shard%':>14} {'data skew':>11} {'load skew':>11} {'distinct':>10}")
    print("-" * 68)
    for r in results:
        print(f"{r['candidate']:<18} {r['single_pct']:>13.1f}% "
              f"{skew(r['rows_per_shard'], args.shards):>10.2f}x "
              f"{skew(r['load_per_shard'], args.shards):>10.2f}x "
              f"{r['distinct_keys']:>10,}")

    # 候補ごとの詳細な判定
    for r in results:
        print(f"\n{'='*68}\nCandidate: {r['candidate']}\n{'='*68}")
        for level, msg in verdict(r, args.shards):
            mark = {"GOOD": "v", "WARN": "!", "BAD": "x"}[level]
            print(f"  [{mark}] {msg}")
        if r["cross_ops"]:
            print("  Queries that become cross-shard (candidates for redesign):")
            for op, w in r["cross_ops"]:
                print(f"      {op}: weight {w:,} ({w/r['total_weight']*100:.1f}%)")

    # ── 総合判定 ──
    # 単一シャード率だけを見てはいけない。region のように「単一シャード 83% だが
    # カーディナリティ 4」という候補が一位に選ばれる罠がある。
    # BAD の判定が一つでもあれば失格にする。
    print(f"\n{'='*68}")
    scored = []
    for r in results:
        v = verdict(r, args.shards)
        bad = [m for lvl, m in v if lvl == "BAD"]
        scored.append((r, bad))

    eligible = [(r, bad) for r, bad in scored if not bad]
    if eligible:
        best = max(eligible, key=lambda x: x[0]["single_pct"])[0]
        print(f"Recommended: {best['candidate']} (single-shard {best['single_pct']:.1f}%, no fatal flaw)")
    else:
        print("No single candidate can be recommended; every one has a fatal flaw:")
        for r, bad in scored:
            print(f"  {r['candidate']}: {bad[0]}")
        print("\nConsider the alternatives:")
        print("  - a composite key (for example tenant_id + user_id)")
        print("  - the key of a parent entity (for example workspace_id - Notion's approach)")
        print("  - a different key per table group (Figma's colo approach)")

    disqualified = [(r, bad) for r, bad in scored if bad]
    if disqualified and eligible:
        print("\nDisqualified (a fatal flaw):")
        for r, bad in disqualified:
            print(f"  x {r['candidate']}: {bad[0]}")

    print("\nNote: do not decide on these numbers alone. Check these as well:")
    print("  - is the key immutable (if it changes, rows have to move)")
    print("  - can future access patterns change (90% today can be broken by a new feature)")
    print("  - can the cross-shard queries be absorbed by a GSI, a search engine, or denormalisation")


if __name__ == "__main__":
    main()
