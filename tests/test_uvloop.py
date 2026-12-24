"""uvloop is an event loop written in C, so patches of Python's own loop don't reach it."""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Coroutine
from typing import Any

import pytest

import probation

from .conftest import group

httpx = pytest.importorskip("httpx")
uvloop = pytest.importorskip("uvloop")

LOOP: Any = None


def run_on_uvloop(main: Callable[[], Coroutine[Any, Any, Any]]) -> Any:
    with asyncio.Runner(loop_factory=uvloop.new_event_loop) as runner:
        return runner.run(main())


def test_calls_on_uvloop_are_compared(start: Any, server: Any) -> None:
    async def old(client: Any, n: int) -> Any:
        answer = await client.post("/charge", json={"n": n})
        return answer.json()["path"], await asyncio.to_thread(str, n)

    @probation.trial(old=old)
    async def new(client: Any, n: int) -> Any:
        await asyncio.sleep(0)
        path = (await client.post("/charge", json={"n": n})).json()["path"]
        return path, await asyncio.create_task(asyncio.to_thread(str, n))

    async def main() -> list[Any]:
        async with httpx.AsyncClient(base_url=server.url) as client:
            return list(await asyncio.gather(*(new(client, n) for n in range(10))))

    run = start(packages=["tests"])
    assert run_on_uvloop(main) == [("/charge", str(n)) for n in range(10)]
    run.drain()
    assert run.stats["matched"] == 10
    assert len(server.seen) == 10  # the shadow runs sent nothing


@pytest.mark.parametrize(
    ("hidden", "reason"),
    [(False, "reaches LOOP, which uses uvloop"), (True, "call into another event loop")],
)
def test_a_shadow_run_leaves_the_live_loop_alone(
    start: Any, monkeypatch: pytest.MonkeyPatch, hidden: bool, reason: str
) -> None:
    """The application stores its loop at startup, when the trial is already running.

    libuv aborts the process if the thread filter refuses to let it wake a loop up.
    """
    done: list[int] = []

    def old(n: int) -> int:
        return n

    @probation.trial(old=old)
    def new(n: int) -> int:
        loop = LOOP
        while isinstance(loop, list):
            (loop,) = loop
        if loop is not None:
            loop.call_soon_threadsafe(done.append, n)
        return n

    run = start(packages=["tests"])

    async def main() -> None:
        loop = asyncio.get_running_loop()
        # Six lists deep is more than the check of live objects looks at.
        monkeypatch.setitem(globals(), "LOOP", [[[[[[loop]]]]]] if hidden else loop)
        new(1)
        await asyncio.to_thread(run.drain)
        await asyncio.sleep(0.05)

    run_on_uvloop(main)
    assert done == []
    assert reason in group(run, "new").held
