"""Strict structural comparison of two values.

Stricter than `==`: `1`, `1.0` and `True` differ, a naive and an aware datetime
differ, and NaN equals NaN. Dictionary order is ignored. When neither structure
nor the type's own `__eq__` can decide, `Incomparable` is raised, because "don't
know" must never look like "same".
"""

from __future__ import annotations

import enum
import math
import types
from collections import Counter, deque
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from decimal import Decimal
from typing import Any

from .context import inspecting
from .errors import Incomparable
from .snapshot import exception_fields, has_hidden_state, slot_names

MAX_DIFFS = 20
MAX_NODES = 200_000

type Step = tuple[str, Any]  # ("attr", name) | ("key", key) | ("index", i) | ("root", name)
type Path = tuple[Step, ...]


@dataclass(frozen=True, slots=True)
class Diff:
    """One place where the old and new values differ."""

    path: Path
    kind: str  # "value", "type", "length", "missing", "extra"
    old: Any
    new: Any


_views: dict[type, Callable[[Any], Any]] = {}


def register_view(kind: type, view: Callable[[Any], Any]) -> None:
    """Compare instances of `kind` by `view(instance)` instead of their attributes."""
    _views[kind] = view


def viewed(value: Any) -> Any:
    """What to compare instead of `value`, or `value` itself."""
    view = next((_views[base] for base in type(value).__mro__ if base in _views), None)
    return value if view is None else view(value)


def compare(old: Any, new: Any, path: Path = (), *, tolerance: float = 0.0) -> list[Diff]:
    """Return the differences, empty if the values are the same."""
    comparison = _Comparison(tolerance)
    try:
        with inspecting(Incomparable):
            comparison.walk(old, new, path)
    except Incomparable:
        raise
    except RecursionError:
        raise Incomparable("value is nested too deeply to compare") from None
    except Exception as exc:  # from the application's own __eq__, for example
        raise Incomparable(f"comparing the values raised {type(exc).__name__}") from exc
    return comparison.diffs


def has_equality(cls: type) -> bool:
    return getattr(cls, "__eq__", None) is not getattr(object, "__eq__", None)


def _type_name(cls: type) -> tuple[str, str]:
    return cls.__module__, cls.__qualname__


class _Comparison:
    def __init__(self, tolerance: float) -> None:
        self.tolerance = tolerance
        self.diffs: list[Diff] = []
        self.seen: set[tuple[int, int]] = set()
        self.nodes = 0

    def add(self, path: Path, kind: str, old: Any, new: Any) -> None:
        if len(self.diffs) < MAX_DIFFS:
            self.diffs.append(Diff(path, kind, old, new))

    def walk(self, old: Any, new: Any, path: Path) -> None:
        if old is new:
            return
        self.nodes += 1
        if self.nodes > MAX_NODES:
            raise Incomparable("value is too large to compare")
        cls = type(old)
        # Classes defined inside a function are different objects in each run.
        if cls is not type(new) and _type_name(cls) != _type_name(type(new)):
            self.add(path, "type", old, new)
            return
        if cls in _SIMPLE:
            if old != new:
                self.add(path, "value", old, new)
            return
        if cls is float:
            if not self.close(old, new):
                self.add(path, "value", old, new)
            return
        if cls is Decimal:
            # 1.0 == 1.00, but they print differently, and print is what customers see.
            if old.as_tuple() != new.as_tuple():
                self.add(path, "value", old, new)
            return
        pair = (id(old), id(new))
        if pair in self.seen:
            return
        self.seen.add(pair)
        view = viewed(old)
        if view is not old:
            self.walk(view, viewed(new), path)
        elif isinstance(old, enum.Enum):
            self.walk(old.name, new.name, path)
        elif isinstance(old, Mapping) and _has_builtin_shape(cls, dict):
            self.mapping(old, new, path)
            self.state(old, new, path)
        elif isinstance(old, list | tuple | deque):
            self.sequence(old, new, path)
            self.state(old, new, path)
        elif isinstance(old, set | frozenset):
            self.sets(old, new, path)
        elif isinstance(old, BaseException):
            before = len(self.diffs)
            self.walk(old.args, new.args, (*path, ("attr", "args")))
            if len(self.diffs) == before:  # otherwise most fields would repeat the difference
                a, b = exception_fields(old), exception_fields(new)
                for name in a | b:
                    self.attribute(a.get(name, _MISSING), b.get(name, _MISSING), name, path)
            self.state(old, new, path, skip=("__notes__",))
        else:
            self.object(old, new, path)

    def close(self, old: float, new: float) -> bool:
        if old == new:
            # 0.0 and -0.0 are equal but not the same.
            return math.copysign(1, old) == math.copysign(1, new)
        if math.isnan(old) or math.isnan(new):
            return math.isnan(old) and math.isnan(new)
        return self.tolerance > 0 and math.isclose(old, new, rel_tol=self.tolerance)

    def mapping(self, old: Any, new: Any, path: Path) -> None:
        for key in old:
            if key not in new:
                self.add((*path, ("key", key)), "missing", old[key], None)
            else:
                self.walk(old[key], new[key], (*path, ("key", key)))
        for key in new:
            if key not in old:
                self.add((*path, ("key", key)), "extra", None, new[key])
        if old.keys() == new.keys() and Counter(map(type, old)) != Counter(map(type, new)):
            self.add(path, "type", old, new)

    def sequence(self, old: Any, new: Any, path: Path) -> None:
        if len(old) != len(new):
            self.add(path, "length", old, new)
            return
        for i, (a, b) in enumerate(zip(old, new, strict=True)):
            self.walk(a, b, (*path, ("index", i)))

    def sets(self, old: Any, new: Any, path: Path) -> None:
        if len(old) != len(new):
            self.add(path, "length", old, new)
        elif old != new:
            if any(not has_equality(type(x)) for x in old):
                raise Incomparable("set of objects without equality")
            self.add(path, "value", old, new)
        elif Counter(map(type, old)) != Counter(map(type, new)):
            self.add(path, "type", old, new)

    def state(self, old: Any, new: Any, path: Path, skip: tuple[str, ...] = ()) -> bool:
        """Compare attributes. False if the type has none we can see."""
        cls = type(old)
        found = False
        a, b = getattr(old, "__dict__", None), getattr(new, "__dict__", None)
        if a is not None and b is not None:
            found = True
            for name in sorted(set(a) | set(b)):
                if name in skip:
                    continue
                self.attribute(a.get(name, _MISSING), b.get(name, _MISSING), name, path)
        for name in slot_names(cls):
            found = True
            self.attribute(getattr(old, name, _MISSING), getattr(new, name, _MISSING), name, path)
        return found

    def attribute(self, old: Any, new: Any, name: str, path: Path) -> None:
        where = (*path, ("attr", name))
        if old is _MISSING and new is _MISSING:
            return
        if old is _MISSING:
            self.add(where, "extra", None, new)
        elif new is _MISSING:
            self.add(where, "missing", old, None)
        else:
            self.walk(old, new, where)

    def object(self, old: Any, new: Any, path: Path) -> None:
        cls = type(old)
        if isinstance(old, _OPAQUE):
            raise Incomparable(f"can't compare {cls.__name__} objects")
        before = len(self.diffs)
        self.state(old, new, path)
        if has_hidden_state(cls):
            if not has_equality(cls):
                raise Incomparable(f"can't compare {cls.__module__}.{cls.__qualname__} objects")
            if len(self.diffs) == before and not bool(old == new):
                self.add(path, "value", old, new)


class _Missing:
    pass


_MISSING = _Missing()
_SIMPLE = frozenset({int, str, bytes, bool, complex, type(None), range})
_OPAQUE = (
    types.FunctionType, types.BuiltinFunctionType, types.MethodType, types.GeneratorType,
    types.CoroutineType, types.AsyncGeneratorType, type, types.ModuleType,
)  # fmt: skip


def _has_builtin_shape(cls: type, base: type) -> bool:
    return issubclass(cls, base) or issubclass(cls, Mapping)
