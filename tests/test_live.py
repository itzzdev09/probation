"""Shadow runs must not take anything away from live calls."""

from __future__ import annotations

import _socket
import asyncio
import collections
import decimal
import functools
import itertools
import queue
import random
import socket
import sys
import threading
import tracemalloc
import types
from contextvars import ContextVar
from decimal import Decimal
from typing import Any

import pytest

import probation
from probation import live
from probation.live import live_effects
from probation.rules import Rules

from .conftest import group, summaries

USER: ContextVar[str] = ContextVar("USER")
CART: ContextVar[list[int]] = ContextVar("CART")


class Service:
    """Application state that lives as long as the process."""

    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.rate = 2

    def total(self) -> int:
        with self.lock:
            return self.rate


SERVICE = Service()
COUNTER = itertools.count()
LOCK = threading.RLock()


@functools.lru_cache
def cached() -> int:
    return next(COUNTER)


def uses_counter() -> int:
    return next(COUNTER)


def uses_lock() -> int:
    with LOCK:
        return 1


def reads_service() -> int:
    return SERVICE.rate


def calls_service() -> int:
    return SERVICE.total()


def uses_cached() -> int:
    return cached()


def uses_attribute_with_the_same_name(x: Any) -> Any:
    return x.LOCK, x.COUNTER


@pytest.mark.parametrize(
    ("function", "reason"),
    [
        (uses_counter, "reaches COUNTER, which is an iterator shared with live calls"),
        (uses_lock, "reaches LOCK, which is a lock shared with live calls"),
        (reads_service, None),
        (calls_service, "reaches SERVICE.lock, which is a lock shared with live calls"),
        (uses_cached, "reaches COUNTER, which is an iterator shared with live calls"),
        (uses_attribute_with_the_same_name, None),
    ],
)
def test_shared_objects(function: Any, reason: str | None) -> None:
    assert live_effects([function], Rules(), {"tests"}) == reason


def test_captured_objects() -> None:
    waiting: Any = queue.SimpleQueue()
    limit = asyncio.Semaphore(3)
    fine = collections.Counter("abc")
    effects = functools.partial(live_effects, rules=Rules(), packages={"tests"})
    assert effects([lambda: waiting.get()]) == (
        "reaches waiting, which is a queue shared with live calls"
    )
    assert effects([lambda: limit.locked()]) == (
        "reaches limit, which is a lock shared with live calls"
    )
    assert effects([lambda: fine["a"]]) is None


class Lazy:
    """Like the proxies of web frameworks: any use of it runs the application's code."""

    def __init__(self, target: Any) -> None:
        object.__setattr__(self, "target", target)

    @property
    def __class__(self) -> Any:
        return type(self.target())

    def __getattr__(self, name: str) -> Any:
        return getattr(self.target(), name)

    def __iter__(self) -> Any:
        return iter(self.target())

    def __next__(self) -> Any:
        return next(self.target())


class Hostile:
    __slots__ = ("unset",)

    def __getattribute__(self, name: str) -> Any:
        raise RuntimeError(name)


def test_looking_at_an_object_does_not_run_its_code(server: Any) -> None:
    def fetch() -> Any:
        raise AssertionError("the proxy was resolved")

    lazy, hostile = Lazy(fetch), Hostile()
    effects = functools.partial(live_effects, rules=Rules(), packages={"tests"})
    assert (
        effects([lambda: lazy.name]) == "reaches lazy, which is an iterator shared with live calls"
    )
    assert effects([lambda: hostile.name]) is None
    Lazy.__module__ = "framework.local"
    try:
        assert effects([lambda: lazy.name]) == (
            "reaches lazy, which uses framework, which has no adapter and is not on the safe list"
        )
    finally:
        Lazy.__module__ = __name__
    with open(__file__, encoding="utf-8") as words:
        assert effects([lambda: words.readline()]) == "reaches words, which is an open file"
    out, opener = sys.stdout, open  # opening a file is checked when it happens
    assert effects([lambda: opener(out.name)]) is None
    send = socket.socket.send
    assert effects([lambda: send]) is None
    connect = _socket.getaddrinfo
    assert effects([lambda: connect]) == "reaches connect, which uses _socket, which has no adapter"


def test_large_containers_are_not_copied(monkeypatch: pytest.MonkeyPatch) -> None:
    """The look comes before every shadow run, and copying stops all other threads."""
    cache = dict.fromkeys(range(300_000))
    rows = collections.deque(range(300_000))

    def reads(n: int) -> bool:
        return n in cache and n in rows

    live_effects([reads], Rules(), {"tests"})
    tracemalloc.start()
    try:
        assert live_effects([reads], Rules(), {"tests"}) is None
        assert tracemalloc.get_traced_memory()[1] < 100_000  # a copy takes 2.4 MB
    finally:
        tracemalloc.stop()


def test_exact_names() -> None:
    lock = threading.Lock()
    state = types.SimpleNamespace(lock=lock, rate=2)
    look = functools.partial(
        live._look_up, {"state": state, "service": SERVICE}, packages={"tests"}
    )
    assert look(["state", "rate", "real"]) == (2, "state.rate")
    assert look(["state", "later", "x"]) == (None, "state")  # nobody has set it yet
    assert look(["state"]) == (state, "state")
    assert look(["service", "total"]) == (SERVICE, "service")  # a method can use all of it
    assert look(["service", "unknown"]) == (SERVICE, "service")
    assert look(["nothing", "x"]) == (None, "nothing")


LATE: Any = None
SETTINGS = types.ModuleType("tests.settings")
SETTINGS.rate, SETTINGS.jobs = 2, None  # type: ignore[attr-defined]


@pytest.mark.parametrize("place", ["global", "module"])
def test_objects_created_after_the_start_are_noticed(
    start: Any, monkeypatch: pytest.MonkeyPatch, place: str
) -> None:
    """Clients and queues are often made at startup, when the trial is already running."""

    def old(n: int) -> int:
        return n

    @probation.trial(old=old)
    def new(n: int) -> int:
        for jobs in (LATE, SETTINGS.jobs):
            if jobs is not None:
                jobs.put(n)
        return n

    run = start(packages=["tests"])
    new(1)
    run.drain()
    assert run.stats["matched"] == 1
    jobs: queue.SimpleQueue[int] = queue.SimpleQueue()  # written in C, so it can't be guarded
    if place == "global":
        monkeypatch.setitem(globals(), "LATE", jobs)
    else:
        monkeypatch.setattr(SETTINGS, "jobs", jobs)
    new(2)
    run.drain()
    name = "LATE" if place == "global" else "SETTINGS.jobs"
    assert jobs.empty()
    assert group(run, "new").held == f"reaches {name}, which is a queue shared with live calls"
    assert run.stats["matched"] == 1


def test_a_held_group_keeps_serving_the_old_version(start: Any) -> None:
    @probation.trial(old=uses_counter)
    def new() -> int:
        return next(COUNTER) + 0

    run = start(packages=["tests"])
    first = new()
    assert [new(), new()] == [first + 1, first + 2]  # nothing else advanced the counter
    assert run.stats["matched"] == 0
    assert "COUNTER" in group(run, "new").held


def test_shared_queues_are_not_drained(start: Any) -> None:
    jobs: queue.Queue[int] = queue.Queue()
    jobs.put(1)

    def old() -> int:
        return 1

    @probation.trial(old=old)
    def new() -> int:
        return jobs.get(timeout=1)

    run = start(packages=["tests"])
    new()
    run.drain()
    assert jobs.qsize() == 1
    assert "get on a shared queue" in group(run, "new").row.held


def test_shared_random_generator_does_not_advance(start: Any) -> None:
    rng = random.Random(5)
    expected = random.Random(5)

    def old(xs: list[int]) -> Any:
        return rng.randint(1, 100), rng.choice(xs), rng.random()

    @probation.trial(old=old)
    def new(xs: list[int]) -> Any:
        a = rng.randint(1, 100)
        b = rng.choice(xs)
        return a, b, rng.random()

    run = start(packages=["tests"])
    xs = list(range(50))
    for _ in range(20):
        assert new(xs) == (expected.randint(1, 100), expected.choice(xs), expected.random())
    run.drain()
    row = group(run, "new").row
    assert (row.matched, row.mismatched, row.inconclusive) == (20, 0, 0)


def test_private_and_copied_random_generators(start: Any) -> None:
    def old(rng: random.Random, seed: int) -> Any:
        return rng.random(), rng.gauss(0, 1), random.Random(seed).random()

    @probation.trial(old=old)
    def new(rng: random.Random, seed: int) -> Any:
        mine = random.Random(seed + (seed == 3))
        return rng.random(), rng.gauss(0, 1), mine.random()

    run = start(packages=["tests"])
    rng, expected = random.Random(1), random.Random(1)
    for seed in range(5):
        got = new(rng, seed)
        assert got[:2] == (expected.random(), expected.gauss(0, 1))
    run.drain()
    row = group(run, "new").row
    assert (row.matched, row.mismatched) == (4, 1)  # a different seed is a real difference


def test_context_variables_are_seen_and_compared(start: Any) -> None:
    def old(n: int) -> str:
        CART.get().append(n)
        USER.set(USER.get().upper())
        return USER.get()

    @probation.trial(old=old)
    def new(n: int) -> str:
        CART.get().append(n)
        USER.set(USER.get().upper() if n < 3 else "nobody")
        return USER.get() if n < 3 else USER.get().replace("nobody", "ANN")

    run = start(packages=["tests"])
    cart: list[int] = []
    for n in range(4):
        USER.set("ann")
        CART.set(cart)
        assert new(n) == "ANN"
        assert USER.get() == "ANN"
    run.drain()
    assert cart == [0, 1, 2, 3]  # shadow runs changed their own copy
    row = group(run, "new").row
    assert (row.matched, row.mismatched, row.inconclusive) == (3, 1, 0)
    assert summaries(run) == ["arguments[*]: different text"]


def test_async_context_variables(start: Any) -> None:
    async def old() -> str:
        await asyncio.sleep(0)
        USER.set(USER.get() + "!")
        return USER.get()

    @probation.trial(old=old)
    async def new() -> str:
        await asyncio.sleep(0)
        USER.set(USER.get() + "!")
        await asyncio.sleep(0)
        return USER.get()

    async def call(name: str) -> str:
        USER.set(name)
        await new()
        return USER.get()

    async def main() -> list[str]:
        return list(await asyncio.gather(*(call(str(i)) for i in range(5))))

    run = start(packages=["tests"])
    assert asyncio.run(main()) == [f"{i}!" for i in range(5)]
    run.drain()
    assert group(run, "new").row.matched == 5


def test_decimal_context_is_the_callers(start: Any) -> None:
    def old(x: Decimal) -> Decimal:
        return x / 3

    @probation.trial(old=old)
    def new(x: Decimal) -> Decimal:
        return x / Decimal(3)

    run = start(packages=["tests"])
    with decimal.localcontext(prec=5, rounding=decimal.ROUND_UP):
        assert new(Decimal(1)) == Decimal("0.33334")
    run.drain()
    assert group(run, "new").row.matched == 1


def test_exceptions_differ_by_their_attributes_too(start: Any) -> None:
    class HttpError(Exception):
        def __init__(self, *, status: int) -> None:
            self.status = status

    def old(n: int) -> None:
        raise HttpError(status=404)

    @probation.trial(old=old)
    def new(n: int) -> None:
        raise HttpError(status=404 if n else 400)

    run = start(packages=["tests"])
    for n in (0, 1):
        with pytest.raises(HttpError) as caught:
            new(n)
        assert caught.value.status == 404
    run.drain()
    row = group(run, "new").row
    assert (row.matched, row.mismatched) == (1, 1)
    assert "HttpError with different details" in summaries(run)[0]


def test_only_real_differences_between_errors_count(start: Any) -> None:
    fastapi = pytest.importorskip("fastapi")

    def old(n: int) -> None:
        raise fastapi.HTTPException(status_code=404, detail="no such invoice")

    @probation.trial(old=old)
    def new(n: int) -> None:
        raise fastapi.HTTPException(404 if n else 403, detail="no such invoice")

    run = start(packages=["tests"])
    for n in range(3):
        with pytest.raises(fastapi.HTTPException):
            new(n)
    run.drain()
    row = group(run, "new").row
    assert (row.matched, row.mismatched, row.inconclusive) == (2, 1, 0)
