#!/usr/bin/env python3
"""
Postgres のクエリログ -> analyze_shard_key.py の入力（JSONL）への変換器。

実際のサービス（Mastodon、GitLab など）を評価するには、「そのサービスが実際に
どんなクエリを投げるのか」が必要になる。このスクリプトがその橋渡しをする。

前提: Postgres が次のようにログを出す設定になっていること（setup_mastodon.sh が有効にする）。
  log_statement = 'all'
  log_min_duration_statement = 0

Rails（Mastodon）のように prepared statement を使うアプリは、二行に分かれて記録される:

  LOG:  execute <unnamed>: SELECT "statuses".* FROM "statuses"
        WHERE "statuses"."account_id" = $1 ORDER BY "statuses"."id" DESC LIMIT $2
  DETAIL:  parameters: $1 = '542', $2 = '20'

このスクリプトは二行を合わせて $N を実際の値に置き換えたあと、WHERE 節の
「カラム = 値」を取り出して analyze_shard_key.py が読む形式にする:

  {"op": "statuses.select", "filters": {"account_id": "542"}, "weight": 1}

## 限界（正直な注記）
これは正規表現による近似パーサであり、完全な SQL パーサではない。
- 単純な WHERE 節（カラム = 値、AND でつながるもの）だけを正しく拾う
- サブクエリ、複雑な OR、JOIN の ON 節は無視する（実務でもサブクエリは少数）
- Rails がよく使う "table"."column" という引用符のパターンに合わせてある
目的は「完璧な分析」ではなく「シャードキー候補を素早く絞ること」である。
"""
import argparse
import json
import re
import sys
from collections import Counter
from pathlib import Path

# ログ一行から statement / execute の後ろの SQL を取り出す
STMT_RE = re.compile(r"LOG:\s+(?:statement|execute [^:]*):\s*(.*)")
DETAIL_RE = re.compile(r"DETAIL:\s+parameters:\s*(.*)")
PARAM_PAIR_RE = re.compile(r"\$(\d+)\s*=\s*(NULL|'(?:[^'\\]|\\.)*'|[-\d.]+)")

OP_TABLE_RE = {
    "SELECT": re.compile(r"^SELECT\b.*?\bFROM\s+\"?(\w+)\"?", re.I | re.S),
    "DELETE": re.compile(r"^DELETE\s+FROM\s+\"?(\w+)\"?", re.I),
    "UPDATE": re.compile(r"^UPDATE\s+\"?(\w+)\"?", re.I),
    "INSERT": re.compile(r"^INSERT\s+INTO\s+\"?(\w+)\"?", re.I),
}

# WHERE 節から "table"."column" = 値、または column = 値 のパターンを取り出す。
# Rails スタイルの引用符（"）と素の SQL の両方に対応する。
WHERE_COL_RE = re.compile(
    r'(?:"(\w+)"\."(\w+)"|(\w+))\s*(=|IN)\s*'
    r"(\(?\s*'(?:[^'\\]|\\.)*'|\(?\s*[-\d.]+|\(?\s*NULL)",
    re.I,
)

# INSERT ... ("col1","col2") VALUES (v1,v2) の形からカラムと値の組を取り出す
INSERT_COLS_RE = re.compile(r'INSERT\s+INTO\s+"?\w+"?\s*\(([^)]*)\)\s*VALUES\s*\(([^)]*)\)', re.I)


def unquote(v: str) -> str:
    v = v.strip().lstrip("(").strip()
    if v.upper() == "NULL":
        return None
    if v.startswith("'") and v.endswith("'"):
        return v[1:-1].replace("\\'", "'")
    return v


def substitute_params(sql: str, params: dict) -> str:
    def repl(m):
        n = m.group(0)[1:]  # '$3' -> '3'
        if n in params:
            v = params[n]
            return "NULL" if v is None else f"'{v}'"
        return m.group(0)
    return re.sub(r"\$(\d+)", repl, sql)


def parse_params_line(line: str) -> dict:
    out = {}
    for num, raw in PARAM_PAIR_RE.findall(line):
        out[num] = unquote(raw)
    return out


def extract_op_table(sql: str):
    verb = sql.strip().split(None, 1)[0].upper() if sql.strip() else ""
    for op, pattern in OP_TABLE_RE.items():
        m = pattern.match(sql.strip())
        if m:
            return op.lower(), m.group(1)
    return verb.lower(), None


def extract_where_filters(sql: str) -> dict:
    """WHERE 節より後ろだけを対象に、カラムと値の組を取り出す。"""
    m = re.search(r"\bWHERE\b(.*?)(?:\bORDER BY\b|\bGROUP BY\b|\bLIMIT\b|$)", sql, re.I | re.S)
    if not m:
        return {}
    where = m.group(1)
    filters = {}
    for tbl, col1, col2, _op, val in WHERE_COL_RE.findall(where):
        col = col1 or col2
        if not col:
            continue
        v = unquote(val)
        if v is not None:
            filters[col] = v
    return filters


def extract_insert_filters(sql: str) -> dict:
    m = INSERT_COLS_RE.search(sql)
    if not m:
        return {}
    cols = [c.strip().strip('"') for c in m.group(1).split(",")]
    vals = [unquote(v) for v in m.group(2).split(",")]
    return {c: v for c, v in zip(cols, vals) if v is not None}


def parse_log(path) -> list:
    entries = []
    pending_sql = None
    with open(path, encoding="utf-8", errors="replace") as f:
        for line in f:
            sm = STMT_RE.search(line)
            if sm:
                if pending_sql:  # 直前の statement に DETAIL が無ければ、そのまま確定する
                    entries.append(pending_sql)
                pending_sql = {"raw": sm.group(1).rstrip(";\n "), "params": {}}
                continue
            dm = DETAIL_RE.search(line)
            if dm and pending_sql is not None:
                pending_sql["params"] = parse_params_line(dm.group(1))
                entries.append(pending_sql)
                pending_sql = None
    if pending_sql:
        entries.append(pending_sql)
    return entries


def normalize(entries) -> list:
    out = []
    skipped = Counter()
    for e in entries:
        sql = substitute_params(e["raw"], e["params"])
        op, table = extract_op_table(sql)
        if table is None or op not in ("select", "insert", "update", "delete"):
            skipped[op or "unknown"] += 1
            continue
        if op == "insert":
            filters = extract_insert_filters(sql)
        else:
            filters = extract_where_filters(sql)
        out.append({"op": f"{table}.{op}", "table": table, "filters": filters, "weight": 1})
    return out, skipped


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--log", required=True, help="path to the Postgres log file")
    ap.add_argument("--out", required=True, help="path to the output JSONL")
    ap.add_argument("--table", help="keep only this table's queries (a shard key is usually evaluated per table)")
    args = ap.parse_args()

    raw = parse_log(args.log)
    normalized, skipped = normalize(raw)

    if args.table:
        before = len(normalized)
        normalized = [e for e in normalized if e["table"] == args.table]
        print(f"[extract] --table {args.table}: {before:,} -> {len(normalized):,} entries")

    with open(args.out, "w", encoding="utf-8") as f:
        for e in normalized:
            f.write(json.dumps({"op": e["op"], "filters": e["filters"], "weight": e["weight"]}) + "\n")

    tables = Counter(e["table"] for e in normalized)
    print(f"[extract] {len(raw):,} statements -> {len(normalized):,} parsed -> {args.out}")
    if skipped:
        print(f"[extract] skipped (DDL, transaction control and the like): {dict(skipped)}")
    print("[extract] entries per table:")
    for t, n in tables.most_common(10):
        print(f"    {t:<20} {n:,}")


if __name__ == "__main__":
    main()
