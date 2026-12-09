"""
シャーディング戦略の比較分析。

「なぜ Consistent Hashing を使うのか」を数字で示す。
DB なしでも動く（--simulate）ので、概念だけを素早く確かめられる。
"""
import sys
from pathlib import Path
from typing import Iterable, List

_PYTHON_APP = Path(__file__).resolve().parent.parent / "python-app"
if str(_PYTHON_APP) not in sys.path:
    sys.path.insert(0, str(_PYTHON_APP))

from app.ring import ConsistentHashRing  # noqa: E402


def _shard_names(n: int) -> List[str]:
    return [f"shard{i}" for i in range(n)]


def compare_strategies(keys: Iterable, n_before: int, n_after: int, virtual_nodes: int = 150):
    keys = list(keys)
    total = len(keys)

    # 静的モジュロ
    mod_moved = sum(1 for k in keys if int(k) % n_before != int(k) % n_after)

    # Consistent Hashing
    r1 = ConsistentHashRing(_shard_names(n_before), virtual_nodes)
    r2 = ConsistentHashRing(_shard_names(n_after), virtual_nodes)
    ch_moved = sum(1 for k in keys if r1.resolve(str(k)) != r2.resolve(str(k)))

    return {
        "total": total,
        "modulo_moved": mod_moved,
        "modulo_ratio": mod_moved / total if total else 0,
        "ch_moved": ch_moved,
        "ch_ratio": ch_moved / total if total else 0,
        "ideal_ratio": 1 / n_after,
    }


def vnode_sensitivity(keys: Iterable, n_shards: int, vnode_counts: List[int]):
    """
    仮想ノード数が分散の均等さに与える影響。
    vnode が少ないと特定のシャードにデータが偏る（ホットスポット）。
    """
    keys = list(keys)
    rows = []
    for vn in vnode_counts:
        ring = ConsistentHashRing(_shard_names(n_shards), vn)
        counts = {s: 0 for s in _shard_names(n_shards)}
        for k in keys:
            counts[ring.resolve(str(k))] += 1
        values = list(counts.values())
        ideal = len(keys) / n_shards
        # 最大偏差: 理想的な均等に対し、もっとも多いシャードが何 % 多く持っているか
        max_dev = (max(values) - ideal) / ideal * 100
        spread = (max(values) - min(values)) / ideal * 100
        rows.append(
            {
                "virtual_nodes": vn,
                "min": min(values),
                "max": max(values),
                "max_deviation_pct": max_dev,
                "spread_pct": spread,
            }
        )
    return rows


def format_comparison(res: dict, n_before: int, n_after: int) -> str:
    lines = []
    lines.append(f"data that must move when growing from {n_before} to {n_after} shards")
    lines.append(f"  keys considered: {res['total']:,}")
    lines.append("")
    lines.append(f"  {'strategy':28s} {'moved':>12s} {'ratio':>8s}")
    lines.append(f"  {'-'*50}")
    lines.append(
        f"  {'static modulo (% N)':28s} {res['modulo_moved']:>12,} {res['modulo_ratio']*100:>7.2f}%"
    )
    lines.append(
        f"  {'Consistent Hashing':28s} {res['ch_moved']:>12,} {res['ch_ratio']*100:>7.2f}%"
    )
    lines.append(f"  {'theoretical minimum (1/N)':28s} {'':>12s} {res['ideal_ratio']*100:>7.2f}%")
    lines.append("")
    if res["modulo_moved"]:
        factor = res["modulo_moved"] / max(res["ch_moved"], 1)
        lines.append(f"  => consistent hashing moves about {factor:.1f}x less data.")
    return "\n".join(lines)


def format_vnode_table(rows: List[dict]) -> str:
    lines = []
    lines.append("how the number of virtual nodes affects balance (per-shard deviation)")
    lines.append(f"  {'vnodes':>7s} {'min':>9s} {'max':>9s} {'max dev':>9s} {'spread':>9s}")
    lines.append(f"  {'-'*48}")
    for r in rows:
        lines.append(
            f"  {r['virtual_nodes']:>7d} {r['min']:>9,} {r['max']:>9,} "
            f"{r['max_deviation_pct']:>8.1f}% {r['spread_pct']:>8.1f}%"
        )
    lines.append("")
    lines.append("  with few virtual nodes, data piles up on particular shards (hot spots).")
    lines.append("  but raising it without limit grows the ring and the lookup cost, so 100-200 is practical.")
    return "\n".join(lines)
