"""
シャードごとのサーキットブレーカ。

なぜ必要か:
シャードが 1 つ「死ぬ」ことより、「死なずに遅くなる」ことのほうがはるかに危険だ。
死んでいればコネクションは即座に拒否されるが（fail fast）、止まっているとすべての
リクエストがタイムアウトまで待つ。その間ワーカスレッドとコネクションがそのシャードに
縛られ、やがて**無事な残りのシャードへのリクエストまで処理する余力がなくなる。**
シャード 1 つの障害が全体障害に広がる典型的な経路だ。

サーキットブレーカは「このシャードは今死んでいる」と判断したら、試行すらせず即座に
失敗させ、障害をそのシャードだけに閉じ込める。

    CLOSED ──(連続失敗 N 回)──> OPEN ──(待ち時間の経過)──> HALF_OPEN
       ^                                                     │
       └──────────(試験呼び出しが成功)───────────────────────┘
                                  │
                                  └──(試験呼び出しが失敗)──> OPEN
"""
import threading
import time
from typing import Callable, Dict

CLOSED = "CLOSED"
OPEN = "OPEN"
HALF_OPEN = "HALF_OPEN"


class CircuitOpenError(Exception):
    """サーキットが開いているため、試行せず即座に失敗させた場合"""

    def __init__(self, shard_id: str, retry_after: float):
        super().__init__(
            f"circuit for shard '{shard_id}' is open; retrying in {retry_after:.1f}s"
        )
        self.shard_id = shard_id
        self.retry_after = retry_after


class CircuitBreaker:
    def __init__(
        self,
        shard_id: str,
        failure_threshold: int = 5,
        open_duration: float = 10.0,
        half_open_max_calls: int = 1,
    ):
        self.shard_id = shard_id
        self.failure_threshold = failure_threshold
        self.open_duration = open_duration
        self.half_open_max_calls = half_open_max_calls

        self._lock = threading.Lock()
        self._state = CLOSED
        self._consecutive_failures = 0
        self._opened_at = 0.0
        self._half_open_calls = 0

        # 観測用の累積統計
        self.total_success = 0
        self.total_failure = 0
        self.total_rejected = 0
        self.opened_count = 0

    # ------------------------------------------------------------------ #
    def call(self, fn: Callable):
        """fn をサーキットブレーカで包んで実行する。"""
        self._before_call()
        try:
            result = fn()
        except Exception:
            self._on_failure()
            raise
        else:
            self._on_success()
            return result

    # ------------------------------------------------------------------ #
    def _before_call(self):
        with self._lock:
            if self._state == OPEN:
                elapsed = time.monotonic() - self._opened_at
                if elapsed < self.open_duration:
                    self.total_rejected += 1
                    raise CircuitOpenError(self.shard_id, self.open_duration - elapsed)
                # 待ち時間が過ぎていれば試験呼び出しを許す
                self._state = HALF_OPEN
                self._half_open_calls = 0

            if self._state == HALF_OPEN:
                if self._half_open_calls >= self.half_open_max_calls:
                    # すでに試験呼び出しが進行中 -> 残りは即座に拒否
                    self.total_rejected += 1
                    raise CircuitOpenError(self.shard_id, self.open_duration)
                self._half_open_calls += 1

    def _on_success(self):
        with self._lock:
            self.total_success += 1
            self._consecutive_failures = 0
            if self._state == HALF_OPEN:
                # 試験呼び出しが成功 -> 正常に復帰
                self._state = CLOSED
                self._half_open_calls = 0

    def _on_failure(self):
        with self._lock:
            self.total_failure += 1
            self._consecutive_failures += 1

            if self._state == HALF_OPEN:
                # 試験呼び出しが失敗 -> もう一度開いて待ち時間をリセット
                self._state = OPEN
                self._opened_at = time.monotonic()
                self._half_open_calls = 0
                self.opened_count += 1
            elif self._consecutive_failures >= self.failure_threshold:
                self._state = OPEN
                self._opened_at = time.monotonic()
                self.opened_count += 1

    # ------------------------------------------------------------------ #
    @property
    def state(self) -> str:
        with self._lock:
            if self._state == OPEN and time.monotonic() - self._opened_at >= self.open_duration:
                return HALF_OPEN  # 観測時点としては試験呼び出しが可能な状態
            return self._state

    def snapshot(self) -> dict:
        return {
            "shard": self.shard_id,
            "state": self.state,
            "consecutiveFailures": self._consecutive_failures,
            "totalSuccess": self.total_success,
            "totalFailure": self.total_failure,
            "totalRejected": self.total_rejected,
            "openedCount": self.opened_count,
        }


class CircuitBreakerRegistry:
    """シャードごとのブレーカを保持する。ブレーカは必ずシャードごとに独立でなければならない。"""

    def __init__(self, **kwargs):
        self._breakers: Dict[str, CircuitBreaker] = {}
        self._lock = threading.Lock()
        self._kwargs = kwargs

    def get(self, shard_id: str) -> CircuitBreaker:
        breaker = self._breakers.get(shard_id)
        if breaker is not None:
            return breaker
        with self._lock:
            breaker = self._breakers.get(shard_id)
            if breaker is None:
                breaker = CircuitBreaker(shard_id, **self._kwargs)
                self._breakers[shard_id] = breaker
            return breaker

    def snapshot(self) -> dict:
        return {sid: b.snapshot() for sid, b in sorted(self._breakers.items())}
