"""A look at the running objects behind the names a function uses.

The plan works from source, where `db = connect()` may hide anything. Here we can see
that a global holds an open file, a raw connection, or a lock that live calls wait for.
"""

from __future__ import annotations

import asyncio
import dis
import functools
import io
import queue
import sys
import threading
import types
from collections.abc import Iterator
from contextvars import ContextVar
from typing import Any

from .rules import Rules
from .snapshot import slot_names
from .versions import nested_codes

_LOCKS = (
    type(threading.Lock()), type(threading.RLock()), threading.Condition, threading.Semaphore,
    threading.Event, threading.Barrier, asyncio.Lock, asyncio.Semaphore, asyncio.Event,
    asyncio.Condition, asyncio.Barrier,
)  # fmt: skip

# C modules behind safe standard library ones.
_SAFE_C = frozenset(
    {"_thread", "_contextvars", "_asyncio", "_random", "_struct", "_hashlib", "_weakref",
     "_functools", "_operator", "_collections", "_decimal", "_json", "_sre", "_abc", "_pydecimal"}
)  # fmt: skip
_MAX_DEPTH = 4
_MAX_OBJECTS = 5000


def global_names(code: types.CodeType) -> set[str]:
    """Names that the code looks up in its module, not attribute names."""
    return {
        instruction.argval
        for part in nested_codes(code)
        for instruction in dis.get_instructions(part)
        if instruction.opname in ("LOAD_GLOBAL", "LOAD_NAME")
    }


def _captured(function: types.FunctionType) -> Iterator[tuple[str, Any]]:
    for name, cell in zip(function.__code__.co_freevars, function.__closure__ or (), strict=True):
        try:
            yield name, cell.cell_contents
        except ValueError:  # not assigned yet
            continue


def _shared(value: Any) -> str | None:
    """Objects that a shadow run could take away from live calls."""
    if isinstance(value, io.IOBase):
        if value is sys.stdout or value is sys.stderr or not value.writable():
            return None
        return "an open file"
    if isinstance(value, _LOCKS):
        return "a lock shared with live calls"
    if isinstance(value, queue.SimpleQueue):
        return "a queue shared with live calls"
    if isinstance(value, Iterator):
        return "an iterator shared with live calls"
    return None


def _inside(value: Any, packages: set[str]) -> Iterator[tuple[str, Any]]:
    """What can be reached through an object, with a suffix for its name."""
    if isinstance(value, dict | list | tuple | set | frozenset):
        items = value.values() if isinstance(value, dict) else value
        yield from (("", v) for v in list(items)[:50])
    elif isinstance(value, functools.partial):
        yield from (("", v) for v in (value.func, value.args, value.keywords))
    elif isinstance(value, types.MethodType):
        yield from (("", v) for v in (value.__func__, value.__self__))
    elif isinstance(value, type):
        if value.__module__.partition(".")[0] in packages:
            for name, held in vars(value).items():
                if not name.startswith("__") and not callable(held):
                    yield f".{name}", held
    elif isinstance(value, types.SimpleNamespace):
        yield from ((f".{name}", held) for name, held in vars(value).items())
    elif type(value).__module__.partition(".")[0] in packages:
        for name, held in getattr(value, "__dict__", {}).items():
            yield f".{name}", held
        for name in slot_names(type(value)):
            if hasattr(value, name):
                yield f".{name}", getattr(value, name)
    elif hasattr(value, "__wrapped__"):
        yield "", value.__wrapped__


def live_effects(
    function: types.FunctionType, rules: Rules, packages: set[str], owner: type | None = None
) -> str | None:
    """Why this function can't be shadowed, judging by what it can reach. None if it can."""
    seen: set[int] = set()
    todo: list[tuple[Any, str, int]] = [(function, function.__qualname__, 0)]
    if owner is not None:
        todo.append((owner, owner.__name__, 0))
    while todo and len(seen) < _MAX_OBJECTS:
        value, name, depth = todo.pop()
        if id(value) in seen or isinstance(value, types.ModuleType):
            continue  # what is used from a module is visible in the source
        seen.add(id(value))
        shared = _shared(value)
        if shared is not None:
            return f"reaches {name}, which is {shared}"
        if isinstance(value, types.FunctionType):
            if value is not function and value.__module__.partition(".")[0] not in packages:
                problem = rules.refuses(value.__module__)
                if problem:
                    return f"reaches {name}, which {problem}"
                continue
            space = value.__globals__
            todo += [(space[n], n, 0) for n in sorted(global_names(value.__code__)) if n in space]
            todo += [(v, n, 0) for n, v in _captured(value)]
            continue
        if not isinstance(value, type):
            home = type(value).__module__
            if home.partition(".")[0] not in packages and home not in _SAFE_C:
                problem = rules.refuses(home)
                if problem:
                    return f"reaches {name}, which {problem}"
        if depth < _MAX_DEPTH:
            todo += [(v, name + suffix, depth + 1) for suffix, v in _inside(value, packages)]
    return None


def context_variables(packages: set[str]) -> tuple[ContextVar[Any], ...]:
    """The application's own module-level context variables."""
    found: dict[int, ContextVar[Any]] = {}
    for name, module in list(sys.modules.items()):
        if module is not None and name.partition(".")[0] in packages:
            for value in list(vars(module).values()):
                if isinstance(value, ContextVar):
                    found[id(value)] = value
    return tuple(found.values())
