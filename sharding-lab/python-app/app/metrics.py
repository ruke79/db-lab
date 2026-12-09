"""
軽量な可観測性: 外部依存なしで Prometheus テキストフォーマットを公開する。

シャードごとに必ず分けて数えるのが要点だ — 全体の合計だけを見ていると
「shard2 だけが遅くなる」部分障害を見落とす（第 4 段の教訓の可観測性版）。

収集するもの: シャードごとのクエリ数・エラー数・レイテンシのヒストグラム、サーキットの状態。
発展: 本番では prometheus_client + Grafana を使うが、ラベル設計（shard, op）は同じ。
"""
import threading
import time
from contextlib import contextmanager
from typing import Dict

_BUCKETS = [0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1.0, 2.5, 5.0]


class Metrics:
    def __init__(self):
        self._lock = threading.Lock()
        self._counters: Dict[tuple, int] = {}
        self._hist: Dict[tuple, list] = {}   # key -> [bucket counts..., +inf, sum, count]

    def inc(self, name: str, **labels):
        key = (name, tuple(sorted(labels.items())))
        with self._lock:
            self._counters[key] = self._counters.get(key, 0) + 1

    @contextmanager
    def timed(self, name: str, **labels):
        t0 = time.perf_counter()
        try:
            yield
        finally:
            el = time.perf_counter() - t0
            key = (name, tuple(sorted(labels.items())))
            with self._lock:
                h = self._hist.setdefault(key, [0] * (len(_BUCKETS) + 1) + [0.0, 0])
                for i, b in enumerate(_BUCKETS):
                    if el <= b:
                        h[i] += 1
                        break
                else:
                    h[len(_BUCKETS)] += 1
                h[-2] += el
                h[-1] += 1

    def render(self, extra: str = "") -> str:
        lines = []
        with self._lock:
            for (name, labels), v in sorted(self._counters.items()):
                lab = ",".join(f'{k}="{val}"' for k, val in labels)
                lines.append(f"{name}{{{lab}}} {v}")
            for (name, labels), h in sorted(self._hist.items()):
                lab = ",".join(f'{k}="{val}"' for k, val in labels)
                cum = 0
                for i, b in enumerate(_BUCKETS):
                    cum += h[i]
                    lines.append(f'{name}_bucket{{{lab},le="{b}"}} {cum}')
                cum += h[len(_BUCKETS)]
                lines.append(f'{name}_bucket{{{lab},le="+Inf"}} {cum}')
                lines.append(f"{name}_sum{{{lab}}} {h[-2]:.6f}")
                lines.append(f"{name}_count{{{lab}}} {h[-1]}")
        return "\n".join(lines) + ("\n" + extra if extra else "") + "\n"


METRICS = Metrics()
