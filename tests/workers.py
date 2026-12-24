"""Worker processes for `test_processes.py`: `python -m tests.workers <role> <store> ...`"""

from __future__ import annotations

import dataclasses
import os
import sys
import threading
import time
from collections.abc import Callable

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


def in_a_fork(work: Callable[[], object]) -> str:
    """What `work` returned in a forked process, or "hung"."""
    answer, into = os.pipe()
    if (pid := os.fork()) == 0:
        os.write(into, str(work()).encode())
        os._exit(0)
    os.close(into)
    end = time.monotonic() + 15
    while os.waitpid(pid, os.WNOHANG) == (0, 0):
        if time.monotonic() > end:
            os.kill(pid, 9)
            os.waitpid(pid, 0)
            return "hung"
        time.sleep(0.005)
    with os.fdopen(answer) as text:
        return text.read()


def prefork(store: str, count: str) -> None:
    """A busy process that forks others. Says how many calls all of them compared."""

    @probation.trial(old=same)
    def new(n: int) -> int:
        return n + 0

    # The state thread uses the store almost all the time, so a fork is likely to hit that.
    policy = dataclasses.replace(
        POLICY, max_mismatch_rate=1e-5, poll_seconds=0.001, flush_seconds=0.001
    )
    run = probation.start(store, policy, packages=["tests"])
    quiet = threading.Event()

    def traffic() -> None:
        while not quiet.is_set():
            new(1)
            time.sleep(0.0002)

    threads = [threading.Thread(target=traffic) for _ in range(3)]
    for one in threads:
        one.start()

    def child() -> int:
        before = run.stats["matched"]
        for n in range(20):
            new(n)
        run.drain()
        return run.stats["matched"] - before

    say("ready")
    answers = []
    for _ in range(int(count)):
        time.sleep(0.02)
        answers.append(in_a_fork(child))
    quiet.set()
    for one in threads:
        one.join()
    run.drain()
    say(*answers, run.stats["matched"])


def same(n: int) -> int:
    return n


def fork_in_canary(store: str) -> None:
    """Fork while another thread is in the middle of a canary call."""

    def old(n: float) -> float:
        time.sleep(n)
        return n

    @probation.trial(old=old)
    def new(n: float) -> float:
        time.sleep(n)
        return n + 0

    policy = dataclasses.replace(
        POLICY, canary_steps=(1.0,), canary_calls=10**6, max_time_limit=0.5
    )
    run = probation.start(store, policy, packages=["tests"])
    (group,) = run.groups.values()
    while group.stage == "shadow":
        new(0)
        time.sleep(0.001)
    say("ready")
    slow = threading.Thread(target=new, args=(0.3,))
    slow.start()
    while not group.running:
        time.sleep(0.001)

    def child() -> str:
        time.sleep(1)  # the call has long ended by now, and here nobody will ever say so
        return group.rolled_back or "fine"

    say(in_a_fork(child))


if __name__ == "__main__":
    roles = (serve, advance, roll_back, prefork, fork_in_canary)
    {role.__name__: role for role in roles}[sys.argv[1]](*sys.argv[2:])
