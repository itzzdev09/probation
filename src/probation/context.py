"""Which version is active, and whether effects are live, recorded or replayed.

One `ContextVar` holds a `Frame`. The outermost changed function sets it; every
nested changed function and every effect adapter reads it.
"""

from __future__ import annotations

import functools
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from enum import IntEnum
from time import monotonic
from typing import TYPE_CHECKING

from .errors import ProbationError, ShadowAbort, UncontrolledEffect

if TYPE_CHECKING:
    from .effects.tape import Replay, Tape

_monotonic = monotonic

# A background thread started inside a call keeps that call's version, so that old A
# never calls new B. Threads that live on (a lazily started exporter, say) must not
# stay pinned forever, so the pin lapses this long after the call has ended.
PIN_SECONDS = 300.0


class Version(IntEnum):
    OLD = 0
    NEW = 1

    @property
    def other(self) -> Version:
        return Version.NEW if self is Version.OLD else Version.OLD


class Mode(IntEnum):
    LIVE = 0  # effects happen, nothing is recorded
    RECORD = 1  # effects happen and are recorded
    REPLAY = 2  # effects are answered from a tape and never happen


class Frame:
    """State of one outermost call to a changed function."""

    __slots__ = (
        "deadline",
        "ended_at",
        "group",
        "lines",
        "mode",
        "replay",
        "tape",
        "traced",
        "version",
    )

    def __init__(
        self,
        version: Version,
        group: str,
        mode: Mode = Mode.LIVE,
        *,
        tape: Tape | None = None,
        replay: Replay | None = None,
        traced: bool = False,
        deadline: float | None = None,
    ) -> None:
        self.version = version
        self.group = group
        self.mode = mode
        self.tape = tape
        self.replay = replay
        self.traced = traced
        self.deadline = deadline
        self.lines: set[tuple[str, int, int]] | None = set() if traced else None
        self.ended_at: float | None = None

    def end(self) -> None:
        self.ended_at = _monotonic()

    def lapsed(self) -> bool:
        return self.ended_at is not None and _monotonic() - self.ended_at > PIN_SECONDS


ACTIVE: ContextVar[Frame | None] = ContextVar("probation_active", default=None)

# Set while an adapter performs the real call, so that the guard doesn't report the
# adapter's own network traffic as uncontrolled.
BYPASS: ContextVar[bool] = ContextVar("probation_bypass", default=False)

STICKY: ContextVar[str | None] = ContextVar("probation_sticky", default=None)


def effect_frame() -> Frame | None:
    """The current frame if effects must be recorded or replayed, else None."""
    frame = ACTIVE.get()
    if frame is None or frame.mode is Mode.LIVE or BYPASS.get():
        return None
    return frame


@contextmanager
def bypass() -> Iterator[None]:
    token = BYPASS.set(True)
    try:
        yield
    finally:
        BYPASS.reset(token)


@functools.cache
def _inspection() -> Frame:
    from .effects.tape import Replay, Tape  # it copies values, so it needs this module first

    return Frame(Version.OLD, "", Mode.REPLAY, replay=Replay(Tape(0)))


@contextmanager
def inspecting(error: type[ProbationError]) -> Iterator[None]:
    """For copying, comparing and printing values, which can run the application's own code.

    A `__deepcopy__` or `__eq__` that runs only because of us is not traffic: it must not
    count as evidence or start a trial of its own, so it gets the old version. And it must
    not have side effects. If it tries, we raise `error`.
    """
    token = ACTIVE.set(_inspection())
    skip = BYPASS.set(False)
    try:
        yield
    except ShadowAbort as exc:
        what = str(exc) if isinstance(exc, UncontrolledEffect) else "an external call"
        raise error(f"the value's own code has a side effect: {what}") from None
    finally:
        BYPASS.reset(skip)
        ACTIVE.reset(token)


def after_fork() -> None:
    _inspection.cache_clear()  # another thread may have held its lock


@contextmanager
def sticky(key: str) -> Iterator[None]:
    """Route every call in this block by `key`, so one user sees one version."""
    token = STICKY.set(key)
    try:
        yield
    finally:
        STICKY.reset(token)
