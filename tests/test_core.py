"""The decorator, end to end: old serves, new is compared, noise is recognised."""

from __future__ import annotations

import asyncio
import random
import threading
import time
from pathlib import Path
from typing import Any

import pytest

import probation
from probation.errors import Unsupported

from .conftest import group, summaries


def test_old_serves_and_same_results_match(start: Any) -> None:
    served: list[str] = []

    def old(x: int) -> int:
        served.append("old")
        return x + 1

    @probation.trial(old=old)
    def f(x: int) -> int:
        return 1 + x

    run = start()
    assert [f(i) for i in range(10)] == list(range(1, 11))
    run.drain()
    assert served == ["old"] * 10
    assert group(run, "f").row.matched == 10


def test_before_start_the_old_version_serves() -> None:
    @probation.trial(old=lambda_old)
    def f(x: int) -> str:
        return "new"

    try:
        assert f(1) == "old"
    finally:
        probation.stop()
    assert f(1) == "new"


def lambda_old(x: int) -> str:
    return "old"


def test_difference_is_found_and_users_get_the_old_result(start: Any) -> None:
    def old(xs: list[int]) -> list[int]:
        return xs[:10]

    @probation.trial(old=old)
    def page(xs: list[int]) -> list[int]:
        return xs[:9]

    run = start()
    for n in (5, 9, 10, 20):
        assert page(list(range(n))) == list(range(min(n, 10)))
    run.drain()
    row = group(run, "page").row
    assert (row.matched, row.mismatched) == (2, 2)
    assert summaries(run) == ["result: one item fewer"]


def test_changes_to_arguments_are_compared(start: Any) -> None:
    def old(items: list[int]) -> int:
        return sum(sorted(items))

    @probation.trial(old=old)
    def total(items: list[int]) -> int:
        items.sort()
        return sum(items)

    run = start()
    items = [3, 1, 2]
    assert total(items) == 6
    assert items == [3, 1, 2]
    run.drain()
    assert group(run, "total").row.mismatched == 1
    assert summaries(run)[0].startswith("arguments['items'][*]")


def test_the_served_version_may_change_its_arguments(start: Any) -> None:
    def old(items: list[int]) -> None:
        items.append(len(items))

    @probation.trial(old=old)
    def grow(items: list[int]) -> None:
        items += [len(items)]

    run = start()
    items: list[int] = []
    for _ in range(5):
        grow(items)
    assert items == [0, 1, 2, 3, 4]
    run.drain()
    assert group(run, "grow").row.matched == 5


def test_noise_is_inconclusive_not_a_mismatch(start: Any) -> None:
    issued = [0]

    def old() -> int:
        issued[0] += 1
        return issued[0]

    @probation.trial(old=old)
    def ticket() -> int:
        issued[0] = issued[0] + 1
        return issued[0]

    run = start()
    for _ in range(5):
        ticket()
    run.drain()
    row = group(run, "ticket").row
    assert (row.matched, row.mismatched, row.inconclusive) == (0, 0, 5)


def test_uncopyable_input_is_inconclusive_not_a_match(start: Any) -> None:
    def old(xs: Any) -> int:
        return sum(xs)

    @probation.trial(old=old)
    def add(xs: Any) -> int:
        return sum(xs)

    run = start()
    assert add(i for i in range(4)) == 6
    run.drain()
    row = group(run, "add").row
    assert (row.compared, row.inconclusive) == (0, 1)


def test_inconclusive_calls_block_promotion(start: Any) -> None:
    def old(x: int, extra: Any) -> int:
        return x

    @probation.trial(old=old)
    def f(x: int, extra: Any) -> int:
        return x

    run = start()
    for i in range(200):
        f(i, None if i % 4 else (n for n in range(1)))  # a quarter can't be copied
    run.drain()
    row = group(run, "f").row
    assert row.matched == 150
    assert row.status == "shadow"


def test_exceptions_are_compared(start: Any) -> None:
    def old(d: dict[str, int]) -> int:
        return d["a"]

    @probation.trial(old=old)
    def get(d: dict[str, int]) -> int | None:
        return d.get("a")

    run = start()
    assert get({"a": 1}) == 1
    with pytest.raises(KeyError):
        get({})
    run.drain()
    row = group(run, "get").row
    assert (row.matched, row.mismatched) == (1, 1)
    assert summaries(run) == ["error: new version no longer raises builtins.KeyError"]


def test_async_functions(start: Any) -> None:
    async def old(x: int) -> int:
        await asyncio.sleep(0)
        return x

    @probation.trial(old=old)
    async def f(x: int) -> int:
        await asyncio.sleep(0.001)
        return x if x < 3 else -x

    run = start()

    async def main() -> list[int]:
        return list(await asyncio.gather(*(f(i) for i in range(5))))

    assert asyncio.run(main()) == [0, 1, 2, 3, 4]
    run.drain()
    row = group(run, "f").row
    assert (row.matched, row.mismatched) == (3, 2)


def test_methods_and_super(start: Any) -> None:
    class Base:
        rate = 2

        def price(self, n: int) -> int:
            return n * self.rate

    class Shop(Base):
        def __init__(self) -> None:
            self.sold = 0

        def _old_price(self, n: int) -> int:
            self.sold += 1
            return super().price(n) + 1

        @probation.trial(old=_old_price)
        def price(self, n: int) -> int:
            self.sold += 1
            return 1 + super().price(n)

    run = start()
    shop = Shop()
    assert [shop.price(i) for i in range(3)] == [1, 3, 5]
    assert shop.sold == 3
    run.drain()
    assert group(run, "price").row.matched == 3


def test_a_bug_in_probation_never_reaches_the_caller(start: Any, monkeypatch: Any) -> None:
    def old(x: int) -> str:
        return "old"

    @probation.trial(old=old)
    def f(x: int) -> str:
        return "new"

    run = start()

    def broken(*args: Any, **kwargs: Any) -> Any:
        raise RuntimeError("bug")

    for target in ("_choose", "_submit", "_time", "_judge", "_has_capacity"):
        with monkeypatch.context() as patch:
            patch.setattr(run, target, broken)
            assert f(1) == "old"
            time.sleep(0.02)
    for module_level in ("snapshot", "Tape"):
        with monkeypatch.context() as patch:
            patch.setattr(f"probation.runtime.{module_level}", broken)
            assert f(1) == "old"
    assert run.stats["internal errors"] >= 6
    assert group(run, "f").row.matched == 0


def test_a_difference_survives_an_error_in_the_store(start: Any, monkeypatch: Any) -> None:
    def old(x: int) -> int:
        return x

    @probation.trial(old=old)
    def f(x: int) -> int:
        return -x

    def broken(*args: Any) -> None:
        raise ValueError("a bug")

    run = start()
    with monkeypatch.context() as patch:
        patch.setattr(run.store, "record", broken)
        assert f(1) == 1
        with pytest.raises(ValueError, match="a bug"):
            run.drain()
    run.drain()
    assert group(run, "f").row.mismatched == 1


def test_a_value_that_wants_to_exit_does_not_stop_the_comparisons(start: Any) -> None:
    class Rude:
        def __init__(self) -> None:
            self.n = 1

        def __hash__(self) -> int:
            return 1

        def __eq__(self, other: object) -> bool:
            raise SystemExit

    def old(x: Any) -> Any:
        return {x}

    @probation.trial(old=old)
    def f(x: Any) -> Any:
        return {x}

    run = start()
    f(Rude())
    f(1)
    run.drain()
    row = group(run, "f").row
    assert (row.matched, row.mismatched, row.inconclusive) == (1, 0, 1)


def test_shadow_that_loops_forever_is_stopped(start: Any) -> None:
    def old(n: int) -> int:
        return n

    @probation.trial(old=old)
    def spin(n: int) -> int:
        while n:
            pass
        return n

    run = start(min_time_limit=0.05)
    assert spin(0) == 0
    assert spin(1) == 1
    assert run.drain()
    assert group(run, "spin").row.mismatched == 1
    assert summaries(run) == ["time: new version ran past the time limit"]
    assert run.stats["abandoned threads"] == 0


def test_shadow_stuck_in_c_code_is_abandoned(start: Any) -> None:
    def old(n: int) -> int:
        return n

    @probation.trial(old=old)
    def stuck(n: int) -> int:
        lock = threading.Lock()
        lock.acquire()
        lock.acquire()  # forever
        return n

    run = start(min_time_limit=0.05)
    assert stuck(1) == 1
    deadline = time.monotonic() + 10
    while not run.stats["abandoned threads"] and time.monotonic() < deadline:
        time.sleep(0.02)
    assert stuck(2) == 2
    run.drain()
    row = group(run, "stuck").row
    assert run.stats["abandoned threads"] == 1
    assert row.compared == 0
    assert "hung in" in row.held


def test_a_shadow_thread_that_ended_is_replaced(start: Any) -> None:
    def old(n: int) -> int:
        return n

    @probation.trial(old=old)
    def f(n: int) -> int:
        return n + 0

    run = start()
    run.jobs.put(None)  # tells the thread to end
    run.worker.thread.join(10)
    assert f(1) == 1
    assert run.drain()
    assert group(run, "f").row.matched == 1
    assert run.disabled is None


def test_full_queue_drops_work_instead_of_blocking(start: Any) -> None:
    def old(n: int) -> int:
        return n

    @probation.trial(old=old)
    def slow(n: int) -> int:
        for _ in range(200_000):
            pass
        return n

    run = start(queue_size=2)
    begin = time.perf_counter()
    for i in range(300):
        slow(i)
    assert time.perf_counter() - begin < 1.0
    assert run.stats["dropped: queue full"] > 200


def test_over_budget_pauses_sampling(start: Any) -> None:
    def old(n: int) -> int:
        return n

    @probation.trial(old=old)
    def busy(n: int) -> int:
        end = time.process_time() + 0
        for _ in range(3_000_000):
            pass
        return n + int(end * 0)

    run = start(shadow_budget=0.001, queue_size=50)
    for i in range(400):
        busy(i)
        time.sleep(0.005)
        if run.stats["dropped: over budget"]:
            break
    assert run.stats["dropped: over budget"]


def test_unsuitable_pairs_are_refused() -> None:
    async def coroutine() -> None: ...
    def generator() -> Any:
        yield 1

    with pytest.raises(Unsupported, match="async"):

        @probation.trial(old=coroutine)
        def a() -> None: ...

    with pytest.raises(Unsupported, match="generator"):

        @probation.trial(old=generator)
        def b() -> Any:
            yield 2


def test_nothing_but_shapes_is_stored(start: Any, tmp_path: Path) -> None:
    def old(user: dict[str, str]) -> str:
        return user["email"]

    @probation.trial(old=old)
    def email(user: dict[str, str]) -> str:
        return user["email"].upper()

    run = start(store=tmp_path / "private.db")
    secret = "".join(["al", "ice@example.com"])  # not a literal, or it may be shown
    email({"email": secret, secret: "x"})
    run.drain()
    assert group(run, "email").row.mismatched == 1
    probation.stop()
    stored = b"".join(p.read_bytes() for p in tmp_path.iterdir())
    assert b"alice" not in stored.lower()


def test_full_capture_is_opt_in(start: Any) -> None:
    def old(name: str) -> str:
        return name

    @probation.trial(old=old)
    def shout(name: str) -> str:
        return name.upper()

    run = start(capture="full")
    shout("bob")
    run.drain()
    assert run.store.clusters()[0].example["input"]["name"] == "'bob'"


def test_clock_random_and_uuid_are_replayed(start: Any) -> None:
    import datetime as dt
    import secrets
    import uuid

    def old(xs: list[int]) -> Any:
        random.shuffle(xs)
        now = dt.datetime.now()
        rest = (dt.datetime.now(dt.UTC), time.time(), uuid.uuid4(), random.choice(xs))
        return [now, *rest, secrets.token_hex(4), dt.date.today(), random.sample(xs, 2)]

    @probation.trial(old=old)
    def draw(xs: list[int]) -> Any:
        random.shuffle(xs)
        now = dt.datetime.now()
        rest = (dt.datetime.now(dt.UTC), time.time(), uuid.uuid4(), random.choice(xs))
        return [now, *rest, secrets.token_hex(4), dt.date.today(), random.sample(xs, 2)]

    run = start(packages=["tests"])
    for _ in range(20):
        draw(list(range(6)))
    run.drain()
    row = group(run, "draw").row
    assert (row.matched, row.mismatched, row.inconclusive) == (20, 0, 0), summaries(run)
