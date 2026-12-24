"""Reading Python source: what a function is, whether it changed, and which lines did."""

from __future__ import annotations

import ast
import copy
import difflib
import types
from collections.abc import Iterable, Iterator
from dataclasses import dataclass

type FunctionNode = ast.FunctionDef | ast.AsyncFunctionDef

MODULE_CODE = "<module>"  # stands for statements that define no name, as in a traceback
_FUNCTION = (ast.FunctionDef, ast.AsyncFunctionDef)
_BLOCKS = ("body", "orelse", "finalbody", "handlers", "cases")


def strip_docstrings[N: ast.AST](node: N) -> N:
    """A copy without docstrings, so that editing one is not a change.

    Only statements are copied: no expression contains a docstring.
    """
    out = copy.copy(node)
    for part in _BLOCKS:
        block = getattr(node, part, None)
        if isinstance(block, list):
            setattr(out, part, [strip_docstrings(item) for item in block])
    if (
        isinstance(out, (*_FUNCTION, ast.ClassDef))
        and ast.get_docstring(out, clean=False) is not None
    ):
        out.body = out.body[1:] or [ast.Pass()]
    return out


def normal_form(node: ast.AST) -> str:
    """Text that is equal for two pieces of code that differ only in comments,
    docstrings or formatting."""
    return _dump(strip_docstrings(node))


def _dump(value: object) -> str:
    """Like `ast.dump`, but with the same result in every Python version.

    A bundle may be built with one version and run with another. New versions add fields,
    and those are empty for code that doesn't use them, so empty fields are left out.
    """
    if isinstance(value, ast.AST):
        if isinstance(value, ast.Constant | ast.MatchSingleton):  # these can hold a None
            return f"{type(value).__name__}({value.value!r})"
        fields = [(name, getattr(value, name, None)) for name in value._fields]
        fields = [(name, x) for name, x in fields if x is not None and x != []]
        return f"{type(value).__name__}({', '.join(f'{name}={_dump(x)}' for name, x in fields)})"
    if isinstance(value, list):
        return f"[{', '.join(map(_dump, value))}]"
    return repr(value)


@dataclass(slots=True)
class Function:
    """A function or method defined at module or class level."""

    qualname: str
    node: FunctionNode
    owner: str | None  # class qualname
    earlier: tuple[FunctionNode, ...] = ()  # other definitions of this name, like a getter's

    @property
    def form(self) -> str:
        """Normal form of everything that is defined under this name."""
        return "\n".join(map(normal_form, (*self.earlier, self.node)))

    @property
    def is_async(self) -> bool:
        return isinstance(self.node, ast.AsyncFunctionDef)

    @property
    def is_generator(self) -> bool:
        return any(isinstance(n, ast.Yield | ast.YieldFrom) for n in own_nodes(self.node))


@dataclass(slots=True)
class Module:
    """One source file, split into functions and everything else."""

    name: str
    path: str
    source: str
    tree: ast.Module
    functions: dict[str, Function]
    classes: dict[str, ast.ClassDef]
    values: dict[str, str]  # module-level name -> normal form of whatever defines it


def own_nodes(function: FunctionNode) -> Iterator[ast.AST]:
    """Nodes of a function, not entering nested functions or classes."""
    todo: list[ast.AST] = list(function.body)
    while todo:
        node = todo.pop()
        yield node
        if not isinstance(node, (*_FUNCTION, ast.Lambda, ast.ClassDef)):
            todo.extend(ast.iter_child_nodes(node))


def parse_module(name: str, path: str, source: str) -> Module:
    module = Module(name, path, source, ast.parse(source), {}, {}, {})
    _collect(module, module.tree.body, None)
    return module


def _collect(module: Module, body: Iterable[ast.stmt], owner: str | None) -> None:
    prefix = f"{owner}." if owner else ""
    for node in body:
        if isinstance(node, _FUNCTION):
            name = prefix + node.name
            known = module.functions.get(name)
            earlier = (*known.earlier, known.node) if known else ()
            module.functions[name] = Function(name, node, owner, earlier)
        elif isinstance(node, ast.ClassDef):
            name = prefix + node.name
            module.classes[name] = node
            if owner is None:
                _define(module, node.name, _without_functions(node))
            _collect(module, node.body, name)
        elif blocks := [block for _, block in inner_blocks(node)]:
            for block in blocks:
                _collect(module, block, owner)
            if owner is None:
                for target in _assigned(node):
                    _define(module, target, _without_functions(node))
                if not _only_sets_names(node):
                    _define(module, MODULE_CODE, _dump(_header(node)))
        elif owner is None:
            if isinstance(node, ast.Import | ast.ImportFrom):
                source = "." * getattr(node, "level", 0) + (getattr(node, "module", "") or "")
                for alias in node.names:  # one by one: adding a name must not touch the rest
                    bound = alias.asname or alias.name.partition(".")[0]
                    _define(module, bound, f"import {source} {alias.name}")
                continue
            for target in _assigned(node):
                _define(module, target, normal_form(node))
            if not _only_sets_names(node):
                _define(module, MODULE_CODE, normal_form(node))


def inner_blocks(node: ast.stmt) -> Iterator[tuple[str, list[ast.stmt]]]:
    """The blocks inside a compound statement, and what each one is."""
    for part in ("body", "orelse", "finalbody"):
        block = getattr(node, part, None)
        if block:
            yield part, block
    for handler in getattr(node, "handlers", ()):
        yield "handler", handler.body
    for case in getattr(node, "cases", ()):
        yield "case", case.body


def _header(node: ast.stmt) -> ast.stmt:
    """A compound statement without its blocks."""
    header = copy.copy(node)
    for part in _BLOCKS:
        if isinstance(getattr(node, part, None), list):
            setattr(header, part, [])
    return header


def _is_text(node: ast.stmt) -> bool:
    """A docstring, or another string that stands alone."""
    return (
        isinstance(node, ast.Expr)
        and isinstance(node.value, ast.Constant)
        and isinstance(node.value.value, str)
    )


def _only_sets_names(node: ast.stmt) -> bool:
    """False for functions, classes and whatever acts in another way, such as a call."""
    if blocks := [block for _, block in inner_blocks(node)]:
        if isinstance(node, (*_FUNCTION, ast.ClassDef)):
            return False
        return all(_only_sets_names(inner) for block in blocks for inner in block)
    return isinstance(node, ast.Pass) or _is_text(node) or bool(_assigned(node))


def _define(module: Module, name: str, form: str) -> None:
    known = module.values.get(name)
    module.values[name] = f"{known}\n{form}" if known else form


def _without_functions(node: ast.stmt) -> str:
    """Normal form of a class or block without its functions, which are tracked one by one."""

    def shell(part: ast.AST) -> ast.AST:
        out = copy.copy(part)
        for name, block in ast.iter_fields(part):
            if name in _BLOCKS and isinstance(block, list):
                kept = [x for x in block if not isinstance(x, (*_FUNCTION, ast.Pass))]
                setattr(out, name, [shell(x) for x in kept])
        return out

    return _dump(shell(strip_docstrings(node)))


def _assigned(node: ast.stmt) -> set[str]:
    """Module-level names that a statement sets, including by import."""
    names: set[str] = set()
    if isinstance(node, ast.Import | ast.ImportFrom):
        for alias in node.names:
            names.add(alias.asname or alias.name.partition(".")[0])
        return names
    todo: list[ast.AST] = [node]
    while todo:
        item = todo.pop()
        if isinstance(item, ast.Import | ast.ImportFrom):
            names |= _assigned(item)
        elif isinstance(item, ast.Name) and isinstance(item.ctx, ast.Store):
            names.add(item.id)
        elif isinstance(item, ast.Attribute | ast.Subscript) and isinstance(
            item.ctx, ast.Store
        ):  # CONFIG["x"] = 1 changes CONFIG
            root: ast.AST = item
            while isinstance(root, ast.Attribute | ast.Subscript):
                root = root.value
            if isinstance(root, ast.Name):
                names.add(root.id)
        if not isinstance(item, (*_FUNCTION, ast.ClassDef, ast.Lambda)):
            todo.extend(ast.iter_child_nodes(item))
    return names


# -- which lines changed -----------------------------------------------------------


type Span = tuple[int, int]  # first and last line of a statement, without its body


def changed_lines(old: FunctionNode, new: FunctionNode) -> tuple[set[Span], set[Span]]:
    """Lines of statements removed from `old` and added to `new`.

    Statements are compared, not text, so reformatting a statement changes nothing.
    Compound statements are compared by their header; their bodies are separate.
    """
    a, b = list(_statements(old)), list(_statements(new))
    matcher = difflib.SequenceMatcher(None, [k for k, _ in a], [k for k, _ in b], autojunk=False)
    removed: set[Span] = set()
    added: set[Span] = set()
    for op, i1, i2, j1, j2 in matcher.get_opcodes():
        if op != "equal":
            removed.update(_span(node) for _, node in a[i1:i2])
            added.update(_span(node) for _, node in b[j1:j2])
    return removed, added


def _span(node: ast.stmt) -> Span:
    body = getattr(node, "body", None)
    last = node.end_lineno or node.lineno
    if isinstance(body, list) and body:
        last = max(node.lineno, body[0].lineno - 1)
    return node.lineno, last


def changed_defaults(old: FunctionNode, new: FunctionNode) -> tuple[str, ...]:
    """Parameters whose default value changed. No line of the body shows this."""
    a, b = default_texts(old), default_texts(new)
    return tuple(name for name in b if name in a and a[name] != b[name])


def default_texts(function: FunctionNode) -> dict[str, str]:
    """Parameter name -> normal form of its default value."""
    arguments = function.args
    positional = [a.arg for a in (*arguments.posonlyargs, *arguments.args)]
    pairs = list(zip(positional[::-1], arguments.defaults[::-1], strict=False))
    pairs += [
        (a.arg, d)
        for a, d in zip(arguments.kwonlyargs, arguments.kw_defaults, strict=True)
        if d is not None
    ]
    return {name: ast.dump(value) for name, value in pairs}


def _statements(function: FunctionNode) -> Iterator[tuple[str, ast.stmt]]:
    stripped = function.body
    if (
        stripped
        and isinstance(stripped[0], ast.Expr)
        and isinstance(stripped[0].value, ast.Constant)
        and isinstance(stripped[0].value.value, str)
    ):
        stripped = stripped[1:]
    yield from _flatten(stripped, 0)


def _flatten(body: Iterable[ast.stmt], depth: int) -> Iterator[tuple[str, ast.stmt]]:
    for node in body:
        header = copy.copy(node)
        inner: list[list[ast.stmt]] = []
        for part in ("body", "orelse", "finalbody"):
            block = getattr(node, part, None)
            if isinstance(block, list) and not isinstance(node, ast.Match):
                inner.append(block)
                setattr(header, part, [])
        handlers = getattr(node, "handlers", [])
        if handlers:
            header.handlers = []  # type: ignore[attr-defined]
        cases = node.cases if isinstance(node, ast.Match) else []
        if cases:
            header.cases = []  # type: ignore[attr-defined]
        yield f"{depth} {ast.dump(header)}", node
        for block in inner:
            yield from _flatten(block, depth + 1)
        for handler in handlers:
            kind = ast.dump(handler.type) if handler.type else ""
            yield f"{depth} except {kind} {handler.name}", handler
            yield from _flatten(handler.body, depth + 1)
        for case in cases:
            guard = ast.dump(case.guard) if case.guard else ""
            yield f"{depth} case {ast.dump(case.pattern)} {guard}", case.body[0]
            yield from _flatten(case.body, depth + 1)


def executable_lines(code: types.CodeType) -> set[int]:
    lines = {line for _, _, line in code.co_lines() if line is not None}
    lines.discard(code.co_firstlineno)
    for const in code.co_consts:
        if isinstance(const, types.CodeType):
            lines |= executable_lines(const)
    return lines


def provable(spans: Iterable[Span], code: types.CodeType) -> frozenset[int]:
    """One line per changed statement that the interpreter can report. `pass`, `global`
    and similar statements have no code of their own and can't be observed."""
    lines = executable_lines(code)
    found = (next((n for n in range(a, b + 1) if n in lines), None) for a, b in spans)
    return frozenset(n for n in found if n is not None)


def find_code(module: types.CodeType, qualname: str) -> types.CodeType | None:
    """The code object of a function inside a compiled, never executed, module."""
    found: types.CodeType | None = None
    todo = [module]
    while todo:
        code = todo.pop()
        for const in code.co_consts:
            if isinstance(const, types.CodeType):
                if const.co_qualname == qualname:
                    found = const
                elif "<" not in const.co_name or const.co_name.startswith("<generic parameters"):
                    todo.append(const)
    return found
