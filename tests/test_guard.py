"""Default deny: whatever no adapter controls is refused, and the reason is reported."""

from __future__ import annotations

import asyncio
import logging
import os
import queue
import socket
import sqlite3
import subprocess
import sys
import threading
import urllib.request
import weakref
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import pytest

import probation
from probation.effects import kernel

from .conftest import group


@pytest.fixture
def wire() -> Iterator[tuple[socket.socket, socket.socket]]:
    """Both ends of a connection that was open before probation started."""
    ours, theirs = socket.socketpair()
    theirs.settimeout(0.2)
    yield ours, theirs
    ours.close()
    theirs.close()


def nothing_arrived(theirs: socket.socket) -> bool:
    try:
        return theirs.recv(1) == b"never"
    except TimeoutError:
        return True


def shadow(start: Any, effect: Callable[[], Any]) -> Any:
    """Serve a harmless old version while a new one performs `effect` in shadow."""

    def old() -> int:
        return 1

    @probation.trial(old=old)
    def new() -> int:
        effect()
        return 1

    run = start(packages=["tests"])
    assert new() == 1
    run.drain()
    row = group(run, "new").row
    assert row.matched == 0
    assert row.inconclusive == 1 or row.held
    assert new() == 1  # and it keeps working
    return row


@pytest.mark.parametrize("method", ["send", "sendall", "makefile"])
def test_open_sockets(start: Any, wire: Any, method: str) -> None:
    ours, theirs = wire

    def effect() -> None:
        if method == "makefile":
            with ours.makefile("wb") as file:
                file.write(b"x")
        else:
            getattr(ours, method)(b"x")

    row = shadow(start, effect)
    assert "socket" in row.held
    assert nothing_arrived(theirs)


def test_open_asyncio_stream(start: Any) -> None:
    received: list[bytes] = []

    async def main() -> Any:
        async def serve(reader: Any, writer: Any) -> None:
            received.append(await reader.read(10))
            writer.close()

        server = await asyncio.start_server(serve, "127.0.0.1", 0)
        port = server.sockets[0].getsockname()[1]
        _, writer = await asyncio.open_connection("127.0.0.1", port)

        async def old() -> int:
            return 1

        @probation.trial(old=old)
        async def new() -> int:
            writer.write(b"x")
            return 1

        run = start(packages=["tests"])
        assert await new() == 1
        await asyncio.to_thread(run.drain)
        row = group(run, "new").row
        writer.close()
        await asyncio.sleep(0.1)
        server.close()
        return row

    row = asyncio.run(main())
    assert row.matched == 0
    assert row.held
    assert received == [b""]


def test_open_files_are_refused_before_any_shadow_run(start: Any, tmp_path: Path) -> None:
    with open(tmp_path / "log.txt", "w") as file:
        row = shadow(start, lambda: file.write("x"))
        assert "file, which is an open file" in row.held
    assert (tmp_path / "log.txt").read_text() == ""


def test_open_databases_are_refused_before_any_shadow_run(start: Any, tmp_path: Path) -> None:
    db = sqlite3.connect(tmp_path / "x.db", check_same_thread=False)
    db.execute("CREATE TABLE t (n)")
    row = shadow(start, lambda: db.execute("INSERT INTO t VALUES (1)"))
    assert "sqlite3" in row.held
    assert db.execute("SELECT count(*) FROM t").fetchone() == (0,)
    db.close()


EFFECTS: dict[str, Callable[[Path], Any]] = {
    "new file": lambda p: (p / "out").write_text("x"),
    "delete": lambda p: (p / "keep").unlink(),
    "rename": lambda p: (p / "keep").rename(p / "moved"),
    "mkdir": lambda p: (p / "dir").mkdir(),
    "process": lambda p: subprocess.run([sys.executable, "-c", f"open(r'{p / 'out'}', 'w')"]),
    "shell": lambda p: os.system(f'echo x > "{p / "out"}"'),
    "connect": lambda p: socket.create_connection(("127.0.0.1", 9), timeout=1),
    "urllib": lambda p: urllib.request.urlopen("http://127.0.0.1:9/", timeout=1),
    "sqlite": lambda p: sqlite3.connect(p / "new.db"),
    "environment": lambda p: os.environ.__setitem__("PROBATION_TEST", "x"),
}


@pytest.mark.parametrize("name", EFFECTS)
def test_new_effects(start: Any, tmp_path: Path, name: str) -> None:
    place = tmp_path / "place"
    place.mkdir()
    (place / "keep").write_text("kept")
    row = shadow(start, lambda: EFFECTS[name](place))
    assert "uncontrolled effect" in row.held
    assert [p.name for p in place.iterdir()] == ["keep"]
    assert "PROBATION_TEST" not in os.environ


def test_uncontrolled_effect_in_the_served_version(start: Any, tmp_path: Path) -> None:
    def old() -> None:
        (tmp_path / "out").open("a").write("x")

    @probation.trial(old=old)
    def new() -> None:
        (tmp_path / "out").open("a").write("x")

    run = start(packages=["tests"])
    new()
    new()
    run.drain()
    row = group(run, "new").row
    assert (row.matched, row.inconclusive) == (0, 1)  # the second call wasn't even sampled
    assert row.held == "uncontrolled effect in the served version: open a file for writing"
    assert (tmp_path / "out").read_text() == "xx"


def test_shared_queue_is_refused_and_a_private_one_works(start: Any) -> None:
    shared: queue.Queue[int] = queue.Queue()
    row = shadow(start, lambda: shared.put(1))
    assert "put on a shared queue" in row.held
    assert shared.empty()
    probation.stop()

    def old() -> int:
        return 3

    @probation.trial(old=old)
    def new() -> int:
        mine: queue.Queue[int] = queue.Queue()
        mine.put(3)
        return mine.get()

    run = start(packages=["tests"])
    new()
    run.drain()
    assert group(run, "new").row.matched == 1


def test_calling_into_a_live_event_loop(start: Any) -> None:
    called: list[int] = []

    async def main() -> Any:
        loop = asyncio.get_running_loop()

        def old() -> int:
            return 1

        @probation.trial(old=old)
        def new() -> int:
            loop.call_soon_threadsafe(called.append, 1)
            return 1

        run = start(packages=["tests"])
        new()
        await asyncio.to_thread(run.drain)
        await asyncio.sleep(0.05)
        return group(run, "new").row

    row = asyncio.run(main())
    assert "another event loop" in row.held
    assert called == []


INHERIT = """
import sys
import threading
from concurrent.futures import ThreadPoolExecutor
import probation
from probation.context import ACTIVE, BYPASS

def old(n):
    return pool.submit(int, n).result()

@probation.trial(old=old)
def new(n):
    return pool.submit(int, n).result() + 0

def look():
    seen.append((ACTIVE.get(), BYPASS.get()))

seen, pool = [], ThreadPoolExecutor(1)
run = probation.start(sys.argv[1], packages=["__main__"])
thread = threading.Thread(target=look)
thread.start()
thread.join()
new(1)  # creates the thread of the pool
pool.submit(look).result()
assert seen == [(None, False), (None, False)], seen
"""


@pytest.mark.skipif(sys.version_info < (3, 14), reason="new in 3.14")
def test_threads_that_inherit_a_context(tmp_path: Path) -> None:
    """With this option, a thread starts with a copy of the context it was started in."""
    main, store = tmp_path / "main.py", tmp_path / "state.db"
    main.write_text(INHERIT, encoding="utf-8")
    option = ("-X", "thread_inherit_context=1")
    subprocess.run([sys.executable, *option, str(main), str(store)], check=True, timeout=60)


def test_shadow_runs_are_silent(start: Any, capfd: Any, caplog: Any) -> None:
    def old() -> int:
        logging.getLogger("app").warning("served")
        print("served")
        return 1

    @probation.trial(old=old)
    def new() -> int:
        logging.getLogger("app").warning("served")
        print("served")

        def fail() -> None:
            raise ValueError("in a thread")

        thread = threading.Thread(target=fail)
        thread.start()
        thread.join()
        return 1

    run = start(packages=["tests"])
    new()
    run.drain()
    assert group(run, "new").row.matched == 1
    out, err = capfd.readouterr()
    assert out == "served\n"
    assert "in a thread" not in err
    assert [r.message for r in caplog.records] == ["served"]


@pytest.mark.skipif(not kernel.available(), reason="needs Linux")
def test_kernel_layer_stops_what_python_cannot_see(start: Any, wire: Any) -> None:
    ours, theirs = wire
    hidden = weakref.ref(ours)  # none of the checks above the kernel look in here
    outcome: list[Any] = []

    def effect() -> None:
        try:
            # The method below the patched one, as a C library would call it.
            outcome.append(type(hidden()).__base__.send(hidden(), b"x"))
        except OSError as exc:
            outcome.append(type(exc))

    def old() -> int:
        return 1

    @probation.trial(old=old)
    def new() -> int:
        effect()
        return 1

    run = start(packages=["tests"])
    new()
    run.drain()
    assert run.worker.locked
    assert outcome == [PermissionError]
    assert nothing_arrived(theirs)
