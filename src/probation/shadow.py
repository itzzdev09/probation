"""The thread that runs shadow versions, and the event loop it uses for async ones."""

from __future__ import annotations

import asyncio
import queue
import sys
import threading
from collections.abc import Callable, Coroutine
from contextvars import Context
from time import perf_counter
from typing import Any

from .context import bypass
from .effects import kernel
from .errors import ShadowTimeout

_perf_counter = perf_counter  # the unpatched clock


class ShadowLoop(asyncio.SelectorEventLoop):
    """A private event loop. Waking itself up is the only socket write it may do."""

    probation_shadow = True

    def _write_to_self(self) -> None:
        with bypass():
            super()._write_to_self()  # type: ignore[misc]


class Worker:
    """Takes jobs from a queue and runs them, one at a time."""

    def __init__(self, jobs: queue.Queue[Any], handle: Callable[[Any, Worker], None]) -> None:
        self.jobs = jobs
        self.handle = handle
        self.deadline: float | None = None  # of the run in progress
        self.current: Any = None
        self.abandoned = False
        self.locked = False
        self.loop: ShadowLoop | None = None
        self.thread = threading.Thread(target=self._main, name="probation-shadow", daemon=True)

    def start(self) -> None:
        self.thread.start()

    def _main(self) -> None:
        self.loop = ShadowLoop()
        self.locked = kernel.lock_current_thread()
        while not self.abandoned:
            job = self.jobs.get()
            if job is None:
                break
            self.current = job
            try:
                self.handle(job, self)
            finally:
                self.current = self.deadline = None
        self.loop.close()

    def overdue(self, grace: float) -> bool:
        deadline = self.deadline
        return deadline is not None and _perf_counter() > deadline + grace

    def where(self) -> str:
        """The function the thread is stuck in."""
        frame = sys._current_frames().get(self.thread.ident or -1)
        if frame is None:
            return "unknown"
        return f"{frame.f_globals.get('__name__', '?')}.{frame.f_code.co_name}"

    def run_async(self, coroutine: Coroutine[Any, Any, Any], limit: float, context: Context) -> Any:
        assert self.loop is not None
        loop = self.loop
        task = loop.create_task(coroutine, context=context)

        async def watch() -> None:
            await asyncio.wait({task}, timeout=limit)

        try:
            loop.run_until_complete(watch())
            if not task.done():
                raise ShadowTimeout
            return task.result()
        finally:
            self._cancel_leftovers(loop)

    @staticmethod
    def _cancel_leftovers(loop: asyncio.AbstractEventLoop) -> None:
        left = asyncio.all_tasks(loop)
        for task in left:
            task.cancel()
        if left:

            async def drain() -> None:
                await asyncio.wait(left, timeout=0.1)

            loop.run_until_complete(drain())
            for task in left:
                if task.done() and not task.cancelled():
                    task.exception()  # mark as retrieved
