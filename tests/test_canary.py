"""Canary: who gets the new version, and what takes it away again."""

from __future__ import annotations

import asyncio
import threading
import time
from collections import Counter
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

import probation
from probation.cli import main
from probation.context import Version
from probation.runtime import bucket

from .conftest import group, summaries

SLOWLY = {"canary_steps": (0.5,), "canary_calls": 10**6}


@pytest.fixture
def canary(start: Any) -> Callable[..., Any]:
    """Prove `new` in shadow, so that it now serves half of the calls."""

    def begin(old: Any, new: Any, **settings: Any) -> Any:
        function = probation.trial(old=old)(new)
        run = start(packages=["tests"], **{**SLOWLY, **settings})
        for n in range(1, 61):
            result = function(n)
            if asyncio.iscoroutine(result):
                asyncio.run(result)
        run.drain()
        (the_group,) = run.groups.values()
        assert the_group.stage == "canary", (the_group.held, run.stats, summaries(run))
        return run, the_group, function

    return begin


def user(the_group: Any, version: str) -> str:
    """A user who gets this version."""
    below = version == "new"
    return next(
        name
        for name in map("user {}".format, range(1000))
        if (bucket(the_group.family, name) < the_group.share) is below
    )


def test_calls_without_a_user_are_routed_by_chance(canary: Any) -> None:
    def old(n: int) -> str:
        return "same"

    def new(n: int) -> str:
        return "sam" + "e"

    run, the_group, function = canary(old, new, canary_steps=(0.2,))
    chosen = Counter(int(run._choose(the_group)) for _ in range(5000))
    assert 0.17 < chosen[1] / 5000 < 0.23
    with probation.sticky(user(the_group, "new")):
        assert {int(run._choose(the_group)) for _ in range(100)} == {1}
    with probation.sticky(user(the_group, "old")):
        assert {int(run._choose(the_group)) for _ in range(100)} == {0}


def test_a_mismatch_in_canary_rolls_back(canary: Any) -> None:
    def old(n: int) -> int:
        return n

    def new(n: int) -> int:
        return n if n < 999 else 0

    run, the_group, function = canary(old, new)
    with probation.sticky(user(the_group, "new")):
        assert function(999) == 0  # this user was hit
        run.drain()
        assert function(999) == 999
    (row,) = run.store.load().values()
    assert row.status == "rolled back"
    assert "canary mismatch" in row.reason


def test_effects_happen_once_in_canary(canary: Any, server: Any, client: Any) -> None:
    def old(n: int) -> int:
        return client.post("/charge", json={"amount": n}).status_code

    def new(n: int) -> int:
        answer = client.post("/charge", json={"amount": n})
        return answer.status_code

    run, the_group, function = canary(old, new)
    before = len(server.seen)
    for version in ("new", "old", "new"):
        with probation.sticky(user(the_group, version)):
            function(5)
    run.drain()
    assert len(server.seen) - before == 3
    assert the_group.rolled_back is None
    assert the_group.row.mismatched == 0


def test_failure_after_an_external_change_is_not_retried(
    canary: Any, server: Any, client: Any
) -> None:
    def old(n: int) -> int:
        return client.post("/charge", json={"amount": n}).status_code

    def new(n: int) -> int:
        status = client.post("/charge", json={"amount": n}).status_code
        return status if n != 999 else {}["receipt"]

    run, the_group, function = canary(old, new)
    server.seen.clear()
    hold = threading.Event()
    judge = run.worker.handle
    run.worker.handle = lambda job, worker: (hold.wait(5), judge(job, worker))
    with probation.sticky(user(the_group, "new")):
        with pytest.raises(KeyError):
            function(999)
        assert [body for _, _, body in server.seen] == ['{"amount":999}']  # charged once
        # Before anyone knows whose fault it was, the old version is back.
        assert function(999) == 200
    hold.set()
    run.drain()
    assert "canary" in the_group.rolled_back
    assert len(server.seen) == 2


def test_a_failure_both_versions_share_resumes_the_canary(
    canary: Any, server: Any, client: Any
) -> None:
    def old(n: int) -> int:
        client.post("/charge", json={"amount": n})
        return 100 // (n - 999)

    def new(n: int) -> int:
        client.post("/charge", json={"amount": n})
        return 100 // (n - 1000 + 1)

    run, the_group, function = canary(old, new)
    with probation.sticky(user(the_group, "new")):
        with pytest.raises(ZeroDivisionError):
            function(999)
        run.drain()
        assert the_group.rolled_back is None
        assert the_group.paused == 0
        assert int(run._choose(the_group)) == 1


@pytest.mark.parametrize("known", [False, True])
def test_unsampled_canary_failures(canary: Any, known: bool) -> None:
    """Without a comparison, only a kind of failure the old version never had is suspicious."""

    def old(n: int) -> int:
        return {1000: 1}[n] if n > 998 else n

    def new(n: int) -> int:
        return {1000: 1}[n] if n >= 999 else n

    run, the_group, function = canary(old, new, canary_sample_rate=0.0)
    if known:
        with probation.sticky(user(the_group, "old")), pytest.raises(KeyError):
            function(999)
    with probation.sticky(user(the_group, "new")), pytest.raises(KeyError):
        function(999)
    assert (the_group.rolled_back is None) is known


def test_async_canary_failure(canary: Any, server: Any) -> None:
    httpx = pytest.importorskip("httpx")
    url = server.url

    async def old(n: int) -> int:
        async with httpx.AsyncClient(base_url=url, verify=False) as client:
            return (await client.post("/charge", json={"amount": n})).status_code

    async def new(n: int) -> int:
        async with httpx.AsyncClient(base_url=url, verify=False) as client:
            status = (await client.post("/charge", json={"amount": n})).status_code
        return status if n != 999 else [][n]

    run, the_group, function = canary(old, new)
    server.seen.clear()
    with probation.sticky(user(the_group, "new")), pytest.raises(IndexError):
        asyncio.run(function(999))
    run.drain()
    assert len(server.seen) == 1
    assert "IndexError" in the_group.rolled_back


def test_a_slow_canary_rolls_back(canary: Any) -> None:
    def old(n: int) -> int:
        return n

    def new(n: int) -> int:
        time.sleep(0.02 if n > 60 else 0)
        return n

    _, the_group, function = canary(old, new)
    calls = Counter[str]()
    for n in range(100, 1000):
        if the_group.rolled_back:
            break
        version = "new" if n % 5 == 0 else "old"
        calls[version] += 1
        with probation.sticky(user(the_group, version)):
            function(n)
    assert "slower" in the_group.rolled_back
    assert calls["new"] < 40


def test_the_limit_for_slow_calls_is_not_worked_out_on_every_call(
    canary: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    def old(n: int) -> int:
        return n

    def new(n: int) -> int:
        return n + 0

    run, the_group, _ = canary(old, new)
    sizes: list[int] = []

    def counting(values: Any) -> list[float]:
        sizes.append(len(values))
        return sorted(values)

    monkeypatch.setattr("probation.runtime.sorted", counting, raising=False)
    for _ in range(2000):  # far more than the window holds
        run._time(the_group, Version.OLD, 0.001, True)
    assert 2000 / 64 - 1 <= len(sizes) <= 2000 / 64 + 2
    assert the_group.slow_limit == pytest.approx(0.001 * 1.2 + 0.001)


def test_a_canary_call_that_hangs_rolls_back(canary: Any) -> None:
    def old(n: int) -> int:
        return n

    def new(n: int) -> int:
        return n if n != 999 else (time.sleep(3), n)[1]

    _, the_group, function = canary(old, new, max_time_limit=0.3)
    name = user(the_group, "new")

    def call() -> None:
        with probation.sticky(name):
            function(999)

    thread = threading.Thread(target=call)
    thread.start()
    end = time.monotonic() + 5
    while the_group.rolled_back is None and time.monotonic() < end:
        time.sleep(0.02)
    assert "still running" in the_group.rolled_back
    with probation.sticky(name):
        assert function(999) == 999  # everyone else gets the old version
    thread.join()


def hang() -> None:
    lock = threading.Lock()
    lock.acquire()
    lock.acquire()


def test_a_process_that_gave_up_comparing_serves_the_old_version(start: Any) -> None:
    """After two hung shadow runs, nothing here would notice a wrong answer."""

    def old(n: int) -> int:
        return n

    @probation.trial(old=old)
    def one(n: int) -> int:
        hang()
        return n

    @probation.trial(old=old)
    def two(n: int) -> int:
        hang()
        return n

    @probation.trial(old=old)
    def fine(n: int) -> int:
        return n + 0

    run = start(canary_steps=(1.0,), canary_calls=10**6, min_time_limit=0.05)
    for n in range(60):
        fine(n)
    run.drain()
    the_group = group(run, "fine")
    assert run._choose(the_group) is Version.NEW
    for stuck in (one, two):
        before = run.stats["abandoned threads"]
        assert stuck(1) == 1
        end = time.monotonic() + 10
        while run.stats["abandoned threads"] == before and time.monotonic() < end:
            time.sleep(0.02)
    assert run.disabled is not None
    assert run._choose(the_group) is Version.OLD
    assert the_group.rolled_back is None  # other processes can still check it


def test_kill_switch(canary: Any, tmp_path: Path, capsys: Any) -> None:
    def old(n: int) -> int:
        return n

    def new(n: int) -> int:
        return n + 0

    _, the_group, _ = canary(old, new)
    (member,) = the_group.members
    code = main(["rollback", member.id, "--reason", "odd", "--store", str(tmp_path / "state.db")])
    assert code == 0
    end = time.monotonic() + 5
    while the_group.rolled_back is None and time.monotonic() < end:
        time.sleep(0.005)
    assert the_group.mode == 0
    assert "odd" in the_group.rolled_back


def test_an_uncontrolled_effect_in_canary_rolls_back(canary: Any, tmp_path: Path) -> None:
    opener = {"open": open}  # hidden from the checks at start

    def old(n: int) -> int:
        return n

    def new(n: int) -> int:
        return n if n != 999 else (opener["open"](tmp_path / "log.txt", "w").close(), n)[1]

    run, the_group, function = canary(old, new)
    with probation.sticky(user(the_group, "new")):
        assert function(999) == 999
    run.drain()
    assert "can no longer be compared" in the_group.rolled_back


def test_routing_errors_fall_back_to_the_old_version(canary: Any, monkeypatch: Any) -> None:
    def old(n: int) -> int:
        return n

    def new(n: int) -> int:
        return n + 0

    run, _, function = canary(old, new)

    def broken(_: Any) -> Any:
        raise RuntimeError("bug in probation")

    monkeypatch.setattr(run, "_choose", broken)
    assert [function(n) for n in range(20)] == list(range(20))
    assert run.stats["internal errors"] == 20


def test_after_promotion_the_new_version_serves_alone(start: Any) -> None:
    def old(n: int) -> int:
        return n

    @probation.trial(old=old)
    def new(n: int) -> int:
        return n + 0

    run = start(packages=["tests"], canary_steps=(0.5,))
    for _ in range(4):
        for n in range(100):
            new(n)
        run.drain()
    the_group = group(run, "new")
    assert the_group.stage == "promoted"
    before = dict(run.stats)
    assert new(5) == 5
    run.drain()
    assert run.stats == before
    run.roll_back(the_group, "regret")  # still possible as long as this release runs
    assert the_group.mode == 0
