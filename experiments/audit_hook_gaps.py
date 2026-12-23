"""What does `sys.addaudithook` miss?

For each way of writing to the outside world over something that is *already
open*, this records which audit events fire, and whether a per-thread seccomp
filter (Linux only) stops it.

    python experiments/audit_hook_gaps.py
    DATABASE_URL=postgresql://... python experiments/audit_hook_gaps.py
"""

from __future__ import annotations

import asyncio
import os
import socket
import sqlite3
import sys
import tempfile
import threading
from collections.abc import Callable

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

seen: list[str] = []
peers: list[socket.socket] = []
watching = threading.local()


def hook(event: str, args: tuple[object, ...]) -> None:
    if getattr(watching, "on", False) and not event.startswith(("object.", "sys._getframe")):
        seen.append(event)


sys.addaudithook(hook)


def events_during(fn: Callable[[], object]) -> list[str]:
    seen.clear()
    watching.on = True
    try:
        fn()
    finally:
        watching.on = False
    return sorted(set(seen))


def blocked_by_kernel(fn: Callable[[], object]) -> str:
    try:
        from probation.effects import kernel
    except ImportError:
        return "n/a"
    if not kernel.available():
        return "n/a"
    outcome: list[str] = []

    def body() -> None:
        kernel.lock_current_thread()
        try:
            fn()
            outcome.append("NOT blocked")
        except BaseException as exc:
            outcome.append(f"blocked ({type(exc).__name__})")

    thread = threading.Thread(target=body, daemon=True)
    thread.start()
    thread.join(3)
    return outcome[0] if outcome else "blocked (caller hangs)"


def cases() -> list[tuple[str, Callable[[], object]]]:
    a, b = socket.socketpair()
    c, d = socket.socketpair()
    peers.extend([b, d])  # keep the other ends open
    file = open(tempfile.mktemp(), "w", buffering=1)  # noqa: SIM115
    lite = sqlite3.connect(tempfile.mktemp(), check_same_thread=False, isolation_level=None)
    lite.execute("create table t (x)")
    udp = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    out: list[tuple[str, Callable[[], object]]] = [
        ("socket.connect (new connection)", lambda: _refused_connect()),
        ("open(path, 'w')", lambda: open(tempfile.mktemp(), "w").close()),
        ("socket.sendto", lambda: udp.sendto(b"x", ("127.0.0.1", 9))),
        ("socket.send on an open socket", lambda: a.send(b"x")),
        ("socket.sendall on an open socket", lambda: a.sendall(b"x")),
    ]
    if hasattr(os, "writev"):
        out.append(("os.write to an open socket", lambda: os.write(c.fileno(), b"x")))
    out.append(("write to an open file", lambda: file.write("x\n")))
    out.append(("sqlite3 INSERT, open connection", lambda: lite.execute("insert into t values(1)")))
    url = os.environ.get("DATABASE_URL")
    if url:
        import psycopg

        pg = psycopg.connect(url, autocommit=True)
        pg.execute("create temp table t (x int)")
        name = f"psycopg INSERT, open connection ({psycopg.pq.__impl__})"
        out.append((name, lambda: pg.execute("insert into t values (1)")))
    return out


def _refused_connect() -> None:
    with socket.socket() as s:
        s.settimeout(0.2)
        try:
            s.connect(("127.0.0.1", 9))
        except (ConnectionRefusedError, TimeoutError):
            pass


def asyncio_case() -> list[str]:
    async def run() -> list[str]:
        server = await asyncio.start_server(lambda r, w: None, "127.0.0.1", 0)
        port = server.sockets[0].getsockname()[1]
        _reader, writer = await asyncio.open_connection("127.0.0.1", port)
        found = events_during(lambda: writer.write(b"x"))
        writer.close()
        server.close()
        return found

    return asyncio.run(run())


if __name__ == "__main__":
    print(f"python {sys.version.split()[0]} on {sys.platform}\n")
    print(f"{'action':<48}{'audit events':<34}seccomp thread filter")
    for name, action in cases():
        events = ", ".join(events_during(action)) or "NONE"
        print(f"{name:<48}{events:<34}{blocked_by_kernel(action)}")
    print(
        f"{'asyncio StreamWriter.write, open connection':<48}{', '.join(asyncio_case()) or 'NONE'}"
    )
    sys.stdout.flush()
    os._exit(0)  # a hung libpq call would otherwise hold up interpreter shutdown
