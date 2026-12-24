"""A look at the running objects behind the names a function uses.

The plan works from source, where `db = connect()` may hide anything. Here we can see
that a global holds an open file, a raw connection, or a lock that live calls wait for.

Objects are judged by `type(value)`, never with `isinstance`, which also asks the object
for its `__class__`. A lazy proxy answers that by running the application's own code.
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
from collections.abc import Iterable, Iterator
from contextvars import ContextVar
from time import perf_counter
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
_MAX_DEPTH = 4
_MAX_OBJECTS = 5000
_REST = 20  # after a look, wait this many times as long as it took


class Look:
    """Checks what some functions can reach at this moment. Meant to be called often.

    Applications also create clients and locks at startup or on first use, so one look at
    the start isn't enough. `names` are the module-level objects that the plan says the
    functions may use, such as `app.state:producer`.
    """

    def __init__(
        self, functions: Iterable[types.FunctionType], rules: Rules, packages: set[str],
        owner: type | None = None, names: Iterable[str] = (),
    ) -> None:  # fmt: skip
        self.functions, self.names = tuple(functions), tuple(names)
        self.rules, self.packages, self.owner = rules, packages, owner
        self.due = 0.0

    def __call__(self) -> str | None:
        """Why the functions can't be shadowed. None if they can, or if it's too soon to look."""
        started = perf_counter()
        if started < self.due:
            return None
        problem = live_effects(self.functions, self.rules, self.packages, self.owner, self.names)
        ended = perf_counter()
        self.due = ended + (ended - started) * _REST
        return problem


@functools.lru_cache(maxsize=4096)
def global_names(code: types.CodeType) -> tuple[tuple[str, ...], ...]:
    """What the code looks up in its module, with attributes: `("db",)`, `("state", "rate")`."""
    found: set[tuple[str, ...]] = set()
    for part in nested_codes(code):
        path: tuple[str, ...] = ()
        for step in dis.get_instructions(part):
            if step.opname in ("LOAD_GLOBAL", "LOAD_NAME"):
                path = (step.argval,)
            elif step.opname == "LOAD_ATTR" and path:
                path = (*path, step.argval)
            else:
                path = ()
            if path:
                found.add(path)
    return tuple(sorted(found))


def _look_up(space: dict[str, Any], path: tuple[str, ...], packages: set[str]) -> tuple[Any, str]:
    """The object behind a dotted name, looking through the application's own modules."""
    value: Any = space.get(path[0])
    name = path[0]
    for attribute in path[1:]:
        if not _is(value, types.ModuleType) or not _is_own(value.__name__, packages):
            break
        value, name = vars(value).get(attribute), f"{name}.{attribute}"
    return value, name


def _named(name: str) -> Any:
    """The current value of `package.module:name`."""
    module, _, attribute = name.partition(":")
    return vars(sys.modules[module]).get(attribute) if module in sys.modules else None


def _is_own(module: str | None, packages: set[str]) -> bool:
    return (module or "").partition(".")[0] in packages


def _is(value: Any, kinds: Any) -> bool:
    return issubclass(type(value), kinds)


def _attributes(value: Any) -> dict[str, Any]:
    """An object's own attributes, without calling its `__getattr__`."""
    found: dict[str, Any] = {}
    for name in ("__dict__", *slot_names(type(value))):
        try:
            held = object.__getattribute__(value, name)
        except AttributeError:
            continue  # has none, or it isn't set yet
        found |= held if name == "__dict__" else {name: held}
    return found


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


def _inside(value: Any, packages: set[str]) -> Iterator[tuple[str, Any]]:
    """What can be reached through an object, with a suffix for its name."""
    if _is(value, dict):
        yield from (("", v) for v in list(dict.values(value))[:50])
    elif _is(value, (list, tuple, set, frozenset)):
        yield from (("", v) for v in list(value)[:50])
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
    elif _is(value, types.SimpleNamespace) or _is_own(type(value).__module__, packages):
        yield from ((f".{name}", held) for name, held in _attributes(value).items())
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
    """Why these functions can't be shadowed, judging by what they can reach. None if they can."""
    roots = tuple(functions)
    todo = [(_named(name), f"may use {name.replace(':', '.')}", 0) for name in names]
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
