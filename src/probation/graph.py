"""A static view of the application: who refers to whom, and to what outside.

Names are resolved through imports, simple constructor calls and type annotations.
Where that fails, a method call is linked to every application method with the same
name, because a missed link is worse than one too many. Reasons that rest on such a
guess say "may call". The runtime links groups when it sees an edge that was still missed.
"""

from __future__ import annotations

import ast
import builtins
from collections import deque
from collections.abc import Iterator, Mapping
from dataclasses import dataclass, field

from .rules import MUTATORS
from .source import Function, FunctionNode, Module

type Value = tuple[str, str]  # (module, name)

_COMMON = MUTATORS | frozenset(
    """
    get items keys values join split strip lower upper format encode decode startswith endswith
    replace count index copy read write close isoformat total_seconds execute fetchone fetchall
    commit rollback cursor json model_dump model_copy
    """.split()
)  # names too common to say anything
_HANDS_OUT = ("get", "setdefault", "values", "items")  # these return parts of the object itself
_WRAPPERS = ("typing.Annotated", "typing.Optional", "typing_extensions.Annotated")


@dataclass(slots=True)
class Refs:
    """What one function body refers to."""

    functions: set[str] = field(default_factory=set)
    values: set[Value] = field(default_factory=set)
    external: set[str] = field(default_factory=set)
    methods: set[str] = field(default_factory=set)  # called, but on an unknown object
    own_methods: set[str] = field(default_factory=set)  # self.x(...) that exists nowhere
    effects: set[str] = field(default_factory=set)
    uses: set[str] = field(default_factory=set)  # "app.main:service.rate", see `App.locate`
    mutates_self: bool = False


@dataclass(frozen=True, slots=True)
class Thing:
    """What an expression refers to."""

    kind: str  # module, function, class, external, value, instance, super
    module: str = ""
    name: str = ""


class App:
    """All modules of the application at one commit."""

    def __init__(self, modules: Mapping[str, Module]) -> None:
        self.modules = dict(modules)
        self._refs: dict[str, Refs] = {}
        self._imports: dict[str, dict[str, Thing]] = {
            name: self._read_imports(module, module.tree.body) for name, module in modules.items()
        }
        self.by_method: dict[str, set[str]] = {}
        for name, module in modules.items():
            for function in module.functions.values():
                if function.owner:
                    self.by_method.setdefault(function.node.name, set()).add(
                        f"{name}:{function.qualname}"
                    )

    def function(self, fid: str) -> Function | None:
        module, _, qualname = fid.partition(":")
        found = self.modules.get(module)
        return found.functions.get(qualname) if found else None

    def refs(self, fid: str) -> Refs:
        if fid not in self._refs:
            function = self.function(fid)
            assert function is not None
            self._refs[fid] = self.read(fid.partition(":")[0], function)
        return self._refs[fid]

    def read(self, module: str, function: Function) -> Refs:
        """References of `function` as if it were defined in `module` today."""
        return _Reader(self, module, function).run()

    def reachable(
        self, start: Refs, override: Mapping[str, Refs] | None = None, *, guess: bool = True
    ) -> dict[str, Refs]:
        """Every application function that code with these references may end up running.

        The nearest come first. Without `guess`, only those that were resolved for certain.
        """
        found: dict[str, Refs] = {}
        todo = deque(sorted(self.edges(start, guess)))
        while todo:
            fid = todo.popleft()
            if fid in found:
                continue
            refs = override[fid] if override and fid in override else self.refs(fid)
            found[fid] = refs
            todo.extend(sorted(self.edges(refs, guess) - found.keys()))
        return found

    def path(
        self, start: Refs, goal: str, override: Mapping[str, Refs]
    ) -> tuple[list[str], bool]:  # fmt: skip
        """The shortest chain of calls that ends with `goal`, and whether it is certain."""
        for guess in (False, True):
            seen: set[str] = set()
            todo: deque[tuple[list[str], Refs]] = deque([([], start)])
            while todo:
                chain, refs = todo.popleft()
                for fid in sorted(self.edges(refs, guess) - seen):
                    seen.add(fid)
                    longer = [*chain, fid]
                    if fid == goal:
                        return longer, not guess
                    todo.append((longer, override[fid] if fid in override else self.refs(fid)))
        return [goal], False

    def edges(self, refs: Refs, guess: bool = True) -> set[str]:
        out = set(refs.functions)
        for name in refs.methods - _COMMON if guess else ():
            if not name.startswith("__"):  # any class can have an `__init__`
                out |= self.by_method.get(name, set())
        return out

    # -- names ---------------------------------------------------------------------

    def _read_imports(self, module: Module, body: list[ast.stmt]) -> dict[str, Thing]:
        out: dict[str, Thing] = {}
        for node in _import_statements(body):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    if alias.asname:
                        out[alias.asname] = self._module(alias.name)
                    else:
                        top = alias.name.partition(".")[0]
                        out[top] = self._module(top)
            else:
                base = node.module or ""
                if node.level:
                    package = module.name.split(".")
                    drop = node.level - (1 if module.path.endswith("__init__.py") else 0)
                    package = package[: len(package) - drop] if drop else package
                    base = ".".join([*package, base] if base else package)
                for alias in node.names:
                    out[alias.asname or alias.name] = Thing("import", base, alias.name)
        return out

    def _module(self, dotted: str) -> Thing:
        if any(m == dotted or m.startswith(dotted + ".") for m in self.modules):
            return Thing("module", dotted)
        return Thing("external", name=dotted)

    def lookup(self, module: str, name: str, depth: int = 0) -> Thing | None:
        """What a module-level name refers to."""
        found = self.modules.get(module)
        if found is None:
            inner = f"{module}.{name}"
            return self._module(inner) if self._module(inner).kind == "module" else None
        if name in found.functions:
            return Thing("function", module, name)
        if name in found.classes:
            return Thing("class", module, name)
        target = self._imports[module].get(name) if module in self._imports else None
        if target is not None:
            return self.follow(target, depth)
        if name in found.values:
            return Thing("value", module, name)
        if self._module(f"{module}.{name}").kind == "module":
            return Thing("module", f"{module}.{name}")
        return None

    def locate(self, module: str, thing: Thing | None, path: list[str]) -> str | None:
        """Where the runtime finds a module-level object that code in `module` names.

        `thing` is what the first part of the path refers to. The path goes on after the
        object: only the runtime knows how far the attributes lead. None for functions and
        libraries, which are judged by their source and their name.
        """
        name, *rest = path
        while thing is not None and thing.kind == "module" and rest:
            module = thing.module
            name, *rest = rest
            thing = self.lookup(module, name)
        if thing is None:  # perhaps another function creates it
            return None if hasattr(builtins, name) else f"{module}:{'.'.join([name, *rest])}"
        if thing.kind not in ("value", "class"):
            return None
        return f"{thing.module}:{'.'.join([thing.name, *rest])}"

    def follow(self, target: Thing, depth: int = 0) -> Thing | None:
        if target.kind != "import":
            return target
        if depth > 10:
            return None
        if self._module(target.module).kind == "module":
            return self.lookup(target.module, target.name, depth + 1)
        return Thing("external", name=f"{target.module}.{target.name}")

    def bases(self, cls: Thing) -> Iterator[Thing]:
        """The class and its application base classes, in rough method order."""
        seen: set[tuple[str, str]] = set()
        todo = [cls]
        while todo:
            item = todo.pop(0)
            if (item.module, item.name) in seen or item.module not in self.modules:
                continue
            seen.add((item.module, item.name))
            node = self.modules[item.module].classes.get(item.name)
            if node is None:
                continue
            yield item
            for base in node.bases:
                thing = self.static(item.module, base)
                if thing is not None and thing.kind == "class":
                    todo.append(thing)

    def static(self, module: str, node: ast.AST) -> Thing | None:
        """Resolve a name or dotted name at module level."""
        if isinstance(node, ast.Name):
            return self.lookup(module, node.id)
        if isinstance(node, ast.Attribute):
            return self.attribute(self.static(module, node.value), node.attr)
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            try:
                return self.static(module, ast.parse(node.value, mode="eval").body)
            except SyntaxError:
                return None
        if isinstance(node, ast.BinOp) and isinstance(node.op, ast.BitOr):  # X | None
            return self.static(module, node.left) or self.static(module, node.right)
        return None

    def attribute(self, base: Thing | None, name: str) -> Thing | None:
        if base is None:
            return None
        if base.kind == "module":
            return self.lookup(base.module, name)
        if base.kind == "external":
            return Thing("external", name=f"{base.name}.{name}")
        if base.kind == "value":
            kind = self.value_type(base)
            return self.attribute(kind, name) if kind is not None else None
        if base.kind == "super":
            return self._inherited(base, name)
        if base.kind in ("class", "instance") and base.module:
            for cls in self.bases(base):
                module = self.modules[cls.module]
                if f"{cls.name}.{name}" in module.functions:
                    return Thing("function", cls.module, f"{cls.name}.{name}")
                if f"{cls.name}.{name}" in module.classes:
                    return Thing("class", cls.module, f"{cls.name}.{name}")
                kind = self._attribute_type(cls, name)
                if kind is not None:
                    return kind
        return None

    def _inherited(self, cls: Thing, name: str) -> Thing | None:
        """What `super().name` refers to."""
        _, *above = classes = list(self.bases(cls))
        for item in above:
            if f"{item.name}.{name}" in self.modules[item.module].functions:
                return Thing("function", item.module, f"{item.name}.{name}")
        for item in classes:
            for node in self.modules[item.module].classes[item.name].bases:
                base = self.static(item.module, node)
                if base is not None and base.kind == "external":
                    return Thing("external", name=f"{base.name}.{name}")
        return None

    def value_type(self, value: Thing) -> Thing | None:
        """The type of a module-level value, if a simple statement shows it."""
        for node in self.modules[value.module].tree.body:
            if isinstance(node, ast.AnnAssign) and _names(node.target) == {value.name}:
                return self.typed(value.module, node.annotation)
            if isinstance(node, ast.Assign) and any(value.name in _names(t) for t in node.targets):
                return self.made_by(value.module, node.value)
        return None

    def made_by(self, module: str, node: ast.AST) -> Thing | None:
        """The type of a constructor or library call."""
        if isinstance(node, ast.Call):
            made = self.static(module, node.func)
            if made is not None and made.kind == "class":
                return Thing("instance", made.module, made.name)
            if made is not None and made.kind == "external":
                return made
        return None

    def typed(self, module: str, annotation: ast.AST | None, depth: int = 0) -> Thing | None:
        """An object with this type annotation, also behind `Annotated` or an alias."""
        if annotation is None or depth > 10:
            return None
        if isinstance(annotation, ast.Constant) and isinstance(annotation.value, str):
            try:
                annotation = ast.parse(annotation.value, mode="eval").body
            except SyntaxError:
                return None
        inner: list[ast.expr] = []
        if isinstance(annotation, ast.BinOp):  # X | None
            inner = [annotation.left, annotation.right]
        elif isinstance(annotation, ast.Subscript):
            around = self.static(module, annotation.value)
            if around is not None and around.name in _WRAPPERS:
                parts = annotation.slice
                inner = parts.elts[:1] if isinstance(parts, ast.Tuple) else [parts]
        if inner:
            found = (self.typed(module, part, depth + 1) for part in inner)
            return next((thing for thing in found if thing is not None), None)
        thing = self.static(module, annotation)
        if thing is None or thing.kind == "external":
            return thing
        if thing.kind == "class":
            return Thing("instance", thing.module, thing.name)
        if thing.kind == "value":
            return self.typed(thing.module, self._definition(thing), depth + 1)
        return None

    def _definition(self, value: Thing) -> ast.expr | None:
        """The right side of `X = ...` or `type X = ...`."""
        for node in self.modules[value.module].tree.body:
            if isinstance(node, ast.TypeAlias) and node.name.id == value.name:
                return node.value
            targets = node.targets if isinstance(node, ast.Assign) else []
            if isinstance(node, ast.AnnAssign):
                targets = [node.target]
            if any(isinstance(t, ast.Name) and t.id == value.name for t in targets):
                return node.value  # type: ignore[attr-defined, no-any-return]
        return None

    def _attribute_type(self, cls: Thing, name: str) -> Thing | None:
        module = self.modules[cls.module]
        for node in module.classes[cls.name].body:
            if isinstance(node, ast.AnnAssign) and _names(node.target) == {name}:
                return self.typed(cls.module, node.annotation)
        init = module.functions.get(f"{cls.name}.__init__")
        if init is None:
            return None
        types = _parameter_types(init.node)
        for item in ast.walk(init.node):
            targets = item.targets if isinstance(item, ast.Assign) else []
            if isinstance(item, ast.AnnAssign):
                targets = [item.target]
            for target in targets:
                if isinstance(target, ast.Attribute) and target.attr == name:
                    if isinstance(item, ast.AnnAssign):
                        return self.typed(cls.module, item.annotation)
                    value = item.value  # type: ignore[attr-defined]
                    if isinstance(value, ast.Name) and value.id in types:
                        return self.typed(cls.module, types[value.id])
                    return self.made_by(cls.module, value)
        return None


def _import_statements(body: list[ast.stmt]) -> Iterator[ast.Import | ast.ImportFrom]:
    for node in body:
        if isinstance(node, ast.Import | ast.ImportFrom):
            yield node
        elif isinstance(node, ast.If | ast.Try):
            yield from _import_statements(node.body)
            yield from _import_statements(node.orelse)
            for handler in getattr(node, "handlers", []):
                yield from _import_statements(handler.body)


def _names(node: ast.AST) -> set[str]:
    return {n.id for n in ast.walk(node) if isinstance(n, ast.Name)}


def _stored(target: ast.AST) -> set[str]:
    """Names that an assignment to `target` binds."""
    names = (n for n in ast.walk(target) if isinstance(n, ast.Name))
    return {n.id for n in names if isinstance(n.ctx, ast.Store)}


def _parameter_types(node: FunctionNode) -> dict[str, ast.expr]:
    arguments = node.args
    every = [*arguments.posonlyargs, *arguments.args, *arguments.kwonlyargs]
    return {a.arg: a.annotation for a in every if a.annotation is not None}


def _locals(node: FunctionNode) -> tuple[set[str], set[str]]:
    """Names local to the function, and names it declares global."""
    arguments = node.args
    every = [*arguments.posonlyargs, *arguments.args, *arguments.kwonlyargs]
    names = {a.arg for a in every}
    names |= {a.arg for a in (arguments.vararg, arguments.kwarg) if a is not None}
    declared: set[str] = set()
    for item in ast.walk(node):
        if isinstance(item, ast.Name) and isinstance(item.ctx, ast.Store | ast.Del):
            names.add(item.id)
        elif isinstance(item, ast.Global):
            declared.update(item.names)
        elif isinstance(item, ast.FunctionDef | ast.AsyncFunctionDef) and item is not node:
            names.add(item.name)
            names |= {a.arg for a in (*item.args.args, *item.args.kwonlyargs)}
        elif isinstance(item, ast.Lambda):
            names |= {a.arg for a in item.args.args}
        elif isinstance(item, ast.ExceptHandler) and item.name:
            names.add(item.name)
    return names - declared, declared


class _Reader:
    """Collects the references of one function."""

    def __init__(self, app: App, module: str, function: Function) -> None:
        self.app = app
        self.module = module
        self.function = function
        self.refs = Refs()
        self.local, self.declared = _locals(function.node)
        self.types: dict[str, Thing | None] = {}
        self.aliases: dict[str, tuple[Thing, bool]] = {}  # local name -> (shared object, certain)
        self.imports: dict[str, Thing] = {}
        self.me: str | None = None
        arguments = [*function.node.args.posonlyargs, *function.node.args.args]
        decorators = {ast.unparse(d) for d in function.node.decorator_list}
        if function.owner and arguments and "staticmethod" not in decorators:
            self.me = arguments[0].arg
            self.types[self.me] = Thing("instance", module, function.owner)

    def run(self) -> Refs:
        node = self.function.node
        for name, annotation in _parameter_types(node).items():
            self.types.setdefault(name, self.app.typed(self.module, annotation))
        found = [n for n in ast.walk(node) if isinstance(n, ast.Import | ast.ImportFrom)]
        if found and self.module in self.app.modules:
            self.imports = self.app._read_imports(self.app.modules[self.module], [*found])
        for item in ast.walk(node):  # simple local types: x = Thing(...); with Thing() as x
            if isinstance(item, ast.Assign) and len(item.targets) == 1:
                self._bind(item.targets[0], item.value)
            elif isinstance(item, ast.withitem) and item.optional_vars is not None:
                self._bind(item.optional_vars, item.context_expr)
        self._find_aliases(node)
        for statement in node.body:
            self.visit(statement)
        return self.refs

    def _bind(self, target: ast.AST, value: ast.AST) -> None:
        if isinstance(target, ast.Name):
            made = self.resolve(value)
            if made is not None and made.kind in ("instance", "external"):
                self.types.setdefault(target.id, made)

    def _find_aliases(self, node: FunctionNode) -> None:
        """Local names for a module-level object or a part of it: `rows = CACHE["rows"]`."""
        sources: dict[str, list[ast.AST]] = {}
        for item in ast.walk(node):
            if isinstance(item, ast.Assign):
                pairs = [(target, item.value) for target in item.targets]
            elif isinstance(item, ast.AnnAssign | ast.NamedExpr) and item.value is not None:
                pairs = [(item.target, item.value)]
            elif isinstance(item, ast.For | ast.AsyncFor | ast.comprehension):
                pairs = [(item.target, item.iter)]
            else:
                continue
            for target, value in pairs:
                for name in _stored(target):
                    sources.setdefault(name, []).append(value)
        for _ in range(3):  # an alias can have an alias
            for name, values in sources.items():
                shared = [self._shared(value) for value in values]
                known = [thing for thing, _ in filter(None, shared)]
                if known:
                    self.aliases[name] = known[0], len(known) == len(values)

    def _shared(self, node: ast.AST) -> tuple[Thing, bool] | None:
        """The module-level object that this expression is, or is a part of, if any.

        Also says whether that is certain. It isn't if a name is used for other things too.
        """
        while not isinstance(node, ast.Name):
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
                if node.func.attr not in _HANDS_OUT:
                    return None  # most methods return something new
                node = node.func
            elif not isinstance(node, ast.Attribute | ast.Subscript):
                return None
            thing = self.resolve(node)
            if thing is not None and thing.kind == "value":
                return thing, True
            node = node.value
        if node.id in self.aliases:
            return self.aliases[node.id]
        thing = None if node.id in self.local else self.resolve(node)
        return (thing, True) if thing is not None and thing.kind == "value" else None

    # -- expressions -----------------------------------------------------------------

    def resolve(self, node: ast.AST) -> Thing | None:
        if isinstance(node, ast.Await):
            return self.resolve(node.value)
        if isinstance(node, ast.Name):
            if node.id in self.types:
                return self.types[node.id]
            if node.id in self.imports:
                return self.app.follow(self.imports[node.id])
            if node.id in self.local:
                return None
            return self.app.lookup(self.module, node.id)
        if isinstance(node, ast.Attribute):
            return self.app.attribute(self.resolve(node.value), node.attr)
        if isinstance(node, ast.Call):
            if self.me and isinstance(node.func, ast.Name) and node.func.id == "super":
                return Thing("super", self.module, self.function.owner or "")
            called = self.resolve(node.func)
            if called is None:
                return None
            if called.kind == "class":
                return Thing("instance", called.module, called.name)
            if called.kind == "external":
                return called
            if called.kind == "function":
                function = self.app.modules[called.module].functions[called.name]
                return self.app.typed(called.module, function.node.returns)
        return None

    def visit(self, node: ast.AST) -> None:
        if isinstance(node, ast.Name | ast.Attribute):
            self.reference(node, called=False)
            return
        if isinstance(node, ast.Call):
            self.call(node)
            return
        if isinstance(node, ast.ExceptHandler):
            for statement in node.body:  # naming an exception class is not using its library
                self.visit(statement)
            return
        if isinstance(node, ast.AnnAssign):
            self.store(node.target)
            if node.value is not None:
                self.visit(node.value)
            return
        if isinstance(node, ast.arguments):
            for default in (*node.defaults, *(d for d in node.kw_defaults if d is not None)):
                self.visit(default)
            return
        if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef):
            for part in (*node.decorator_list, node.args, *node.body):
                self.visit(part)
            return
        if isinstance(node, ast.With | ast.AsyncWith):
            letter = "a" if isinstance(node, ast.AsyncWith) else ""
            for item in node.items:
                self._runs(
                    self.resolve(item.context_expr), f"__{letter}enter__", f"__{letter}exit__"
                )
        targets: list[ast.AST] = []
        if isinstance(node, ast.Assign | ast.Delete):
            targets = list(node.targets)
        elif isinstance(node, ast.AugAssign):
            targets = [node.target]
        for target in targets:
            self.store(target)
        for child in ast.iter_child_nodes(node):
            self.visit(child)

    def reference(self, node: ast.Name | ast.Attribute, *, called: bool) -> Thing | None:
        root: ast.AST = node
        path: list[str] = []
        while isinstance(root, ast.Attribute):
            path.insert(0, root.attr)
            root = root.value
        if isinstance(root, ast.Name):
            if root.id in self.imports or root.id not in self.local:
                place = self.app.locate(self.module, self.resolve(root), [root.id, *path])
                self.refs.uses |= {place} if place else set()
            if root.id not in self.local and root.id not in self.imports:
                self.refs.values.add((self.module, root.id))
        else:
            self.visit(root)
        thing = self.resolve(node)
        if thing is None:
            if isinstance(node, ast.Attribute):
                self._unknown(node, called)
            return None
        self._record(thing)
        return thing

    def _unknown(self, node: ast.Attribute, called: bool) -> None:
        # The rest of the chain may still say something: `pool.connection().execute`.
        inner = self.resolve(node.value)
        if inner is not None:
            self._record(inner)
        if called:
            self.refs.methods.add(node.attr)
            if (
                isinstance(node.value, ast.Name)
                and node.value.id == self.me
                and self.function.owner
                and self._closed_class()
            ):
                self.refs.own_methods.add(node.attr)

    def _closed_class(self) -> bool:
        """True if every base class is visible, so a missing method is really missing."""
        me = Thing("class", self.module, self.function.owner or "")
        for cls in self.app.bases(me):
            node = self.app.modules[cls.module].classes[cls.name]
            for base in node.bases:
                thing = self.app.static(cls.module, base)
                if (thing is None or thing.kind != "class") and ast.unparse(base) != "object":
                    return False
        return True

    def _record(self, thing: Thing) -> None:
        if thing.kind == "function":
            self.refs.functions.add(f"{thing.module}:{thing.name}")
        elif thing.kind == "external":
            self.refs.external.add(thing.name)
        elif thing.kind == "value":
            self.refs.values.add((thing.module, thing.name))
            kind = self.app.value_type(thing)
            if kind is not None and kind.kind == "external":
                self.refs.external.add(kind.name)
        elif thing.kind == "class":
            self.refs.values.add((thing.module, thing.name.partition(".")[0]))
            self._runs(thing, "__init__", "__post_init__", "__call__")

    def _runs(self, thing: Thing | None, *hooks: str) -> None:
        """Python itself calls these methods, if the class has them."""
        for hook in hooks:
            method = self.app.attribute(thing, hook)
            if method is not None and method.kind == "function":
                self.refs.functions.add(f"{method.module}:{method.name}")

    def call(self, node: ast.Call) -> None:
        func = node.func
        if isinstance(func, ast.Name | ast.Attribute):
            thing = self.reference(func, called=True)
            if isinstance(func, ast.Name) and func.id == "open" and func.id not in self.local:
                self._open(node)
            if isinstance(func, ast.Attribute):
                self._method(func, thing)
        else:
            thing = None
            self.visit(func)
        arguments = [*node.args, *node.keywords]
        if thing is not None and thing.name.endswith("BackgroundTasks.add_task"):
            # The framework runs it after the response, and never for a shadow run.
            arguments = [a for a in arguments[1:] if getattr(a, "arg", None) != "func"]
        for argument in arguments:
            self.visit(argument)

    def _open(self, node: ast.Call) -> None:
        mode = node.args[1] if len(node.args) > 1 else None
        mode = next((k.value for k in node.keywords if k.arg == "mode"), mode)
        if isinstance(mode, ast.Constant) and any(c in str(mode.value) for c in "wax+"):
            self.refs.effects.add("opens a file for writing")

    def _method(self, func: ast.Attribute, thing: Thing | None) -> None:
        """Calls that change a module-level object in place."""
        base = func.value
        if func.attr in MUTATORS:
            self._changes(base)
        elif thing is not None and thing.kind == "function" and isinstance(base, ast.Name):
            owner = self.resolve(base)
            method = self.app.modules[thing.module].functions[thing.name].node
            if owner is not None and owner.kind == "value" and _assigns_self(method):
                self.refs.effects.add(f"changes the shared object {owner.name}")

    def store(self, target: ast.AST) -> None:
        if isinstance(target, ast.Name):
            if target.id in self.declared:
                self.refs.effects.add(f"changes the global {target.id}")
        elif isinstance(target, ast.Attribute | ast.Subscript):
            self._changes(target.value)
        elif isinstance(target, ast.Tuple | ast.List | ast.Starred):
            for child in ast.iter_child_nodes(target):
                self.store(child)

    def _changes(self, node: ast.AST) -> None:
        """`node` is about to be modified in place."""
        shared = self._shared(node)
        if shared is not None:
            how = "changes" if shared[1] else "may change"
            self.refs.effects.add(f"{how} the module-level object {shared[0].name}")
            return
        while isinstance(node, ast.Attribute | ast.Subscript):
            node = node.value
        if isinstance(node, ast.Name) and node.id == self.me:
            self.refs.mutates_self = True
        elif not (isinstance(node, ast.Name) and node.id in self.local):
            thing = self.resolve(node)
            if thing is not None and thing.kind in ("class", "module"):
                self.refs.effects.add(
                    f"changes the module-level object {thing.name or thing.module}"
                )


def _assigns_self(node: FunctionNode) -> bool:
    arguments = [*node.args.posonlyargs, *node.args.args]
    if not arguments:
        return False
    me = arguments[0].arg
    for item in ast.walk(node):
        target: ast.AST | None = None
        if isinstance(item, ast.Attribute | ast.Subscript) and isinstance(item.ctx, ast.Store):
            target = item.value
        elif (
            isinstance(item, ast.Call)
            and isinstance(item.func, ast.Attribute)
            and item.func.attr in MUTATORS
        ):
            target = item.func.value
        while isinstance(target, ast.Attribute | ast.Subscript):
            target = target.value
        if isinstance(target, ast.Name) and target.id == me:
            return True
    return False
