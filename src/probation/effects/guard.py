"""Default deny: stop shadow code from reaching anything without an adapter.

While a call is being recorded, an uncontrolled effect is allowed (it is the served
version's own work) but the tape is marked unusable. While a tape is being replayed,
the effect is refused.

Audit hooks only see new connections and newly opened files. Writes on a socket that
is already open raise no event, so the socket, transport and queue methods are
wrapped as well. `experiments/audit_hook_gaps.py` shows what each layer catches, and
`kernel.py` is the backstop underneath.
"""

from __future__ import annotations

import asyncio
import builtins
import concurrent.futures
import concurrent.futures.thread
import contextlib
import contextvars
import functools
import importlib
import logging
import os
import queue
import socket
import ssl
import sys
import threading
from collections.abc import Callable
from typing import Any

from ..context import ACTIVE, BYPASS, Frame, Mode, bypass, effect_frame
from ..errors import UncontrolledEffect
from .patching import Patcher

_WATCHED = frozenset(
    {
        "socket.connect", "socket.bind", "socket.sendto", "socket.sendmsg", "socket.getaddrinfo",
        "subprocess.Popen", "os.system", "os.exec", "os.posix_spawn", "os.spawn", "os.fork",
        "os.forkpty", "os.kill", "os.killpg", "os.startfile", "os.putenv", "os.unsetenv",
        "os.remove", "os.rename", "os.rmdir", "os.mkdir", "os.link", "os.symlink", "os.truncate",
        "os.chmod", "os.chown", "os.utime", "os.chdir", "os.setxattr", "os.removexattr",
        "shutil.copyfile", "shutil.move", "shutil.rmtree", "shutil.make_archive",
        "smtplib.connect", "smtplib.send", "ftplib.connect", "ftplib.sendcmd", "imaplib.open",
        "imaplib.send", "poplib.connect", "nntplib.connect", "telnetlib.Telnet.open",
        "urllib.Request", "http.client.connect", "http.client.send", "sqlite3.connect",
        "webbrowser.open", "winreg.SetValue", "winreg.CreateKey", "winreg.DeleteKey",
        "signal.pthread_kill", "syslog.syslog", "ctypes.dlopen", "_winapi.CreateProcess",
        "_thread.start_new_thread", "_thread.start_joinable_thread",
    }
)  # fmt: skip
_WRITE_FLAGS = os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_TRUNC | os.O_APPEND

_enabled = False
_hook_added = False


def check(what: str) -> None:
    """Refuse `what` in a shadow run, or mark the recording as unusable."""
    frame = effect_frame()
    if frame is None:
        return
    if frame.mode is Mode.REPLAY:
        refuse(frame, what)
    assert frame.tape is not None
    frame.tape.note_uncontrolled(what)


def refuse(frame: Frame, what: str) -> None:
    if frame.replay is not None:
        frame.replay.block(what)
    raise UncontrolledEffect(what)


def _audit(event: str, args: tuple[Any, ...]) -> None:
    if not _enabled:
        return
    if event == "open":
        if effect_frame() is None:
            return
        path, mode, flags = args
        writes = (isinstance(mode, str) and any(c in mode for c in "wax+")) or (
            isinstance(flags, int) and flags & _WRITE_FLAGS
        )
        if writes:
            if "__pycache__" in str(path):
                # An import inside shadow code. importlib ignores this error.
                raise PermissionError("shadow code can't write bytecode")
            check("open a file for writing")
    elif event in _WATCHED:
        check(event)


def _guarded(real: Callable[..., Any], what: str) -> Callable[..., Any]:
    active, is_bypassed, live = ACTIVE.get, BYPASS.get, Mode.LIVE

    @functools.wraps(real)
    def wrapper(*args: Any, **kwargs: Any) -> Any:
        frame = active()
        if frame is not None and frame.mode is not live and not is_bypassed():
            check(what)
        return real(*args, **kwargs)

    return wrapper


def guard_methods(patcher: Patcher, owner: Any, what: str, names: tuple[str, ...]) -> None:
    for name in names:
        real = getattr(owner, name, None)
        if real is not None:
            patcher.set(owner, name, _guarded(real, f"{what}.{name}"))


_SOCKET_IO = (
    "send", "sendall", "sendto", "sendmsg", "sendfile", "connect", "connect_ex", "bind",
    "listen", "accept", "recv", "recv_into", "recvfrom", "recvfrom_into", "recvmsg",
    "shutdown", "close", "detach",
)  # fmt: skip


def _patch_io(patcher: Patcher) -> None:
    guard_methods(patcher, socket.socket, "socket", _SOCKET_IO)
    guard_methods(
        patcher, ssl.SSLSocket, "ssl", ("send", "sendall", "write", "read", "recv", "recv_into")
    )
    guard_methods(patcher, os, "os", ("write", "writev", "pwrite", "pwritev", "sendfile"))

    from asyncio import base_events, selector_events, sslproto

    transports: list[tuple[Any, tuple[str, ...]]] = [
        (getattr(selector_events, "_SelectorSocketTransport", None), ("write", "writelines")),
        (getattr(selector_events, "_SelectorDatagramTransport", None), ("sendto",)),
        (getattr(sslproto, "_SSLProtocolTransport", None), ("write", "writelines", "close")),
        (asyncio.StreamWriter, ("write", "writelines", "write_eof", "close")),
    ]
    if sys.platform == "win32":
        from asyncio import proactor_events

        transports += [
            (getattr(proactor_events, name, None), ("write", "writelines", "sendto"))
            for name in ("_ProactorBaseWritePipeTransport", "_ProactorDatagramTransport")
        ]
    for owner, names in transports:
        if owner is not None:
            guard_methods(patcher, owner, "transport", names)
    loops: list[Any] = [base_events.BaseEventLoop]
    with contextlib.suppress(ImportError):
        # Written in C. If the thread filter keeps it from waking up, it aborts the process.
        loops.append(importlib.import_module("uvloop").Loop)
    for owner in loops:
        names = (
            "create_connection", "create_datagram_endpoint", "create_server", "subprocess_exec",
            "subprocess_shell",
        )  # fmt: skip
        guard_methods(patcher, owner, "event loop", names)
        _patch_wake_up(patcher, owner)


def _patch_wake_up(patcher: Patcher, owner: Any) -> None:
    real = owner.call_soon_threadsafe

    def call_soon_threadsafe(self: Any, callback: Any, *args: Any, context: Any = None) -> Any:
        frame = effect_frame()
        if frame is None:
            return real(self, callback, *args, context=context)
        own = asyncio._get_running_loop() is self or getattr(self, "probation_shadow", False)
        if not own and not (frame.tape is not None and frame.tape.loop is self):
            check("call into another event loop")
        # The loop wakes itself through a socket. The callback must still be recorded, so
        # its context is copied before the bypass starts.
        context = contextvars.copy_context() if context is None else context
        with bypass():
            return real(self, callback, *args, context=context)

    patcher.set(owner, "call_soon_threadsafe", call_soon_threadsafe)


# -- queues: a shared queue hands work to someone who will really do it ------------


def _patch_queues(patcher: Patcher) -> None:
    for owner, methods in (
        (queue.Queue, ("put", "get")),
        (asyncio.Queue, ("put", "put_nowait", "get", "get_nowait")),
    ):
        for method in methods:
            _patch_queue(patcher, owner, method)
        mark_private(patcher, owner)


def mark_private(patcher: Patcher, owner: Any) -> None:
    """Remember which objects were made during the call: only those are safe to use."""
    real_init = owner.__init__

    @functools.wraps(real_init)
    def init(self: Any, *args: Any, **kwargs: Any) -> None:
        frame = effect_frame()
        if frame is not None:
            self._probation_frame = frame
        real_init(self, *args, **kwargs)

    patcher.set(owner, "__init__", init)


def is_private(value: Any, frame: Frame) -> bool:
    return getattr(value, "_probation_frame", None) is frame


def _patch_queue(patcher: Patcher, owner: Any, method: str) -> None:
    real = getattr(owner, method)
    what = f"{method.removesuffix('_nowait')} on a shared queue"

    @functools.wraps(real)
    def guarded(self: Any, *args: Any, **kwargs: Any) -> Any:
        frame = effect_frame()
        if frame is not None and not is_private(self, frame):
            check(what)
        return real(self, *args, **kwargs)

    patcher.set(owner, method, guarded)


# -- threads: carry the version across ---------------------------------------------


def _patch_threads(patcher: Patcher) -> None:
    pool = concurrent.futures.ThreadPoolExecutor
    real_submit = pool.submit
    real_start = threading.Thread.start
    pool_worker = getattr(concurrent.futures.thread, "_worker", None)

    def submit(self: Any, fn: Any, /, *args: Any, **kwargs: Any) -> Any:
        frame = ACTIVE.get()
        if frame is None:
            return real_submit(self, fn, *args, **kwargs)
        if frame.mode is Mode.REPLAY and not BYPASS.get():
            return _run_inline(fn, args, kwargs)
        return real_submit(self, _carry(frame, fn), *args, **kwargs)

    def start(self: threading.Thread) -> None:
        frame = ACTIVE.get()
        if frame is None:
            return real_start(self)
        if getattr(self, "_target", None) is pool_worker or BYPASS.get():
            # Pool threads outlive the call that happens to create them; `submit` handles them.
            # A thread may inherit the context it is started in, so that has no trace of us.
            context = contextvars.copy_context()
            context.run(ACTIVE.set, None)
            context.run(BYPASS.set, False)
            return context.run(real_start, self)
        self.run = _carry(frame, self.run)  # type: ignore[method-assign]
        if frame.mode is Mode.REPLAY:
            self.run = _silent(self.run)  # type: ignore[method-assign]
            self.daemon = True
        with bypass():
            return real_start(self)

    patcher.set(pool, "submit", submit)
    patcher.set(threading.Thread, "start", start)
    guard_methods(patcher, concurrent.futures.ProcessPoolExecutor, "process pool", ("submit",))


def _carry(frame: Frame, fn: Callable[..., Any]) -> Callable[..., Any]:
    """Run `fn` in another thread as part of `frame`."""
    tape = frame.tape if frame.mode is Mode.RECORD else None
    if tape is not None:
        with tape.lock:
            tape.pending += 1

    def run(*args: Any, **kwargs: Any) -> Any:
        token = ACTIVE.set(frame)
        skip = BYPASS.set(False)
        try:
            return fn(*args, **kwargs)
        finally:
            BYPASS.reset(skip)
            ACTIVE.reset(token)
            if tape is not None:
                with tape.lock:
                    tape.pending -= 1

    return run


def _silent(run: Callable[[], None]) -> Callable[[], None]:
    """A shadow thread that fails must not print a traceback into the live log."""

    def quietly() -> None:
        with contextlib.suppress(BaseException):  # an aborted run has left its reason on the tape
            run()

    return quietly


def _run_inline(fn: Any, args: Any, kwargs: Any) -> concurrent.futures.Future[Any]:
    """Shadow code must not occupy a live thread pool, so its tasks run right here."""
    future: concurrent.futures.Future[Any] = concurrent.futures.Future()
    future.set_running_or_notify_cancel()
    try:
        future.set_result(fn(*args, **kwargs))
    except Exception as exc:
        future.set_exception(exc)
    return future


# -- output ------------------------------------------------------------------------


def _patch_output(patcher: Patcher) -> None:
    """Shadow runs would duplicate every log line, so they stay silent."""
    real_enabled, real_print = logging.Logger.isEnabledFor, builtins.print

    def is_enabled(self: logging.Logger, level: int) -> bool:
        frame = ACTIVE.get()
        if frame is not None and frame.mode is Mode.REPLAY:
            return False
        return real_enabled(self, level)

    def quiet_print(*args: Any, **kwargs: Any) -> None:
        frame = ACTIVE.get()
        if frame is None or frame.mode is not Mode.REPLAY:
            real_print(*args, **kwargs)

    patcher.set(logging.Logger, "isEnabledFor", is_enabled)
    patcher.set(builtins, "print", quiet_print)


def install(patcher: Patcher) -> None:
    global _enabled, _hook_added
    if not _hook_added:
        sys.addaudithook(_audit)  # can't be removed, so it is switched off by a flag
        _hook_added = True
    _enabled = True
    _patch_io(patcher)
    _patch_queues(patcher)
    _patch_threads(patcher)
    _patch_output(patcher)


def uninstall() -> None:
    global _enabled
    _enabled = False
