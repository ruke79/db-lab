"""サーキットブレーカ: 状態遷移とシャードごとの独立性。"""
import sys, time
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "python-app"))
import pytest
from app.circuit import CircuitBreaker, CircuitBreakerRegistry, CircuitOpenError, OPEN, CLOSED


def boom():
    raise RuntimeError("down")


def test_opens_after_threshold_and_rejects_fast():
    cb = CircuitBreaker("s", failure_threshold=3, open_duration=0.3)
    for _ in range(3):
        with pytest.raises(RuntimeError):
            cb.call(boom)
    assert cb._state == OPEN
    with pytest.raises(CircuitOpenError):
        cb.call(lambda: "ok")


def test_half_open_recovers():
    cb = CircuitBreaker("s", failure_threshold=2, open_duration=0.15)
    for _ in range(2):
        with pytest.raises(RuntimeError):
            cb.call(boom)
    time.sleep(0.2)
    assert cb.call(lambda: "ok") == "ok"
    assert cb._state == CLOSED


def test_half_open_failure_reopens():
    cb = CircuitBreaker("s", failure_threshold=2, open_duration=0.15)
    for _ in range(2):
        with pytest.raises(RuntimeError):
            cb.call(boom)
    time.sleep(0.2)
    with pytest.raises(RuntimeError):
        cb.call(boom)
    assert cb._state == OPEN and cb.opened_count == 2


def test_registry_isolation():
    reg = CircuitBreakerRegistry(failure_threshold=2, open_duration=1.0)
    for _ in range(2):
        with pytest.raises(RuntimeError):
            reg.get("shard2").call(boom)
    assert reg.get("shard2").state == OPEN
    assert reg.get("shard0").call(lambda: "ok") == "ok"  # 他のシャードは影響を受けない
