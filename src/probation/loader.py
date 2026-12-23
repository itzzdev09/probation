"""Turning old source text into a function that runs inside the live module."""

from __future__ import annotations

import ast
import builtins
import dis
import hashlib
import inspect
import io
import sys
import types
from collections.abc import Iterable, Iterator
from pathlib import Path
from typing import TYPE_CHECKING, Any

from . import versions
from .context import Version
from .errors import Unsupported
from .rules import Rules
from .runtime import Group, Member, parameter_names
from .source import (
    Function,
    Module,
    changed_defaults,
    changed_lines,
    default_texts,
    find_code,
    normal_form,
    parse_module,
    provable,
)

if TYPE_CHECKING:
    from .bundle import Bundle


def unwrap(value: Any) -> types.FunctionType:
    """The plain function under decorators, properties and method wrappers."""
    seen = 0
    while not isinstance(value, types.FunctionType) or hasattr(value, "__wrapped__"):
        seen += 1
        inner = (
            getattr(value, "__wrapped__", None)
            or getattr(value, "__func__", None)
            or getattr(value, "fget", None)
        )
        if inner is None or seen > 20:
            raise Unsupported("the function can't be found under its decorators")
        value = inner
    return value


def find_live(module: types.ModuleType, qualname: str) -> tuple[types.FunctionType, type | None]:
    """The live function and, for a method, its class."""
    owner: Any = module
    *parents, name = qualname.split(".")
    for parent in parents:
        owner = getattr(owner, parent, None)
        if not isinstance(owner, type):
            raise Unsupported(f"class {parent} is not in the running module")
    if name.startswith("__") and not name.endswith("__") and parents:
        name = f"_{parents[-1].lstrip('_')}{name}"
    value = vars(owner).get(name)
    if value is None:
        raise Unsupported("the function is not in the running module")
    function = unwrap(value)
    if function.__code__.co_qualname != qualname:
        raise Unsupported(f"the running module has {function.__code__.co_qualname} in its place")
    return function, owner if isinstance(owner, type) else None


def _codes(code: types.CodeType) -> Iterator[types.CodeType]:
    yield code
    for const in code.co_consts:
        if isinstance(const, types.CodeType):
            yield from _codes(const)


def missing_names(code: types.CodeType, namespace: dict[str, Any]) -> list[str]:
    """Global names, and attributes of modules, that the code uses but no longer exist."""
    missing: list[str] = []
    known = vars(builtins)
    for part in _codes(code):
        previous: Any = None
        for instruction in dis.get_instructions(part):
            if instruction.opname in ("LOAD_GLOBAL", "LOAD_NAME"):
                name = instruction.argval
                if name not in namespace and name not in known:
                    missing.append(name)
                previous = namespace.get(name)
            elif instruction.opname in ("LOAD_ATTR", "LOAD_METHOD"):
                name = instruction.argval
                if isinstance(previous, types.ModuleType):
                    if not hasattr(previous, name):
                        missing.append(f"{previous.__name__}.{name}")
                    previous = getattr(previous, name, None)
                else:
                    previous = None
            elif instruction.opname != "PUSH_NULL":
                previous = None
    return sorted(set(missing))


def load_old(
    source: str, function: Function, live: types.FunctionType, owner: type | None, path: str
) -> types.FunctionType:
    """Build the old version so that it runs against the live module's globals."""
    compiled = compile(source, path, "exec", dont_inherit=True)
    code = find_code(compiled, function.qualname)
    if code is None:
        raise Unsupported("the old version can't be found in the old source")
    missing = missing_names(code, live.__globals__)
    if missing:
        raise Unsupported(f"the old version uses names that no longer exist: {', '.join(missing)}")
    cells = []
    for name in code.co_freevars:
        if name != "__class__" or owner is None:
            raise Unsupported(f"the old version is a closure over {name}")
        cells.append(types.CellType(owner))
    old = types.FunctionType(code, live.__globals__, live.__name__, None, tuple(cells))
    old.__defaults__, old.__kwdefaults__ = _defaults(function, live, owner)
    old.__qualname__, old.__module__ = live.__qualname__, live.__module__
    return old


def _defaults(
    function: Function, live: types.FunctionType, owner: type | None
) -> tuple[tuple[Any, ...] | None, dict[str, Any] | None]:
    arguments = function.node.args
    local = dict(vars(owner)) if owner is not None else {}

    def value(name: str, node: ast.expr) -> Any:
        # Reuse the live object if it is the same expression, so sentinels keep working.
        try:
            current = inspect.signature(live).parameters.get(name)
            text = ast.dump(node)
            if current is not None and _live_default_text(live).get(name) == text:
                return current.default
            return eval(compile(ast.Expression(node), "<default>", "eval"), live.__globals__, local)
        except Exception as exc:
            raise Unsupported(f"the old default of {name} can't be evaluated") from exc

    positional = [a.arg for a in (*arguments.posonlyargs, *arguments.args)]
    named = positional[len(positional) - len(arguments.defaults) :]
    defaults = tuple(value(n, d) for n, d in zip(named, arguments.defaults, strict=True))
    keywords = {
        a.arg: value(a.arg, d)
        for a, d in zip(arguments.kwonlyargs, arguments.kw_defaults, strict=True)
        if d is not None
    }
    return defaults or None, keywords or None


_default_texts: dict[types.CodeType, dict[str, str]] = {}


def _live_default_text(live: types.FunctionType) -> dict[str, str]:
    return _default_texts.get(live.__code__, {})


def group_id(members: Iterable[tuple[str, Function, Function]]) -> str:
    """Identity of a group: a hash of the old and new code of all its functions."""
    parts = sorted(
        f"{name}\n{normal_form(old.node)}\n{normal_form(new.node)}" for name, old, new in members
    )
    return hashlib.sha256("\n\n".join(parts).encode()).hexdigest()[:16]


def load_member(
    release: Bundle, fid: str, group: Group, module: types.ModuleType, rules: Rules,
    packages: set[str],
) -> tuple[types.FunctionType, Member]:  # fmt: skip
    """Check that the running code is what the bundle was built for, then load the old."""
    name, _, qualname = fid.partition(":")
    entry = release.functions[fid]
    path = inspect.getsourcefile(module)
    if path is None:
        raise Unsupported("the module has no source file")
    current = parse_module(name, path, Path(path).read_text(encoding="utf-8"))
    function = current.functions.get(qualname)
    if function is None or fingerprint(function) != entry.new:
        raise Unsupported("the running code is not the code the bundle was built for")
    old_module = parse_module(name, path, release.sources[entry.source])
    live, owner = find_live(module, qualname)
    member = make_member(fid, group, old_module, current, qualname, live, owner)
    for one in (member.old.plain, live):
        problem = live_effects(one, rules, packages)
        if problem:
            raise Unsupported(problem)
    return live, member


def fingerprint(function: Function) -> str:
    return hashlib.sha256(normal_form(function.node).encode()).hexdigest()[:16]


# C modules behind safe standard library ones.
_SAFE_C = frozenset(
    {"_thread", "_contextvars", "_asyncio", "_queue", "_random", "_struct", "_hashlib", "_weakref",
     "_functools", "_operator", "_collections", "_decimal", "_json", "_sre", "_abc", "_pydecimal"}
)  # fmt: skip


def live_effects(function: types.FunctionType, rules: Rules, packages: set[str]) -> str | None:
    """Look at the real objects behind the names a function uses.

    The plan works from source, where `db = connect()` may hide anything. Here we can see
    that a global holds an open file or a raw connection.
    """
    seen: set[int] = set()
    todo: list[tuple[Any, str, int]] = [(function, function.__qualname__, 0)]
    while todo and len(seen) < 5000:
        value, name, depth = todo.pop()
        if id(value) in seen:
            continue
        seen.add(id(value))
        if isinstance(value, types.FunctionType):
            if value is not function and value.__module__.partition(".")[0] not in packages:
                problem = rules.refuses(value.__module__)
                if problem:
                    return f"reaches {name}, which {problem}"
                continue
            names = {n for code in _codes(value.__code__) for n in code.co_names}
            space = value.__globals__
            todo += [(space[n], n, 0) for n in sorted(names) if n in space]
        elif isinstance(value, types.ModuleType | type):
            continue  # what is used from these is visible in the source
        elif isinstance(value, io.IOBase):
            if value is not sys.stdout and value is not sys.stderr and value.writable():
                return f"reaches {name}, which is an open file"
        elif isinstance(value, dict | list | tuple | set) and depth < 4:
            items = value.values() if isinstance(value, dict) else value
            todo += [(v, name, depth + 1) for v in list(items)[:50]]
        else:
            home = type(value).__module__
            if home.partition(".")[0] in packages:
                if depth < 4 and hasattr(value, "__dict__"):
                    todo += [(v, f"{name}.{k}", depth + 1) for k, v in vars(value).items()]
            elif home not in _SAFE_C:
                problem = rules.refuses(home)
                if problem:
                    return f"reaches {name}, which {problem}"
    return None


def make_member(
    member_id: str, group: Group, old_module: Module, new_module: Module, qualname: str,
    live: types.FunctionType, owner: type | None,
) -> Member:  # fmt: skip
    """Load the old version of `live` and work out which lines need proof."""
    old, new = old_module.functions[qualname], new_module.functions[qualname]
    _default_texts[live.__code__] = default_texts(new.node)
    old_function = load_old(old_module.source, old, live, owner, f"{new_module.path} (before)")
    return assemble(member_id, group, old, new, old_function, live)


def assemble(
    member_id: str, group: Group, old: Function, new: Function,
    old_function: types.FunctionType, live: types.FunctionType,
) -> Member:  # fmt: skip
    removed, added = changed_lines(old.node, new.node)
    old_lines = provable(removed, old_function.__code__)
    new_lines = provable(added, live.__code__)
    member = Member(
        id=member_id,
        old=versions.Runnable(old_function, member_id, Version.OLD, old_lines),
        new=versions.Runnable(live, member_id, Version.NEW, new_lines),
        is_async=inspect.iscoroutinefunction(live),
        names=parameter_names(live),
        defaults=changed_defaults(old.node, new.node),
        group=group,
    )
    group.members.append(member)
    group.lines |= {(member_id, int(Version.OLD), n) for n in old_lines}
    group.lines |= {(member_id, int(Version.NEW), n) for n in new_lines}
    group.lines |= {member.default_line(name) for name in member.defaults}
    return member
