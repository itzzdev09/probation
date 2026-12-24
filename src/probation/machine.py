"""The state machine, as pure functions over stored evidence.

shadow -> canary step 0..n -> promoted
   \\__________ rolled back (final, from any stage)
"""

from __future__ import annotations

from dataclasses import dataclass, field

from .evidence import calls_needed, rate_limit
from .policy import Policy

SHADOW, CANARY, PROMOTED = "shadow", "canary", "promoted"
ROLLED_BACK = "rolled back"
_ORDER = {SHADOW: 0, CANARY: 1, PROMOTED: 2}


@dataclass(slots=True)
class GroupRow:
    """What the store knows about one group."""

    id: str
    members: tuple[str, ...]
    stage: str = SHADOW
    step: int = 0
    step_since: float = 0.0
    rolled_back_at: float | None = None
    reason: str | None = None
    held: str | None = None
    epoch: int = 0  # goes up when evidence is restarted
    matched: int = 0
    mismatched: int = 0  # not explained by an approved cluster
    expected: int = 0  # explained by one
    inconclusive: int = 0
    step_calls: int = 0  # clean compared calls at the current canary step
    unexplained: tuple[str, ...] = ()  # ids of clusters nobody approved
    approved: tuple[str, ...] = ()
    unproven: tuple[tuple[str, int, int], ...] = ()  # (function, version, line)
    links: tuple[str, ...] = ()

    @property
    def compared(self) -> int:
        return self.matched + self.mismatched + self.expected

    @property
    def status(self) -> str:
        return ROLLED_BACK if self.rolled_back_at is not None else self.stage

    @property
    def position(self) -> tuple[int, int]:
        return _ORDER[self.stage], self.step


@dataclass(frozen=True, slots=True)
class Verdict:
    ready: bool
    blockers: tuple[str, ...] = field(default=())


def judge(row: GroupRow, policy: Policy, now: float) -> Verdict:
    """May this group move to its next stage?"""
    if row.rolled_back_at is not None:
        return Verdict(False, (f"rolled back: {row.reason}",))
    if row.stage == PROMOTED:
        return Verdict(False)
    blockers: list[str] = []
    if row.held:
        blockers.append(f"held: {row.held}")
    if row.unexplained:
        n = len(row.unexplained)
        blockers.append(f"{n} unexplained difference{'s' * (n > 1)}")
    if row.unproven:
        n = len(row.unproven)
        blockers.append(f"{n} changed line{'s' * (n > 1)} not proven")
    limit = rate_limit(row.compared, row.mismatched, policy.confidence)
    if limit > policy.max_mismatch_rate and not row.unexplained:
        goal = f"a mismatch rate below {policy.max_mismatch_rate:.2%}"
        if row.mismatched:
            blockers.append(f"{goal} (only known to be below {limit:.2%})")
        else:
            needed = calls_needed(policy.max_mismatch_rate, policy.confidence)
            blockers.append(f"{row.compared:,} of the {needed:,} calls that show {goal}")
    sampled = row.compared + row.inconclusive
    if sampled and row.inconclusive / sampled > policy.max_inconclusive:
        blockers.append(f"{row.inconclusive / sampled:.0%} of sampled calls were inconclusive")
    if row.stage == CANARY:
        if row.step_calls < policy.canary_calls:
            blockers.append(f"{row.step_calls} of {policy.canary_calls} canary calls at this step")
        waited = now - row.step_since
        if waited < policy.canary_seconds:
            blockers.append(f"{waited:.0f} of {policy.canary_seconds:.0f} seconds at this step")
    return Verdict(not blockers, tuple(blockers))


def next_position(row: GroupRow, policy: Policy) -> tuple[str, int]:
    if row.stage == SHADOW:
        return CANARY, 0
    if row.step + 1 < len(policy.canary_steps):
        return CANARY, row.step + 1
    return PROMOTED, 0


def share(row: GroupRow, policy: Policy) -> float:
    """Share of calls the new version serves."""
    if row.rolled_back_at is not None or row.stage == SHADOW:
        return 0.0
    if row.stage == PROMOTED:
        return 1.0
    return policy.canary_steps[min(row.step, len(policy.canary_steps) - 1)]


def combine(rows: list[GroupRow]) -> tuple[str, int, GroupRow | None]:
    """Linked groups act as one: the least advanced stage, and any rollback wins."""
    rolled = next((r for r in rows if r.rolled_back_at is not None), None)
    least = min(rows, key=lambda r: r.position)
    return least.stage, least.step, rolled
