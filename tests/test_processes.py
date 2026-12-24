"""Several processes, one store: races, killed workers and a store that goes away."""

from __future__ import annotations

import os
import subprocess
import sys
import time
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import pytest

import probation
from probation.errors import StoreUnavailable
from probation.evidence import calls_needed
from probation.store import Evidence, SQLiteStore

from .conftest import group

ROOT = Path(__file__).parent.parent


@pytest.fixture
def spawn(tmp_path: Path) -> Iterator[Callable[..., Any]]:
    """Start worker processes and wait until they are ready."""
    running: list[Any] = []

    def start(role: str, *args: object, count: int = 1) -> Any:
        new = [
            subprocess.Popen(
                [sys.executable, "-m", "tests.workers", role, str(tmp_path / "state.db"),
                 *map(str, args)],
                cwd=ROOT, stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True,
            )
            for _ in range(count)
        ]  # fmt: skip
        running.extend(new)
        for one in new:
            assert one.stdout.readline() == "ready\n"
        return new

    yield start
    for one in running:
        one.kill()
        one.wait()
        one.stdin.close()
        one.stdout.close()


def wait_for(condition: Callable[[], Any], timeout: float = 20) -> Any:
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        found = condition()
        if found:
            return found
        time.sleep(0.02)
    raise AssertionError("timed out")


def test_rollback_beats_promotion_in_every_order(tmp_path: Path, spawn: Any) -> None:
    """Four processes push a group forward while another rolls it back.

    Whoever gets there first, the group ends up rolled back and never moves afterwards.
    """
    store = SQLiteStore(tmp_path / "state.db")
    store.load()
    racers = [*spawn("advance", count=3), *spawn("roll_back")]
    finals = set()
    for round_ in range(30):
        gid = f"g{round_}"
        store.register(gid, ["app:f"], [])
        store.record(gid, Evidence(0, "shadow", 0, matched=1000))
        for one in racers:
            one.stdin.write(f"{gid} {round_ % 6 * 0.004}\n")
            one.stdin.flush()
        # Evidence for the canary step arrives at the same time.
        while store.load()[gid].status not in ("promoted", "rolled back"):
            row = store.load()[gid]
            store.record(gid, Evidence(row.epoch, row.stage, row.step, matched=20))
        for one in racers:
            assert one.stdout.readline() == "done\n"
        row = store.load()[gid]
        events = [event for _, event, _ in store.history(gid)]
        finals.add(row.stage)
        assert row.status == "rolled back"
        assert events.count("rolled back") == 1
        assert events[-1] == "rolled back"
        assert not store.try_advance(gid, probation.Policy())
    assert len(finals) > 1  # the rollback really did arrive at different moments
    store.close()


def test_killed_workers_never_leave_unproven_code_promoted(tmp_path: Path, spawn: Any) -> None:
    """One input in three is wrong. Workers are killed at random moments and replaced.

    All of them together see at most 26 good calls before a wrong one, and 59 are needed.
    So the new version can only get ahead if a killed worker's mismatches are lost and its
    matches are not.
    """
    assert calls_needed(0.05) == 59
    workers = spawn("serve", 3, count=4)
    for pause in (0.05, 0.12, 0.3):
        time.sleep(pause)
        for one in workers[:3]:
            one.kill()
        workers = [*workers[3:], *spawn("serve", 3, count=3)]
    store = SQLiteStore(tmp_path / "state.db")
    (row,) = wait_for(lambda: [r for r in store.load().values() if r.compared > 200])
    events = [event for _, event, _ in store.history(row.id)]
    assert "advanced" not in events
    assert row.unexplained
    store.close()


def test_a_rollback_reaches_every_worker(tmp_path: Path, spawn: Any) -> None:
    workers = spawn("serve", count=3)
    store = SQLiteStore(tmp_path / "state.db")
    wait_for(lambda: [r for r in store.load().values() if r.stage == "promoted"])
    (gid,) = store.load()
    asked = time.time()
    store.rollback(gid, "kill switch")
    for one in workers:
        for line in one.stdout:
            if line.startswith("rolled back"):
                assert float(line.split()[-1]) - asked < 2
                break
    history = store.history(gid)
    matched = store.load()[gid].matched
    assert matched >= calls_needed(0.05)
    assert [event for _, event, _ in history].count("advanced") == 2
    store.close()


needs_fork = pytest.mark.skipif(not hasattr(os, "fork"), reason="this system can't fork")


@needs_fork
def test_forked_processes_report_only_their_own_calls(tmp_path: Path, spawn: Any) -> None:
    """Some servers load the application once and then fork their workers.

    A fork copies what the parent has not reported yet. Reported by both, those calls would
    count twice, and a function could be promoted with too little evidence.
    """
    (one,) = spawn("prefork", 25)
    *children, parent = one.stdout.readline().split()
    assert children == ["20"] * 25  # none of them hangs
    store = SQLiteStore(tmp_path / "state.db")
    (row,) = store.load().values()
    assert row.matched == 25 * 20 + int(parent)
    store.close()


@needs_fork
def test_a_fork_does_not_inherit_calls_in_progress(tmp_path: Path, spawn: Any) -> None:
    (one,) = spawn("fork_in_canary")
    assert one.stdout.readline() == "fine\n"
    store = SQLiteStore(tmp_path / "state.db")
    (row,) = store.load().values()
    assert row.status == "canary"
    store.close()


@pytest.mark.skipif(sys.platform == "win32", reason="Windows can't delete an open file")
def test_deleting_the_store_under_running_workers(tmp_path: Path, spawn: Any) -> None:
    workers = spawn("serve", count=3)
    for _ in range(3):
        store = SQLiteStore(tmp_path / "state.db")
        wait_for(lambda s=store: [r for r in s.load().values() if r.stage == "promoted"])
        for path in tmp_path.glob("state.db*"):
            path.unlink()
        store.close()
    store = SQLiteStore(tmp_path / "state.db")
    (row,) = wait_for(lambda: [r for r in store.load().values() if r.stage == "promoted"])
    store.rollback(row.id, "still shared")
    for one in workers:
        assert one.poll() is None
        for line in one.stdout:
            if line.startswith("rolled back"):
                break
    with store._errors() as db:
        assert db.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
    store.close()


class Failing(SQLiteStore):
    """A store that can be switched off."""

    down = False

    def _errors(self) -> Any:
        if self.down:
            raise StoreUnavailable("the disk is gone")
        return super()._errors()


def test_a_dead_store_freezes_the_state(start: Any, tmp_path: Path) -> None:
    def old(n: int) -> int:
        return n

    @probation.trial(old=old)
    def new(n: int) -> int:
        return n + 0

    store = Failing(tmp_path / "state.db")
    run = start(store=store, canary_steps=(0.5,), packages=["tests"])
    the_group = group(run, "new")
    for n in range(100):
        new(n)
    run.drain()
    assert the_group.stage == "canary"
    store.down = True
    for _ in range(5):
        for n in range(200):
            assert new(n) == n
        run.drain()
    assert (the_group.stage, the_group.step) == ("canary", 0)  # known state, no promotion
    assert run.stats["store errors"] > 0
    assert not run.store_ok
    store.down = False
    run.drain()
    assert the_group.stage == "promoted"  # nothing learned in the meantime was lost


def test_no_store_at_start_means_the_old_version_serves(start: Any, tmp_path: Path) -> None:
    def old(n: int) -> str:
        return "old"

    @probation.trial(old=old)
    def new(n: int) -> str:
        return "new"

    store = Failing(tmp_path / "state.db")
    store.down = True
    run = start(store=store, packages=["tests"])
    assert {new(n) for n in range(100)} == {"old"}
    run.drain()
    assert group(run, "new").stage == "shadow"
    store.down = False
    run.drain()
    new(1)
    run.drain()
    assert group(run, "new").row.mismatched == 1  # comparing starts once the state is known


def test_a_rollback_survives_a_dead_store(start: Any, tmp_path: Path) -> None:
    def old(n: int) -> int:
        return n

    @probation.trial(old=old)
    def new(n: int) -> int:
        return n + (n == 999)

    store = Failing(tmp_path / "state.db")
    run = start(store=store, canary_steps=(0.9,), canary_calls=10_000, packages=["tests"])
    for n in range(100):
        new(n)
    run.drain()
    the_group = group(run, "new")
    assert the_group.stage == "canary"
    store.down = True
    while not the_group.rolled_back:
        new(999)
        run.drain()
    assert {new(999) for _ in range(100)} == {999}  # effective here, though not stored yet
    store.down = False
    run.drain()
    (row,) = store.load().values()
    assert row.status == "rolled back"


def test_a_replaced_store_starts_over(start: Any, tmp_path: Path) -> None:
    """Someone deletes the state: the old version serves again, and nothing is assumed proven."""

    def old(n: int) -> int:
        return n

    @probation.trial(old=old)
    def new(n: int) -> int:
        return n + 0

    run = start(canary_steps=(0.5,), canary_calls=10_000, packages=["tests"])
    for n in range(100):
        new(n)
    run.drain()
    the_group = group(run, "new")
    assert the_group.stage == "canary"
    with run.tick_lock:
        run.store.close()
        for path in tmp_path.glob("state.db*"):
            path.unlink()
    run._tick(flush=True)
    assert the_group.stage == "shadow"
    row = the_group.row
    assert (row.compared, len(row.unproven)) == (0, 2)  # the line before and after
    for n in range(100):
        new(n)
    run.drain()
    assert the_group.stage == "canary"
