from __future__ import annotations

import datetime as dt
import hashlib
from dataclasses import dataclass
from decimal import Decimal

import pytest

from probation.compare import compare
from probation.errors import Incomparable


@dataclass
class Invoice:
    total: Decimal
    lines: list


class Money(Decimal):
    pass


def kinds(a: object, b: object) -> list[str]:
    return [d.kind for d in compare(a, b)]


@pytest.mark.parametrize(
    ("a", "b"),
    [
        (float("nan"), float("nan")),
        ({"a": 1, "b": 2}, {"b": 2, "a": 1}),
        ({1, 2}, {2, 1}),
        (Invoice(Decimal("1.0"), [1]), Invoice(Decimal("1.0"), [1])),
        (ValueError("x"), ValueError("x")),
        (Money("1"), Money("1")),
    ],
)
def test_same(a: object, b: object) -> None:
    assert compare(a, b) == []


@pytest.mark.parametrize(
    ("a", "b", "kind"),
    [
        (1, 1.0, "type"),
        (1, True, "type"),
        (0.0, -0.0, "value"),
        (Decimal(1), 1, "type"),
        ([1, 2], [1], "length"),
        ((1,), [1], "type"),
        ({"a": 1}, {}, "missing"),
        ({}, {"a": 1}, "extra"),
        ({1: 0}, {True: 0}, "type"),
        ({1}, {1.0}, "type"),
        (Money("1"), Money("2"), "value"),
        (Decimal("1.0"), Decimal("1.00"), "value"),  # they print differently
        (dt.datetime(2026, 1, 1), dt.datetime(2026, 1, 1, tzinfo=dt.UTC), "value"),
    ],
)
def test_different(a: object, b: object, kind: str) -> None:
    assert kinds(a, b) == [kind]


def test_path_points_at_the_difference() -> None:
    (diff,) = compare({"rows": [Invoice(Decimal(1), [])]}, {"rows": [Invoice(Decimal(2), [])]})
    assert diff.path == (("key", "rows"), ("index", 0), ("attr", "total"))


@pytest.mark.parametrize(
    "make",
    [
        lambda: (i for i in range(3)),
        lambda: lambda: None,
        lambda: hashlib.sha256(b"x"),  # state is held in C, and it has no __eq__
        lambda: iter([1]),
    ],
)
def test_unknown_is_not_the_same(make) -> None:
    with pytest.raises(Incomparable):
        compare(make(), make())


def test_cycles_end() -> None:
    a: list = [1]
    a.append(a)
    b: list = [1]
    b.append(b)
    assert compare(a, b) == []


def test_tolerance_is_opt_in() -> None:
    assert kinds(0.1 + 0.2, 0.3) == ["value"]
    assert compare(0.1 + 0.2, 0.3, tolerance=1e-9) == []
