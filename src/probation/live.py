"""A look at the running objects behind the names a function uses.

The plan works from source, where `db = connect()` may hide anything. Here we can see
that a global holds an open file, a raw connection, or a lock that live calls wait for.

Objects are judged by `type(value)`, never with `isinstance`, which also asks the object
for its `__class__`. A lazy proxy answers that by running the application's own code.
"""

from __future__ import annotations

import asyncio
import collections
import contextlib
import dis
import functools
import io
import queue
import sys
import threading
import types
from collections.abc import Callable, Iterable, Iterator, Mapping
from contextvars import ContextVar
from itertools import chain, islice
from typing import Any

from .context import inspecting
from .errors import Incomparable
from .rules import Rules
from .snapshot import slot_names
from .versions import nested_codes, own_code

_LOCKS = (
    type(threading.Lock()), type(threading.RLock()), threading.Condition, threading.Semaphore,
    threading.Event, threading.Barrier, asyncio.Lock, asyncio.Semaphore, asyncio.Event,
    asyncio.Condition, asyncio.Barrier,
)  # fmt: skip

# C modules behind safe standard library ones. Open files are found by `_shared`.
_SAFE_C = frozenset(
    {"_io", "_thread", "_contextvars", "_asyncio", "_random", "_struct", "_hashlib", "_weakref",
     "_functools", "_operator", "_collections", "_decimal", "_json", "_sre", "_abc", "_pydecimal"}
)  # fmt: skip
_CODE = (types.FunctionType, types.BuiltinFunctionType)
_LEAVES = frozenset({type(None), bool, int, float, complex, str, bytes})
# Library classes that applications keep their own objects in, and how to list those.
namespaces: dict[type, Callable[[Any], Mapping[str, Any]]] = {types.SimpleNamespace: vars}
_MAX_DEPTH = 4
_MAX_ITEMS = 50
_MAX_OBJECTS = 5000


@functools.lru_cache(maxsize=4096)
def global_names(code: types.CodeType) -> tuple[tuple[str, ...], ...]:
    """What the code looks up in its module, with attributes: `("db",)`, `("state", "rate")`."""
    found: set[tuple[str, ...]] = set()
    for part in nested_codes(code):
        path: tuple[str, ...] = ()
        for step in dis.get_instructions(part):
            if step.opname == "LOAD_ATTR" and path:
                path = (*path, step.argval)
            else:
                found.add(path)
                path = (step.argval,) if step.opname in ("LOAD_GLOBAL", "LOAD_NAME") else ()
    return tuple(sorted(found - {()}))


def _look_up(space: dict[str, Any], path: Iterable[str], packages: set[str]) -> tuple[Any, str]:
    """The object behind a dotted name.

    Attributes that an object simply holds are followed. A method or a property may use the
    whole object, so there the path ends with the object.
    """
    first, *rest = path
    value: Any = space.get(first)
    name = first
    for attribute in rest:
        is_module = _is(value, types.ModuleType)
        if is_module and not _is_own(value.__name__, packages):
            break
        held = _attributes(value)
        if attribute not in held:
            if type(value) in namespaces:
                return None, name  # nobody has set it yet
            break
        if hasattr(type(held[attribute]), "__get__") and not is_module:
            break
        value, name = held[attribute], f"{name}.{attribute}"
    return value, name


def _named(place: str, packages: set[str]) -> tuple[Any, str]:
    """The object at `package.module:service.rate`, or as far as the path leads."""
    module, _, path = place.partition(":")
    space = vars(sys.modules[module]) if module in sys.modules else {}
    value, name = _look_up(space, path.split("."), packages)
    return value, f"{module}.{name}"


def _is_own(module: str | None, packages: set[str]) -> bool:
    return (module or "").partition(".")[0] in packages


def _is(value: Any, kinds: Any) -> bool:
    return issubclass(type(value), kinds)


def _attributes(value: Any) -> Mapping[str, Any]:
    """What an object holds, without calling its `__getattr__`."""
    if type(value) in namespaces:
        return namespaces[type(value)](value)
    slots: dict[str, Any] = {}
    for name in slot_names(type(value)):
        with contextlib.suppress(AttributeError):  # not set yet
            slots[name] = object.__getattribute__(value, name)
    try:
        held: Mapping[str, Any] = object.__getattribute__(value, "__dict__")
    except AttributeError:
        return slots
    return {**held, **slots} if slots else held


def _captured(function: types.FunctionType) -> Iterator[tuple[str, Any]]:
    for name, cell in zip(function.__code__.co_freevars, function.__closure__ or (), strict=True):
        try:
            yield name, cell.cell_contents
        except ValueError:  # not assigned yet
            continue


def _shared(value: Any) -> str | None:
    """Objects that a shadow run could take away from live calls."""
    if _is(value, io.IOBase):  # a file that is only read has a position, too
        return "an open file"
    if _is(value, _LOCKS):
        return "a lock shared with live calls"
    if _is(value, queue.SimpleQueue):
        return "a queue shared with live calls"
    return None


def _first(items: Iterable[Any]) -> list[Any]:
    """The first items, without a copy of a large container.

    `chain` asks for the iterator only once `list` runs, so all of it is a single step for
    other threads. They can't change the container halfway through.
    """
    return list(islice(chain(items), _MAX_ITEMS))


def _inside(value: Any, packages: set[str]) -> Iterator[tuple[str, Any]]:
    """What can be reached through an object, with a suffix for its name."""
    if _is(value, dict):
        yield from (("", v) for v in _first(dict.values(value)))
    elif _is(value, (list, tuple, set, frozenset, collections.deque)):
        yield from (("", v) for v in _first(value))
    elif _is(value, functools.partial):
        yield from (("", v) for v in (value.func, value.args, value.keywords))
    elif _is(value, types.MethodType):
        yield from (("", v) for v in (value.__func__, value.__self__))
    elif _is(value, types.BuiltinFunctionType):
        yield "", value.__self__
    elif _is(value, type):
        if _is_own(value.__module__, packages):
            for name, held in list(vars(value).items()):
                if not name.startswith("__") and not callable(held):
                    yield f".{name}", held
    elif type(value) in namespaces or _is_own(type(value).__module__, packages):
        yield from ((f".{name}", held) for name, held in list(_attributes(value).items()))
    else:
        yield "", _attributes(value).get("__wrapped__")


def _behind(
    value: Any, how: str, depth: int, root: bool, packages: set[str]
) -> Iterator[tuple[Any, str, int]]:
    """The next objects to look at. `how` says how this one is reached."""
    if type(value) is types.FunctionType:
        if root or _is_own(value.__module__, packages):
            for path in global_names(own_code(value)):
                held, name = _look_up(value.__globals__, path, packages)
                yield held, f"reaches {name}", 0
            for name, held in _captured(value):
                yield held, f"reaches {name}", 0
    elif depth < _MAX_DEPTH:
        for suffix, held in _inside(value, packages):
            yield held, how + suffix, depth + 1


def _problem(value: Any, root: bool, rules: Rules, packages: set[str]) -> str | None:
    if value is sys.stdout or value is sys.stderr:
        return None
    shared = _shared(value)
    if shared is not None:
        return f"is {shared}"
    if root or _is(value, type):
        return None
    home = (value if type(value) in _CODE else type(value)).__module__
    if home is not None and home not in _SAFE_C and not _is_own(home, packages):
        refused = rules.refuses(home)
        if refused is not None:
            return refused
    # Last, because proxies of every kind have a `__next__`, too.
    return "is an iterator shared with live calls" if _is(value, Iterator) else None


def live_effects(
    functions: Iterable[types.FunctionType], rules: Rules, packages: set[str],
    owner: type | None = None, names: Iterable[str] = (),
) -> str | None:  # fmt: skip
    """Why these functions can't be shadowed, judging by what they can reach. None if they can.

    `names` are module-level objects that the plan says they may use, such as
    `app.main:service.rate`. This runs before every shadow run, because applications also create
    clients and locks at startup or on first use. It usually takes less than 0.1 ms.
    """
    roots = tuple(functions)
    named = (_named(place, packages) for place in names)
    todo = [(value, f"may use {name}", 0) for value, name in named]
    if owner is not None:
        todo.append((owner, f"reaches {owner.__name__}", 0))
    todo += [(function, f"reaches {function.__qualname__}", 0) for function in roots]
    seen: set[int] = set()
    with inspecting(Incomparable):
        while todo and len(seen) < _MAX_OBJECTS:
            value, how, depth = todo.pop()
            if id(value) in seen or type(value) in _LEAVES or _is(value, types.ModuleType):
                continue  # of a module, only the attributes that the code uses matter
            seen.add(id(value))
            root = any(value is function for function in roots)
            try:
                problem = _problem(value, root, rules, packages)
                if problem is None:
                    todo += _behind(value, how, depth, root, packages)
            except Exception as exc:
                problem = f"can't be inspected: {type(exc).__name__}"
            if problem is not None:
                return f"{how}, which {problem}"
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
