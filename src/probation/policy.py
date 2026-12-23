"""Settings that decide how much evidence is enough and how much it may cost."""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True, slots=True)
class Policy:
    # Evidence
    max_mismatch_rate: float = 0.001  # the upper limit must fall below this
    confidence: float = 0.95
    max_inconclusive: float = 0.10  # share of sampled calls that may be inconclusive

    # Canary
    canary_steps: tuple[float, ...] = (0.01, 0.05, 0.25, 0.50)
    canary_calls: int = 200  # clean compared calls needed at each step
    canary_seconds: float = 60.0  # minimum time at each step

    # Cost
    sample_rate: float = 0.10  # share of calls compared while shadowing
    canary_sample_rate: float = 1.0  # share of canary calls compared
    shadow_budget: float = 0.10  # share of one core shadow work may use
    queue_size: int = 256
    max_nodes: int = 50_000  # size limit for copied arguments
    min_time_limit: float = 0.25  # seconds a shadow run may always take
    max_time_limit: float = 5.0
    slowdown_limit: float = 20.0  # times the served version's duration

    # Comparison and storage
    float_tolerance: float = 0.0  # relative; 0 means exact
    capture: str = "redacted"  # or "full", which stores argument values

    # State
    poll_seconds: float = 0.05  # how often workers look for changed state
    flush_seconds: float = 0.5  # how often workers write evidence

    def __post_init__(self) -> None:
        if not self.canary_steps or list(self.canary_steps) != sorted(self.canary_steps):
            raise ValueError("canary_steps must be increasing and not empty")
        if not 0 < self.canary_steps[0] <= self.canary_steps[-1] <= 1:
            raise ValueError("canary_steps must be between 0 and 1")
        if self.capture not in ("redacted", "full"):
            raise ValueError("capture must be 'redacted' or 'full'")
        if not 0 < self.max_mismatch_rate < 1 or not 0 < self.confidence < 1:
            raise ValueError("max_mismatch_rate and confidence must be between 0 and 1")
