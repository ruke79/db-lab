"""
リシャーディングの移動計画の計算。

要となるロジック（compute_plan）は DB に依存しない純粋関数にしてあるので、単体テストができる。
"""
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from typing import Dict, Iterable, List, Tuple

from .router import MigrationAwareRouter


@dataclass
class MigrationPlan:
    """どのキーがどこからどこへ移るべきか"""

    total_keys: int = 0
    moving_keys: int = 0
    # (source_shard, target_shard) -> キーの個数
    transfers: Counter = field(default_factory=Counter)
    # target_shard -> 流入するキーの個数
    inbound: Counter = field(default_factory=Counter)
    # source_shard -> 流出するキーの個数
    outbound: Counter = field(default_factory=Counter)
    # v2 基準での最終的な分布
    final_distribution: Counter = field(default_factory=Counter)

    @property
    def move_ratio(self) -> float:
        return self.moving_keys / self.total_keys if self.total_keys else 0.0


def compute_plan(router: MigrationAwareRouter, keys: Iterable) -> MigrationPlan:
    plan = MigrationPlan()
    for key in keys:
        plan.total_keys += 1
        src = router.v1_shard(key)
        dst = router.v2_shard(key)
        plan.final_distribution[dst] += 1
        if src != dst:
            plan.moving_keys += 1
            plan.transfers[(src, dst)] += 1
            plan.outbound[src] += 1
            plan.inbound[dst] += 1
    return plan


def format_plan(plan: MigrationPlan, ring_v1_shards: List[str], ring_v2_shards: List[str]) -> str:
    lines = []
    lines.append(f"ring v1: {', '.join(ring_v1_shards)}")
    lines.append(f"ring v2: {', '.join(ring_v2_shards)}")
    lines.append("")
    lines.append(f"total keys       : {plan.total_keys:,}")
    lines.append(f"keys to move     : {plan.moving_keys:,} ({plan.move_ratio*100:.2f}%)")
    ideal = 1 / len(ring_v2_shards) * 100
    lines.append(f"theoretical min  : {ideal:.2f}%  (1/{len(ring_v2_shards)})")
    lines.append("")

    if plan.transfers:
        lines.append("transfers between shards (source -> target):")
        for (src, dst), cnt in sorted(plan.transfers.items(), key=lambda x: -x[1]):
            lines.append(f"  {src:8s} -> {dst:8s} : {cnt:>8,}")
        lines.append("")

    lines.append("expected distribution after resharding:")
    total = plan.total_keys or 1
    for sid in ring_v2_shards:
        cnt = plan.final_distribution.get(sid, 0)
        bar = "#" * int(cnt / total * 100)
        lines.append(f"  {sid:8s} {cnt:>8,} ({cnt/total*100:5.2f}%) {bar}")
    return "\n".join(lines)


def compute_modulo_plan(keys: Iterable, n_before: int, n_after: int) -> Tuple[int, int]:
    """
    比較用: 静的モジュロ方式だったら何個が移動したか。
    返り値: (全キー数, 移動するキー数)
    """
    total = 0
    moving = 0
    for key in keys:
        total += 1
        k = int(key)
        if k % n_before != k % n_after:
            moving += 1
    return total, moving
