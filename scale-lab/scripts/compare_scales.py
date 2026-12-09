#!/usr/bin/env python3
"""
規模ごとの計測結果（results/scale-*.json）を集めて、増加曲線を判定する。

二つの規模 n1 < n2 で時間が t1, t2 なら、増加指数は k = log(t2/t1) / log(n2/n1)。
  k < 0.3        定数    （データが増えても時間はほぼそのまま）
  0.3 <= k < 0.8 準線形  （キャッシュの効きなどで増え方が小さい）
  0.8 <= k < 1.3 線形
  k >= 1.3       超線形  （バッファプールを超えてディスクに落ちるときによく出る）

エンジン（MySQL / PostgreSQL）ごとに別に判定し、ALTER 中の書き込み・読み取りの最大待ちも併せて出す。
同じエンジン・規模を何度も測っていれば、いちばん新しいものを使う。

使い方:
  python3 compare_scales.py                 # results/ のすべて
  python3 compare_scales.py results/a.json results/b.json
"""
import json
import math
import sys
from pathlib import Path

RESULTS_DIR = Path(__file__).resolve().parent.parent / "results"


def classify(k):
    if k < 0.3:
        return "constant"
    if k < 0.8:
        return "sublinear"
    if k < 1.3:
        return "linear"
    return "superlinear"


def metric(r):
    if "seconds" in r:
        return r["seconds"], "s"
    if "gib" in r:
        return r["gib"], "GiB"
    return None, None


def fmt(v, unit):
    if v is None:
        return "-"
    if unit == "s" and v < 1:
        return f"{v * 1000:,.3f} ms"
    return f"{v:,.3f} {unit}"


def main():
    files = [Path(p) for p in sys.argv[1:]] or sorted(RESULTS_DIR.glob("scale-*.json"))
    by_engine = {}
    for f in files:
        d = json.loads(f.read_text(encoding="utf-8"))
        eng = d.get("engine", "mysql")  # engine フィールドができる前の結果は MySQL
        rows = by_engine.setdefault(eng, {})
        prev = rows.get(d["rows"])
        if prev is None or d["timestamp"] > prev["timestamp"]:
            rows[d["rows"]] = d
    shown = 0
    for eng in sorted(by_engine):
        if len(by_engine[eng]) < 2:
            print(f"[{eng}] needs at least two scales (have {sorted(by_engine[eng])}) - skipped\n")
            continue
        print(f"[{eng}]")
        report(by_engine[eng])
        print()
        shown += 1
    if not shown:
        raise SystemExit("no engine has two or more scales to compare")


def report(by_rows):

    scales = sorted(by_rows)
    ops = []
    for n in scales:
        for r in by_rows[n]["results"]:
            if r["op"] not in ops:
                ops.append(r["op"])

    head = f"{'op':24s}" + "".join(f"{n:>16,}" for n in scales) + f"{'exponent k':>12s}  verdict"
    print(head)
    print("-" * (len(head) + 6))
    for op in ops:
        vals = []
        unit = ""
        for n in scales:
            r = next((x for x in by_rows[n]["results"] if x["op"] == op), None)
            v, u = metric(r) if r else (None, None)
            unit = u or unit
            vals.append(v)
        cells = "".join(f"{fmt(v, unit):>16s}" for v in vals)
        known = [(n, v) for n, v in zip(scales, vals) if v]
        if len(known) >= 2:
            (n1, t1), (n2, t2) = known[0], known[-1]
            k = math.log(t2 / t1) / math.log(n2 / n1)
            verdict = f"{k:12.2f}  {classify(k)}"
        else:
            verdict = f"{'-':>12s}"
        print(f"{op:24s}{cells}{verdict}")

        for key, label in (("write_stall_max_s", "  └ write stall max"), ("read_stall_max_s", "  └ read stall max")):
            stalls = [next((x.get(key) for x in by_rows[n]["results"] if x["op"] == op), None)
                      for n in scales]
            if any(s is not None for s in stalls):
                print(f"{label:24s}" + "".join(f"{fmt(s, 's'):>16s}" for s in stalls))


if __name__ == "__main__":
    main()
