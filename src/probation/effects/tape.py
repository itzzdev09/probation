"""The tape: external calls the served version made, and their answers.

Recording appends an `Entry` per call. Replaying hands the answers back through a
`Replay` cursor, so one tape can be replayed several times. Matching rules:

* Writes must come in the same order, with equal arguments.
* A read may move relative to other reads, but not across a write. That is what
  `epoch` (the number of writes so far) enforces.
* Ambient values (clock, random) are queued per origin, because dropped log calls
  read the clock too and must not shift what application code sees.
"""

from __future__ import annotations

import threading
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from ..compare import Diff, compare
from ..errors import EffectMismatch, Incomparable, UncontrolledEffect


@dataclass(slots=True)
class Entry:
    kind: str  # "httpx", "postgres"
    label: str  # safe to store: contains no values
    detail: Any  # compared strictly; may contain values
    write: bool
    epoch: int
    response: Any = None
    error: BaseException | None = None
    done: bool = False


@dataclass(frozen=True, slots=True)
class EffectDiff:
    """How the other version's external calls differ from the recorded ones."""

    kind: str  # "extra", "missing", "different"
    label: str
    expected: str | None = None
    diffs: tuple[Diff, ...] = ()


@dataclass(slots=True)
class Ambient:
    name: str
    args: Any
    value: Any


@dataclass(slots=True)
class Tape:
    started_ns: int
    entries: list[Entry] = field(default_factory=list)
    ambient: dict[tuple[str, str], list[Ambient]] = field(default_factory=dict)
    uncontrolled: list[str] = field(default_factory=list)
    spoiled: str | None = None  # why this one recording can't be used
    pending: int = 0  # background threads still running
    writes: int = 0
    closed: bool = False
    on_late: Callable[[str], None] | None = None
    loop: Any = None  # the event loop the call runs on
    notes: dict[Any, Any] = field(default_factory=dict)  # adapter-private data
    lock: threading.Lock = field(default_factory=threading.Lock)

    def begin(self, kind: str, label: str, detail: Any, *, write: bool) -> Entry:
        with self.lock:
            entry = Entry(kind, label, detail, write, self.writes)
            if write:
                self.writes += 1
            self.entries.append(entry)
            late = self.closed
        if late:
            self.late(f"{kind} call")
        return entry

    def spoil(self, why: str) -> None:
        if self.spoiled is None:
            self.spoiled = why

    def note_uncontrolled(self, what: str) -> None:
        with self.lock:
            late = self.closed
            if len(self.uncontrolled) < 10:
                self.uncontrolled.append(what)
        if late:
            self.late(what)

    def late(self, what: str) -> None:
        """An effect after the call returned: the tape can't be trusted."""
        if self.on_late is not None:
            self.on_late(f"{what} after the function returned")

    def keep(self, family: str, origin: str, name: str, args: Any, value: Any) -> None:
        with self.lock:
            if not self.closed:
                self.ambient.setdefault((family, origin), []).append(Ambient(name, args, value))

    def close(self) -> str | None:
        """Stop recording. Returns why the tape is unusable, or None."""
        with self.lock:
            self.closed = True
            if self.uncontrolled:
                return self.uncontrolled[0]
            if self.spoiled:
                return self.spoiled
            if self.pending:
                return "a background thread was still running when the function returned"
            for entry in self.entries:
                if not entry.done:
                    return f"an {entry.kind} call was still running when the function returned"
        return None


class Replay:
    """A cursor over a tape for one shadow run."""

    def __init__(self, tape: Tape) -> None:
        self.tape = tape
        self.used: set[int] = set()
        self.epoch = 0
        self.positions: dict[tuple[str, str], int] = {}
        self.clock_offset_ns = 0
        self.notes: dict[Any, Any] = {}
        self.lock = threading.Lock()
        self.blocked: str | None = None
        self.mismatch: EffectDiff | None = None

    # -- external calls ------------------------------------------------------------

    def take(self, kind: str, label: str, detail: Any, *, write: bool) -> Entry:
        """Return the recorded entry for this call, or stop the shadow run."""
        with self.lock:
            entry = self._take(kind, label, detail, write)
            if entry is not None:
                return entry
        raise EffectMismatch(label)

    def _take(self, kind: str, label: str, detail: Any, write: bool) -> Entry | None:
        candidates = [
            (i, e)
            for i, e in enumerate(self.tape.entries)
            if i not in self.used and e.write is write and e.epoch == self.epoch
        ]
        if write:
            candidates = candidates[:1]
        for i, entry in candidates:
            if entry.kind == kind and not self._differs(entry, detail):
                self.used.add(i)
                if write:
                    self.epoch += 1
                return entry
        # Explain the difference against the closest recorded call.
        same = next((e for _, e in candidates if e.kind == kind and e.label == label), None)
        if same is not None:
            self.fail(EffectDiff("different", label, same.label, tuple(self._diffs(same, detail))))
        elif write and candidates:
            self.fail(EffectDiff("different", label, candidates[0][1].label))
        else:
            self.fail(EffectDiff("extra", label))
        return None

    def _differs(self, entry: Entry, detail: Any) -> bool:
        return bool(self._diffs(entry, detail))

    def _diffs(self, entry: Entry, detail: Any) -> list[Diff]:
        try:
            return compare(entry.detail, detail)
        except Incomparable as exc:
            self.blocked = f"{entry.kind} call: {exc}"
            raise UncontrolledEffect(self.blocked) from None

    def fail(self, diff: EffectDiff) -> None:
        if self.mismatch is None:
            self.mismatch = diff

    def finish(self) -> EffectDiff | None:
        """After the run: the first difference, including calls never made."""
        if self.mismatch is None:
            for i, entry in enumerate(self.tape.entries):
                if i not in self.used:
                    self.mismatch = EffectDiff("missing", entry.label)
                    break
        return self.mismatch

    def block(self, what: str) -> None:
        if self.blocked is None:
            self.blocked = what

    # -- ambient values ------------------------------------------------------------

    def next_ambient(self, family: str, origin: str) -> Ambient | None:
        with self.lock:
            queue = self.tape.ambient.get((family, origin), [])
            position = self.positions.get((family, origin), 0)
            if position >= len(queue):
                return None
            self.positions[(family, origin)] = position + 1
            return queue[position]

    def last_ambient(self, family: str, origin: str) -> Ambient | None:
        queue = self.tape.ambient.get((family, origin))
        return queue[-1] if queue else None
