"""The statistics hold under constant checking, not only at a sample size fixed upfront."""

from __future__ import annotations

import random
from math import log
from pathlib import Path

import pytest

from probation.evidence import RateAlarm, calls_needed, log_evidence, rate_limit


def test_the_pages_name_the_right_numbers() -> None:
    root = Path(__file__).parent.parent
    readme, evaluation = (
        " ".join((root / page).read_text(encoding="utf-8").split())
        for page in ("README.md", "docs/EVALUATION.md")
    )
    for page in (readme, evaluation):
        assert f"{calls_needed(0.001):,} matching calls" in page
    assert f"asks for {calls_needed(0.01)} instead" in readme


@pytest.mark.parametrize("rate", [0.001, 0.01, 0.05, 0.3])
def test_limit_is_rarely_wrong_even_if_checked_after_every_call(rate: float) -> None:
    """Simulate services whose true mismatch rate is `rate`. In how many does the limit
    *ever* fall below the truth? With 95% confidence, at most one in twenty."""
    rng = random.Random(int(rate * 10_000))
    runs, calls, wrong = 2000, int(200 / rate), 0
    threshold = -log(0.05)
    for _ in range(runs):
        n = k = 0
        while True:
            # Evidence against `rate` peaks right before each mismatch, so checking there
            # covers every call in between.
            gap = int(log(1 - rng.random()) / log(1 - rate))
            if log_evidence(min(n + gap, calls), k, rate) >= threshold:
                wrong += 1
                break
            n, k = n + gap + 1, k + 1
            if n >= calls:
                break
    assert wrong / runs <= 0.05


def test_limit_agrees_with_its_definition() -> None:
    for calls, mismatches in ((10, 0), (100, 0), (100, 3), (5000, 1), (20_000, 40)):
        limit = rate_limit(calls, mismatches)
        assert mismatches / calls < limit <= 1
        assert log_evidence(calls, mismatches, limit * 1.001) > -log(0.05)
        assert log_evidence(calls, mismatches, limit * 0.999) < -log(0.05)


def test_limit_moves_in_the_right_direction() -> None:
    assert rate_limit(0, 0) == 1.0
    assert rate_limit(3, 3) == 1.0
    clean = [rate_limit(n, 0) for n in (1, 10, 100, 1000, 10_000)]
    assert clean == sorted(clean, reverse=True)
    dirty = [rate_limit(1000, k) for k in range(6)]
    assert dirty == sorted(dirty)
    assert rate_limit(1000, 0, 0.99) > rate_limit(1000, 0, 0.95)


@pytest.mark.parametrize("rate", [0.05, 0.01, 0.001])
def test_calls_needed(rate: float) -> None:
    n = calls_needed(rate)
    assert rate_limit(n, 0) <= rate < rate_limit(n - 1, 0)


def test_alarm_is_rare_when_nothing_is_wrong_and_quick_when_something_is() -> None:
    rng = random.Random(1)

    def fires(rate: float, calls: int) -> int | None:
        alarm = RateAlarm(allowed=0.2, suspected=0.5)
        return next((i for i in range(1, calls + 1) if alarm.add(rng.random() < rate)), None)

    false_alarms = sum(fires(0.2, 1000) is not None for _ in range(1500))
    assert false_alarms / 1500 <= 0.01
    delays = [fires(1.0, 100) for _ in range(5)]
    assert delays == [6] * 5
