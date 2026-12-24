"""Worker processes for `test_processes.py`: `python -m tests.workers <role> <store> ...`"""

from __future__ import annotations

import sys
import time

import probation
from probation import Policy
from probation.store import SQLiteStore

POLICY = Policy(
    sample_rate=1.0, shadow_budget=100.0, max_mismatch_rate=0.05, canary_steps=(0.5,),
    canary_calls=20, canary_seconds=0.0, poll_seconds=0.02, flush_seconds=0.05,
)  # fmt: skip


def say(*what: object) -> None:
    print(*what, flush=True)


def serve(store: str, every: str = "0") -> None:
    """Serve calls forever, and report whenever the version in use changes.

    With `every` = 3, the new version is wrong for one input in three.
    """
    wrong = int(every)

    def old(n: int) -> str:
        return f"old {n}"[4:]

    @probation.trial(old=old)
    def new(n: int) -> str:
        return "wrong" if wrong and n % wrong == 0 else str(n)

    run = probation.start(store, POLICY, packages=["tests"])
    (group,) = run.groups.values()
    say("ready")
    before, n = None, 0
    while True:
        n += 1
        new(n)
        now = "rolled back" if group.rolled_back else group.stage
        if now != before:
            say(now, time.time())
            before = now
        time.sleep(0.0005)


def advance(store: str) -> None:
    """For each group named on stdin: push it forward until it is promoted or rolled back."""
    mine = SQLiteStore(store, timeout=10)
    say("ready")
    for line in sys.stdin:
        group = line.split()[0]
        while mine.load()[group].status not in ("rolled back", "promoted"):
            mine.try_advance(group, POLICY)
        say("done")


def roll_back(store: str) -> None:
    mine = SQLiteStore(store, timeout=10)
    say("ready")
    for line in sys.stdin:
        group, delay = line.split()
        time.sleep(float(delay))
        mine.rollback(group, "race")
        say("done")


if __name__ == "__main__":
    {"serve": serve, "advance": advance, "roll_back": roll_back}[sys.argv[1]](*sys.argv[2:])
