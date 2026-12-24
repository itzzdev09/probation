"""Copies of arguments and results.

A snapshot is a deep copy with three differences from `copy.deepcopy`: it gives up
above a size limit, it replaces locks with fresh ones, and adapters can say how to
copy a live handle such as a database connection. Anything it can't copy raises
`SnapshotError`, and the call is then inconclusive. Copying never has side effects.
"""

from __future__ import annotations

import copy
import datetime as _dt
import enum
import logging
import operator
import re
import threading
import types
import uuid
import zoneinfo
from collections import OrderedDict, defaultdict, deque
from collections.abc import Callable
from contextlib import suppress
from decimal import Decimal
from fractions import Fraction
from pathlib import PurePath
from typing import Any

from .context import inspecting
from .errors import SnapshotError

DEFAULT_LIMIT = 50_000

_ATOMIC: frozenset[type] = frozenset(
    {
        int, str, bytes, bool, float, complex, type(None), type(Ellipsis), type(NotImplemented),
        range, Decimal, Fraction, uuid.UUID, re.Pattern,
        _dt.date, _dt.datetime, _dt.time, _dt.timedelta, _dt.timezone, zoneinfo.ZoneInfo,
        types.FunctionType, types.BuiltinFunctionType, types.ModuleType, types.CodeType,
    }
)  # fmt: skip
_SHARED = (type, enum.Enum, PurePath, logging.Logger)
_LOCKS: dict[type, Callable[[], Any]] = {
    type(threading.Lock()): threading.Lock,
    type(threading.RLock()): threading.RLock,
}

_copiers: dict[type, Callable[[Any], Any]] = {}


def register_snapshot(kind: type, copier: Callable[[Any], Any]) -> None:
    """Teach snapshots how to copy `kind` and its subclasses."""
    _copiers[kind] = copier


def snapshot[T](value: T, limit: int = DEFAULT_LIMIT) -> T:
    """Copy `value`, or raise `SnapshotError`. Aliases inside it stay aliases."""
    try:
        with inspecting(SnapshotError):
            result: T = _Copier(limit).copy(value)
        return result
    except SnapshotError:
        raise
    except Exception as exc:  # copying runs arbitrary user code
        raise SnapshotError(f"can't copy {type(value).__name__}: {type(exc).__name__}") from exc


class _Copier:
    def __init__(self, limit: int) -> None:
        self.left = limit
        self.originals: list[Any] = []  # ids are only unique among live objects
        self.memo: dict[int, Any] = {}
        self.memo[id(self.memo)] = self.originals  # where `copy.deepcopy` keeps them too

    def copy(self, x: Any) -> Any:
        cls = type(x)
        if cls in _ATOMIC:
            return x
        done = self.memo.get(id(x))
        if done is not None:
            return done
        self.left -= 1
        if self.left < 0:
            raise SnapshotError("value is too large to copy")
        handler = _BUILTIN.get(cls)
        if handler is not None:
            return handler(self, x)
        if isinstance(x, _SHARED):
            return x
        if cls in _LOCKS:
            return self.keep(x, _LOCKS[cls]())
        for base in cls.__mro__:
            if base in _copiers:
                return self.keep(x, _copiers[base](x))
        if _is_plain(cls):
            return self.plain(x)
        if isinstance(x, BaseException) and not _copies_itself(cls):
            return self.exception(x)
        # memo is keyed by id, exactly as deepcopy expects, so aliases carry over.
        return copy.deepcopy(x, self.memo)

    def keep(self, x: Any, y: Any) -> Any:
        self.memo[id(x)] = y
        self.originals.append(x)
        return y

    def plain(self, x: Any) -> Any:
        if not getattr(x, "__dict__", None) and not slot_names(type(x)):
            return x  # nothing to copy; likely a sentinel compared with `is`
        return self.attributes(x, self.keep(x, object.__new__(type(x))))

    def attributes(self, x: Any, y: Any) -> Any:
        state = getattr(x, "__dict__", None)
        if state:
            target = y.__dict__
            for name, value in list(state.items()):
                self.left -= 1
                target[name] = self.copy(value)
        for name in slot_names(type(x)):
            if hasattr(x, name):
                object.__setattr__(y, name, self.copy(getattr(x, name)))
        return y

    def exception(self, x: BaseException) -> Any:
        """Rebuild an exception without calling its class, as `copy.deepcopy` would.

        That would run the application's `__init__` once more, and `__init__` may be the
        very function on trial.
        """
        cls = type(x)
        if any(_adds_c_fields(base) for base in cls.__mro__ if base.__flags__ & _HEAP_TYPE):
            raise SnapshotError(f"can't copy {cls.__name__}: it has fields that Python can't see")
        base: Any = _built_in_base(cls)
        args = self.copy(x.args)
        y = base.__new__(cls, *args)
        base.__init__(y, *args)
        self.keep(x, y)
        for name, value in exception_fields(x).items():
            with suppress(AttributeError, TypeError):  # read-only, so __new__ has set it
                getattr(base, name).__set__(y, self.copy(value))
        return self.attributes(x, y)

    def items(self, x: Any) -> int:
        self.left -= len(x)
        if self.left < 0:
            raise SnapshotError("value is too large to copy")
        return len(x)

    # Most values are text and numbers. For the three commonest containers, the check is
    # repeated here because a call for each of them is most of the cost of a snapshot.

    def dict_(self, x: dict[Any, Any]) -> Any:
        self.items(x)
        y: dict[Any, Any] = self.keep(x, {})
        for key, value in x.items():
            y[key if type(key) in _ATOMIC else self.copy(key)] = (
                value if type(value) in _ATOMIC else self.copy(value)
            )
        return y

    def ordered(self, x: Any) -> Any:
        self.items(x)
        y = self.keep(x, OrderedDict())
        for key, value in x.items():
            y[self.copy(key)] = self.copy(value)
        return y

    def default(self, x: Any) -> Any:
        self.items(x)
        y = self.keep(x, defaultdict(x.default_factory))
        for key, value in x.items():
            y[self.copy(key)] = self.copy(value)
        return y

    def list_(self, x: list[Any]) -> Any:
        self.items(x)
        y: list[Any] = self.keep(x, [])
        y.extend([item if type(item) in _ATOMIC else self.copy(item) for item in x])
        return y

    def deque_(self, x: deque[Any]) -> Any:
        self.items(x)
        y: deque[Any] = self.keep(x, deque(maxlen=x.maxlen))
        y.extend([self.copy(item) for item in x])
        return y

    def tuple_(self, x: tuple[Any, ...]) -> Any:
        self.items(x)
        items = [item if type(item) in _ATOMIC else self.copy(item) for item in x]
        if all(map(operator.is_, x, items)):
            return x
        # A tuple that contains itself through a list was already copied by now.
        return self.memo.get(id(x)) or self.keep(x, tuple(items))

    def set_(self, x: Any) -> Any:
        self.items(x)
        return self.keep(x, type(x)([self.copy(item) for item in x]))

    def bytes_(self, x: bytearray) -> Any:
        return self.keep(x, bytearray(x))

    def method(self, x: types.MethodType) -> Any:
        return types.MethodType(x.__func__, self.copy(x.__self__))


_BUILTIN: dict[type, Callable[[_Copier, Any], Any]] = {
    dict: _Copier.dict_,
    OrderedDict: _Copier.ordered,
    defaultdict: _Copier.default,
    list: _Copier.list_,
    tuple: _Copier.tuple_,
    deque: _Copier.deque_,
    set: _Copier.set_,
    frozenset: _Copier.set_,
    bytearray: _Copier.bytes_,
    types.MethodType: _Copier.method,
}

_HOOKS = ("__deepcopy__", "__reduce__", "__reduce_ex__", "__getstate__", "__getnewargs_ex__",
          "__getnewargs__", "__copy__")  # fmt: skip
_HEAP_TYPE = 1 << 9  # a flag of every class that is not built into the interpreter
_plain_cache: dict[type, bool] = {}


def _copies_itself(cls: type) -> bool:
    return any(
        isinstance(vars(base).get(hook), types.FunctionType)
        for base in cls.__mro__
        for hook in (*_HOOKS, "__setstate__")
    )


def _built_in_base(cls: type) -> type:
    return next(base for base in cls.__mro__ if not base.__flags__ & _HEAP_TYPE)


def exception_fields(x: BaseException) -> dict[str, Any]:
    """What the C part of an exception holds besides `args`, such as `OSError.filename`."""
    found = {}
    for base in _built_in_base(type(x)).__mro__:
        for name, member in vars(base).items():
            # `obj` is whatever lacked the attribute, not something the exception says.
            if name.startswith("_") or name in ("args", "obj"):
                continue
            if isinstance(member, types.MemberDescriptorType | types.GetSetDescriptorType):
                with suppress(AttributeError):  # never set
                    found[name] = member.__get__(x)
    return found


def _is_plain(cls: type) -> bool:
    """An ordinary Python class whose state is just its attributes."""
    known = _plain_cache.get(cls)
    if known is None:
        known = (
            getattr(cls, "__new__", None) is getattr(object, "__new__", None)
            and not has_hidden_state(cls)
            and all(getattr(cls, hook, None) is getattr(object, hook, None) for hook in _HOOKS)
        )
        _plain_cache[cls] = known
    return known


def slot_names(cls: type) -> list[str]:
    names: list[str] = []
    for base in cls.__mro__:
        slots = base.__dict__.get("__slots__", ())
        for name in (slots,) if isinstance(slots, str) else tuple(slots):
            if name in ("__dict__", "__weakref__"):
                continue
            if name.startswith("__") and not name.endswith("__"):
                name = f"_{base.__name__.lstrip('_')}{name}"
            names.append(name)
    return names


_hidden_cache: dict[type, bool] = {}


def has_hidden_state(cls: type) -> bool:
    """True if instances hold data in C that attributes don't show.

    A class written in Python adds eight bytes per slot to its base. Anything beyond
    that is a C struct we can't see into.
    """
    known = _hidden_cache.get(cls)
    if known is None:
        known = _hidden_cache[cls] = any(_adds_c_fields(base) for base in cls.__mro__)
    return known


def _adds_c_fields(cls: type) -> bool:
    if cls.__base__ is None:
        return False
    slots = cls.__dict__.get("__slots__", ())
    count = 1 if isinstance(slots, str) else len(tuple(slots))
    extra = cls.__basicsize__ - cls.__base__.__basicsize__
    return extra > 8 * count or cls.__itemsize__ != cls.__base__.__itemsize__
