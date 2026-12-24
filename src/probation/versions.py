"""Runnable copies of one function's old and new code.

* `plain`: unmodified. Serves almost every call.
* `traced`: reports lines that still need proof. Used by sampled live calls.
* `guarded`: also checks the deadline on every jump. Used by shadow runs.

Each is a separate code object, and `sys.monitoring` events are set per code object,
so plain calls pay nothing for the other two.
"""

from __future__ import annotations

import inspect
import sys
import types
import warnings
from collections.abc import Callable, Iterable
from time import perf_counter
from typing import Any

from .context import ACTIVE, Mode, Version
from .errors import ShadowTimeout

_mon = sys.monitoring
_perf_counter = perf_counter
_tool: int | None = None

# id(code) -> (member id, version, lines that need proof). Codes are kept alive below.
_watched: dict[int, tuple[str, int, frozenset[int]]] = {}
_alive: list[types.CodeType] = []
proven: set[tuple[str, int, int]] = set()


def start_monitoring() -> bool:
    """Claim a monitoring tool id. False if every id is taken."""
    global _tool
    if _tool is not None:
        return True
    for candidate in (4, 3):
        if _mon.get_tool(candidate) is None:
            _mon.use_tool_id(candidate, "probation")
            _mon.register_callback(candidate, _mon.events.LINE, _on_line)
            _mon.register_callback(candidate, _mon.events.JUMP, _on_jump)
            _tool = candidate
            return True
    return False


def stop_monitoring() -> None:
    global _tool
    if _tool is not None:
        for code in _alive:
            _mon.set_local_events(_tool, code, 0)
        _mon.free_tool_id(_tool)
    _tool = None
    _watched.clear()
    _alive.clear()
    proven.clear()


def forget_proven() -> None:
    """Require every line to be proven again, and listen for all of them again."""
    proven.clear()
    if _tool is not None:
        _mon.restart_events()


def _on_line(code: types.CodeType, line: int) -> Any:
    entry = _watched.get(id(code))
    if entry is None or line not in entry[2] or (entry[0], entry[1], line) in proven:
        return _mon.DISABLE  # never needed again at this location
    frame = ACTIVE.get()
    if frame is not None and frame.lines is not None:
        frame.lines.add((entry[0], entry[1], line))
    return None


def _on_jump(code: types.CodeType, offset: int, destination: int) -> Any:
    frame = ACTIVE.get()
    if frame is not None and frame.deadline is not None and _perf_counter() > frame.deadline:
        raise ShadowTimeout
    return None


def _clone(code: types.CodeType) -> types.CodeType:
    consts = tuple(_clone(c) if isinstance(c, types.CodeType) else c for c in code.co_consts)
    return code.replace(co_consts=consts)


def nested_codes(code: types.CodeType) -> Iterable[types.CodeType]:
    """The code object and those of the functions, lambdas and comprehensions inside it."""
    yield code
    for const in code.co_consts:
        if isinstance(const, types.CodeType):
            yield from nested_codes(const)


def signature(function: types.FunctionType) -> inspect.Signature:
    """`inspect.signature`, also if an annotation names something that doesn't exist.

    Python 3.14 evaluates annotations only when someone asks, as `inspect` does. A name that
    is imported for type checkers only would raise a `NameError` here.
    """
    if sys.version_info >= (3, 14):
        import annotationlib

        return inspect.signature(function, annotation_format=annotationlib.Format.FORWARDREF)
    return inspect.signature(function)


def _rebuild(function: types.FunctionType, code: types.CodeType) -> types.FunctionType:
    copy = types.FunctionType(
        code, function.__globals__, function.__name__, function.__defaults__, function.__closure__
    )
    copy.__kwdefaults__ = function.__kwdefaults__
    copy.__qualname__ = function.__qualname__
    copy.__module__ = function.__module__
    return copy


class Runnable:
    """One version of one function."""

    def __init__(
        self, function: types.FunctionType, member: str, version: Version, lines: frozenset[int]
    ) -> None:
        self.plain = _rebuild(function, function.__code__)
        self.traced = self._copy(member, version, lines, jumps=False)
        self.guarded = self._copy(member, version, lines, jumps=True)

    def _copy(
        self, member: str, version: Version, lines: frozenset[int], *, jumps: bool
    ) -> types.FunctionType:
        code = _clone(self.plain.__code__)
        if _tool is not None:
            events = (_mon.events.LINE if lines else 0) | (_mon.events.JUMP if jumps else 0)
            for part in nested_codes(code):
                _alive.append(part)
                _watched[id(part)] = (member, int(version), lines)
                _mon.set_local_events(_tool, part, events)
        return _rebuild(self.plain, code)

    def pick(self, mode: Mode, traced: bool) -> types.FunctionType:
        if mode is Mode.REPLAY:
            return self.guarded
        return self.traced if traced else self.plain


# -- trampoline --------------------------------------------------------------------

_SOURCE = """
def sync(*args, **kwargs):
    return "PROBATION"(args, kwargs)

async def coroutine(*args, **kwargs):
    return await "PROBATION"(args, kwargs)
"""


def _templates() -> dict[str, types.CodeType]:
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", SyntaxWarning)  # calling a string: replaced below
        module = compile(_SOURCE, "<probation>", "exec")
    return {c.co_name: c for c in module.co_consts if isinstance(c, types.CodeType)}


_TEMPLATES = _templates()


_replaced: dict[int, types.CodeType] = {}  # by id of the code that is there now


def own_code(function: types.FunctionType) -> types.CodeType:
    """The code of a function, also while its calls are redirected."""
    return _replaced.get(id(function.__code__), function.__code__)


def redirect(
    function: types.FunctionType, dispatch: Callable[[tuple[Any, ...], dict[str, Any]], Any]
) -> Callable[[], None]:
    """Send every call of `function` to `dispatch(args, kwargs)`. Returns the undo.

    The code object is swapped, not the function, so every existing reference to the
    function is covered. The dispatcher travels as a constant of the new code.
    """
    original = function.__code__
    shown = signature(function)
    had_signature = "__signature__" in function.__dict__
    template = _TEMPLATES["coroutine" if inspect.iscoroutinefunction(function) else "sync"]
    consts = tuple(dispatch if c == "PROBATION" else c for c in template.co_consts)
    code = template.replace(
        co_consts=consts,
        co_name=original.co_name,
        co_qualname=original.co_qualname,
        co_filename=original.co_filename,
        co_firstlineno=original.co_firstlineno,
        co_freevars=original.co_freevars,
    )
    function.__signature__ = shown  # type: ignore[attr-defined]
    _replaced[id(code)] = original
    function.__code__ = code

    def undo() -> None:
        function.__code__ = original
        _replaced.pop(id(code), None)
        if not had_signature:
            function.__dict__.pop("__signature__", None)

    return undo
