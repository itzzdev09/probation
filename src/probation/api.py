"""The public entry points: `trial`, `start`, `install` and `stop`."""

from __future__ import annotations

import ast
import functools
import importlib
import inspect
import logging
import os
import sys
import textwrap
import types
from collections.abc import Callable, Iterable
from pathlib import Path
from typing import Any

from . import effects, versions
from .bundle import DEFAULT_BUNDLE, Bundle
from .describe import words_in
from .errors import ProbationError, Unsupported
from .live import context_variables, live_effects
from .loader import assemble, group_id, load_member, unwrap
from .policy import Policy
from .rules import Rules
from .runtime import Group, Member, Runtime
from .source import Function
from .store import SQLiteStore, StateStore

log = logging.getLogger("probation")

DEFAULT_STORE = ".probation/state.db"

_runtime: Runtime | None = None
_undo: list[Callable[[], None]] = []


def current() -> Runtime:
    if _runtime is None:
        raise ProbationError("probation is not running; call probation.start() or install()")
    return _runtime


def trial[F: Callable[..., Any]](*, old: Callable[..., Any]) -> Callable[[F], F]:
    """Put a function on probation by hand, next to its old version.

        @probation.trial(old=old_total)
        def total(items): ...

    Until `probation.start` is called, the old version serves every call.
    """

    def decorate(new: F) -> F:
        function, previous = unwrap(new), unwrap(old)
        _check_pair(previous, function)
        serving = previous
        function_id = f"{function.__module__}:{function.__qualname__}"

        def until_started(args: tuple[Any, ...], kwargs: dict[str, Any]) -> Any:
            return serving(*args, **kwargs)

        member = _trial_member(function_id, previous, function)
        if _runtime is not None:
            _adopt(_runtime, member, function)
        else:
            _undo.append(versions.redirect(function, until_started))
            _pending.append((function_id, previous, function, _undo[-1]))
        return new

    return decorate


_pending: list[tuple[str, types.FunctionType, types.FunctionType, Callable[[], None]]] = []


def _check_pair(old: types.FunctionType, new: types.FunctionType) -> None:
    if inspect.iscoroutinefunction(old) != inspect.iscoroutinefunction(new):
        raise Unsupported("one version is async and the other is not")
    for function in (old, new):
        if inspect.isgeneratorfunction(function) or inspect.isasyncgenfunction(function):
            raise Unsupported("generators can't go on probation")


def _parse(function: types.FunctionType) -> Function:
    """The function's syntax tree, with the line numbers it has in its file."""
    lines, start = inspect.getsourcelines(function)
    tree = ast.parse(textwrap.dedent("".join(lines)))
    ast.increment_lineno(tree, max(start, 1) - 1)
    node = tree.body[0]
    if not isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef):
        raise Unsupported("the source of the function can't be read")
    return Function(function.__qualname__, node, None)


def _trial_member(
    function_id: str, old: types.FunctionType, new: types.FunctionType
) -> Callable[[], Member]:
    before, after = _parse(old), _parse(new)
    group = Group(group_id([(function_id, before, after)]))
    return lambda: assemble(function_id, group, before, after, old, new)


def _adopt(run: Runtime, make: Callable[[], Member], function: types.FunctionType) -> None:
    member = make()
    run.add(member.group)
    packages = effects.ambient.app_packages
    both = (member.old.plain, member.new.plain)
    member.look = functools.partial(live_effects, both, Rules(), packages)
    member.group.held = member.look()
    _undo.append(versions.redirect(function, run.dispatcher(member)))


def start(
    store: str | os.PathLike[str] | StateStore | None = None,
    policy: Policy | None = None,
    *,
    packages: Iterable[str] = (),
) -> Runtime:
    """Start comparing. `packages` names the application's own top-level packages."""
    run = _create(store, policy, set(packages) | {f.__module__ for _, _, f, _ in _pending})
    for function_id, old, function, undo in _pending:
        undo()
        _undo.remove(undo)
        _adopt(run, _trial_member(function_id, old, function), function)
    _pending.clear()
    run.begin()
    return run


def install(
    bundle: str | os.PathLike[str] = DEFAULT_BUNDLE,
    *,
    store: str | os.PathLike[str] | StateStore | None = None,
    policy: Policy | None = None,
    packages: Iterable[str] = (),
) -> Runtime:
    """Put every function in a bundle on probation. Call it once, after the application's
    own imports. A function that turns out to be unsupported here is left alone and
    listed in `Runtime.unsupported`."""
    release = Bundle.read(bundle)
    problems: dict[str, str] = {}
    modules: dict[str, types.ModuleType] = {}
    for name in release.modules():
        # A module imported later would run its new code unprotected, so import it now.
        try:
            modules[name] = importlib.import_module(name)
        except Exception as exc:
            problems[name] = f"module can't be imported: {type(exc).__name__}: {exc}"
    own = {name.partition(".")[0] for name in (*packages, *release.packages)}
    run = _create(store, policy, own)
    rules = Rules(release.allow)
    for gid, ids in release.groups.items():
        group = Group(gid)
        live: list[tuple[types.FunctionType, Member]] = []
        try:
            for fid in ids:
                name = fid.partition(":")[0]
                if name in problems:
                    raise Unsupported(problems[name])
                live.append(load_member(release, fid, group, modules[name], rules, own))
        except Exception as exc:  # whatever is wrong, the application must start
            reason = str(exc)
            if not isinstance(exc, Unsupported):
                log.exception("probation: internal error while loading %s", fid)
                reason = f"internal error: {type(exc).__name__}: {exc}"
            # A group is only consistent as a whole, so one bad member excludes them all.
            for other in ids:
                run.unsupported[other] = reason if other == fid else f"grouped with {fid}: {reason}"
            continue
        run.add(group)
        for function, member in live:
            _undo.append(versions.redirect(function, run.dispatcher(member)))
    for fid, reason in run.unsupported.items():
        log.warning("probation: %s runs its new version unprotected: %s", fid, reason)
    run.unsupported |= {fid: "; ".join(why) for fid, why in release.unsupported.items()}
    run.release = release.head
    run.begin()
    return run


def _create(
    store: str | os.PathLike[str] | StateStore | None, policy: Policy | None, packages: set[str]
) -> Runtime:
    global _runtime
    if _runtime is not None:
        raise ProbationError("probation is already running in this process")
    if store is None:
        store = os.environ.get("PROBATION_STORE", DEFAULT_STORE)
    if isinstance(store, str | os.PathLike):
        store = SQLiteStore(store)
    top = {name.partition(".")[0] for name in packages}
    run = Runtime(store, policy or Policy(), _application_words(top))
    run.start(top)
    run.context_vars = context_variables(top)
    _runtime = run
    return run


def _application_words(packages: set[str]) -> set[str]:
    words: set[str] = set()
    for name, module in list(sys.modules.items()):
        path = getattr(module, "__file__", None)
        if name.partition(".")[0] in packages and path and path.endswith(".py"):
            try:
                words |= words_in(Path(path).read_text(encoding="utf-8"))
            except (OSError, UnicodeDecodeError):
                continue
    return words


def stop() -> None:
    """Stop comparing and restore the new versions everywhere."""
    global _runtime
    for undo in reversed(_undo):
        undo()
    _undo.clear()
    _pending.clear()
    if _runtime is not None:
        _runtime.stop()
        _runtime = None
    versions.stop_monitoring()
    effects.uninstall()
