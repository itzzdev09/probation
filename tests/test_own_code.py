"""Application code that runs only because probation copies, compares or prints a value."""

from __future__ import annotations

import copy
import socket
import types
from pathlib import Path
from typing import Any

import pytest

import probation
from probation.compare import compare
from probation.errors import Incomparable
from probation.snapshot import snapshot

from .conftest import group, summaries


class Declined(Exception):
    made = 0

    def __init__(self, reason: str, *, code: int) -> None:
        type(self).made += 1
        super().__init__(f"declined: {reason}")
        self.reason, self.codes = reason, [code]


class Slotted(ValueError):
    __slots__ = ("detail",)
    detail: list[int]


def test_exceptions_are_copied_without_calling_their_class() -> None:
    error = Declined("no money", code=7)
    error.add_note("seen")
    made = Declined.made
    twin = snapshot(error)
    assert Declined.made == made
    assert twin is not error
    assert (twin.args, twin.reason, twin.codes) == (("declined: no money",), "no money", [7])
    assert twin.codes is not error.codes
    assert twin.__notes__ == ["seen"]
    assert compare(error, twin) == []


def test_exceptions_keep_what_their_c_part_holds() -> None:
    missing = FileNotFoundError(2, "No such file", "a.txt")
    twin = snapshot(missing)
    assert (type(twin), twin.errno, twin.filename) == (FileNotFoundError, 2, "a.txt")
    assert snapshot(ImportError("no", name="x", path="y")).name == "x"
    assert snapshot(UnicodeDecodeError("utf-8", b"\xff", 0, 1, "bad")).reason == "bad"
    group_of = ExceptionGroup("two", [ValueError([1]), KeyError("k")])
    twins = snapshot(group_of)
    assert compare(group_of, twins) == []
    assert twins.exceptions[0] is not group_of.exceptions[0]
    slotted = Slotted("x")
    slotted.detail = [1]
    assert snapshot(slotted).detail == [1]
    assert snapshot(slotted).detail is not slotted.detail


def test_a_different_file_name_is_a_difference() -> None:
    old, new = FileNotFoundError(2, "no", "a.txt"), FileNotFoundError(2, "no", "b.txt")
    assert [d.path for d in compare(old, new)] == [(("attr", "filename"),)]


def test_an_error_about_another_file_is_a_difference(start: Any, tmp_path: Path) -> None:
    def old(folder: Path) -> str:
        return (folder / "settings.json").read_text()

    @probation.trial(old=old)
    def load(folder: Path) -> str:
        return (folder / "setting.json").read_text()

    run = start()
    with pytest.raises(FileNotFoundError):
        load(tmp_path)
    run.drain()
    assert summaries(run) == ["error: builtins.FileNotFoundError with different details"]


def test_an_exception_whose_init_changed_can_be_on_trial(start: Any) -> None:
    """Copying it with `copy.deepcopy` would call `__init__`, which copies it, and so on."""

    def old(self: Any, reason: str) -> None:
        Exception.__init__(self, f"declined: {reason}")
        self.reason = reason

    class Refused(Exception):
        @probation.trial(old=old)
        def __init__(self, reason: str) -> None:
            super().__init__(f"Sorry, declined: {reason}" if reason else "declined: ")
            self.reason = reason

    run = start()
    for reason in ("no money", "", "stolen"):
        with pytest.raises(Refused, match=r"^declined"):
            raise Refused(reason)
    assert run.drain(timeout=5)
    row = group(run, "__init__").row
    assert (row.matched, row.mismatched) == (1, 2)
    assert run.stats["internal errors"] == 0


def test_copying_has_no_side_effects(start: Any) -> None:
    """A copy hook that calls home. The user's request made this call zero times."""
    here, there = socket.socketpair()
    there.setblocking(False)

    class Chatty:
        def __deepcopy__(self, memo: Any) -> Chatty:
            here.sendall(b"copied")
            return self

    @probation.trial(old=lambda x: 1)
    def f(x: Any) -> int:
        return 2 - 1

    run = start()
    assert f(Chatty()) == 1
    run.drain()
    with pytest.raises(BlockingIOError):
        there.recv(10)
    row = group(run, "f").row
    assert (row.matched, row.mismatched, row.inconclusive) == (0, 0, 1)
    (reason,) = run.store.inconclusive(row.id)
    assert "side effect" in reason
    here.close()
    there.close()


def test_comparing_does_not_count_as_traffic(start: Any) -> None:
    """`__eq__` and `__hash__` on trial are called by probation itself, over and over."""

    def old_eq(self: Any, other: object) -> bool:
        return isinstance(other, Key) and self.name == other.name

    def old_hash(self: Any) -> int:
        return hash(self.name)

    class Key:
        def __init__(self, name: str) -> None:
            self.name = name

        @probation.trial(old=old_eq)
        def __eq__(self, other: object) -> bool:
            return isinstance(other, Key) and other.name == self.name

        @probation.trial(old=old_hash)
        def __hash__(self) -> int:
            return hash((self.name,)[0])

    @probation.trial(old=lambda found: set(found))
    def unique(found: list[Any]) -> set[Any]:
        return {*found}

    run = start()
    assert len(unique([Key("a"), Key("b"), Key("a")])) == 2
    assert run.drain(timeout=5)
    counted = {g.members[0].id.rpartition(".")[2]: g.row.matched for g in run.groups.values()}
    assert counted == {"__eq__": 0, "__hash__": 0, "unique": 1}


def test_an_eq_that_raises_is_inconclusive() -> None:
    class Moody(bytearray):
        def __eq__(self, other: object) -> bool:
            raise RuntimeError("not today")

        __hash__ = None  # type: ignore[assignment]

    with pytest.raises(Incomparable, match="RuntimeError"):
        compare(Moody(b"a"), Moody(b"a"))


def test_a_repr_that_raises_does_not_hide_the_difference(start: Any) -> None:
    class Shy:
        def __init__(self, n: int) -> None:
            self.n = n

        def __repr__(self) -> str:
            raise RuntimeError("no")

    @probation.trial(old=lambda n: [Shy(n)])
    def f(n: int) -> list[Shy]:
        return [Shy(n), Shy(n)]

    run = start(capture="full")
    f(1)
    run.drain()
    (cluster,) = run.store.clusters()
    assert cluster.summary == "result: one item more"
    assert "whose repr fails" in cluster.example["differences"][0]["old"]


def test_an_exception_that_knows_how_to_copy_itself_does() -> None:
    class Special(Exception):
        def __reduce__(self) -> Any:
            return (types.SimpleNamespace, ())

    assert snapshot(Special()) == copy.deepcopy(Special()) == types.SimpleNamespace()
