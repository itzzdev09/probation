from __future__ import annotations

import threading
from collections import OrderedDict, defaultdict, deque
from dataclasses import dataclass, field

import pytest

from probation.compare import compare
from probation.errors import SnapshotError
from probation.snapshot import snapshot


@dataclass
class Line:
    name: str
    prices: list[int] = field(default_factory=list)


class Slotted:
    __slots__ = ("__hidden", "x")

    def __init__(self) -> None:
        self.x = [1]
        self.__hidden = [2]


class Custom:
    def __init__(self) -> None:
        self.n = [1]

    def __deepcopy__(self, memo: dict) -> Custom:
        copy = Custom()
        copy.n = [*self.n, 99]
        return copy


@pytest.mark.parametrize(
    "value",
    [
        [1, [2, {"a": (3, [4])}]],
        {"k": {1, 2}, "d": deque([1], maxlen=3)},
        OrderedDict(a=[1]),
        defaultdict(list, a=[1]),
        Line("x", [1, 2]),
        Slotted(),
        bytearray(b"abc"),
        (1, "a", None),
    ],
)
def test_copy_is_equal(value: object) -> None:
    assert compare(value, snapshot(value)) == []


def test_changes_to_the_original_do_not_reach_the_copy() -> None:
    line = Line("x", [1])
    copy = snapshot({"line": line})
    line.prices.append(2)
    line.name = "y"
    assert copy["line"] == Line("x", [1])


def test_aliases_and_cycles_are_kept() -> None:
    shared: list = [1]
    a, b = snapshot((shared, shared))
    assert a is b
    loop: list = []
    loop.append(loop)
    copy = snapshot(loop)
    assert copy[0] is copy


def test_custom_deepcopy_is_used() -> None:
    assert snapshot([Custom()])[0].n == [1, 99]


def test_locks_are_replaced() -> None:
    class Service:
        def __init__(self) -> None:
            self.lock = threading.Lock()

    service = Service()
    with service.lock:
        assert not snapshot(service).lock.locked()


def test_sentinels_keep_their_identity() -> None:
    sentinel = object()
    assert snapshot([sentinel])[0] is sentinel


@pytest.mark.parametrize("make", [lambda: (i for i in range(3)), lambda: open(__file__)])  # noqa: SIM115
def test_uncopyable_values_are_refused(make) -> None:
    value = make()
    with pytest.raises(SnapshotError):
        snapshot([value])
    value.close()


def test_large_values_are_refused() -> None:
    with pytest.raises(SnapshotError, match="too large"):
        snapshot(list(range(100)), limit=50)
