"""What goes on probation, what can't, and why."""

from __future__ import annotations

import ast
import fnmatch
import functools
import tomllib
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field, fields
from importlib.util import decode_source
from pathlib import Path

from .errors import ProbationError
from .gitio import Repo
from .graph import App, Refs
from .loader import group_id
from .rules import UNSAFE_METHODS, Rules
from .source import MODULE_CODE, Function, Module, changed_lines, parse_module

_DEFAULT_EXCLUDE = (
    "tests/*", "*/tests/*", "test/*", "test_*.py", "*/test_*.py", "*_test.py", "conftest.py",
    "*/conftest.py", "setup.py", "docs/*", "examples/*", "*migrations/versions/*",
    "*alembic/versions/*", "*/migrations/[0-9]*.py",
)  # fmt: skip


@dataclass(frozen=True, slots=True)
class Config:
    """`[tool.probation]` in pyproject.toml."""

    source: tuple[str, ...] = ()  # directories that hold top-level packages
    exclude: tuple[str, ...] = ()  # path patterns to ignore
    skip: tuple[str, ...] = ()  # functions to ship without probation
    allow: tuple[str, ...] = ()  # libraries known to have no effects

    @classmethod
    def load(cls, root: Path) -> Config:
        path = root / "pyproject.toml"
        if not path.exists():
            return cls()
        try:
            settings = tomllib.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise ProbationError(f"can't read {path}: {exc}") from exc
        section = settings.get("tool", {}).get("probation", {})
        unknown = set(section) - {f.name for f in fields(cls)}
        if unknown:
            raise ProbationError(f"unknown [tool.probation] settings: {', '.join(sorted(unknown))}")
        for key, value in section.items():
            if not isinstance(value, list) or not all(isinstance(item, str) for item in value):
                raise ProbationError(f"[tool.probation] {key} must be a list of strings")
        return cls(**{key: tuple(value) for key, value in section.items()})


@dataclass(slots=True)
class Change:
    """One existing function whose code changed."""

    id: str  # "package.module:Class.method"
    path: str
    line: int
    old: Function = field(repr=False)
    new: Function = field(repr=False)
    old_module: Module = field(repr=False)
    reasons: list[str] = field(default_factory=list)  # why it can't go on probation
    group: str = ""
    lines: int = 0  # changed statements that need proof
    uses: list[str] = field(default_factory=list)  # module-level objects, see `App.locate`

    @property
    def supported(self) -> bool:
        return not self.reasons


@dataclass(slots=True)
class Plan:
    base: str
    head: str
    changes: list[Change]
    groups: dict[str, list[str]]
    values: list[str]  # changed module-level definitions, which nothing protects
    new_functions: list[str]
    removed_functions: list[str]
    skipped: list[str]  # by configuration, or not written by AI with --only-ai
    unparsed: list[str]
    unnamed: list[str] = field(default_factory=list)  # changed files that can't be imported
    empty: list[str] = field(default_factory=list)  # `source` folders without Python files
    carried: list[str] = field(default_factory=list)  # older than base, see `older`
    packages: list[str] = field(default_factory=list)  # the application's top-level names

    @property
    def on_probation(self) -> list[Change]:
        return [c for c in self.changes if c.supported]

    @property
    def unsupported(self) -> list[Change]:
        return [c for c in self.changes if not c.supported]


def make_plan(
    repo: Repo, base: str, head: str = "HEAD", *, config: Config | None = None,
    only_ai: bool = False, older: Mapping[str, str] | None = None,
) -> Plan:  # fmt: skip
    """Compare two commits.

    `older` maps functions to old source files from an earlier release. A function that
    release never promoted must be compared with that version, not with `base`, which
    already contains the unproven one.
    """
    config = config or Config.load(repo.root)
    head_sha = repo.commit(head)
    base_sha = repo.merge_base(base, head_sha)
    before = _read(repo, base_sha, config)
    after = _read(repo, head_sha, config, before.modules)
    plan = compare_modules(before.modules, after.modules, config, older)
    plan.base, plan.head = base_sha, head_sha
    plan.unparsed = sorted(before.unparsed | after.unparsed)
    plan.unnamed = sorted(p for p, data in after.unnamed.items() if before.unnamed.get(p) != data)
    plan.empty = after.empty
    if only_ai:
        _keep_ai_changes(repo, plan)
        _finish(plan, after.modules, config)
    return plan


@dataclass(slots=True)
class _Files:
    """The application at one commit."""

    modules: dict[str, Module] = field(default_factory=dict)
    unparsed: set[str] = field(default_factory=set)
    unnamed: dict[str, bytes] = field(default_factory=dict)
    empty: list[str] = field(default_factory=list)


def _read(
    repo: Repo, commit: str, config: Config, known: Mapping[str, Module] | None = None
) -> _Files:
    """Parse the application at one commit. Files that are as in `known` are not parsed again."""
    patterns = (*_DEFAULT_EXCLUDE, *config.exclude)
    roots = [r.strip("/") for r in config.source]
    paths = repo.python_files(commit)
    found = _Files(empty=[r for r in roots if r not in ("", ".") and not _inside(paths, r)])
    paths = [p for p in paths if not any(fnmatch.fnmatch(p, x) for x in patterns)]
    for path, data in repo.read(commit, paths).items():
        inner = _below(path, roots)
        if inner is None:
            continue
        name = module_name(inner)
        if name is None:
            found.unnamed[path] = data
            continue
        try:
            source = decode_source(data)
            same = known.get(name) if known else None
            if same is not None and same.path == path and same.source == source:
                found.modules[name] = same
            else:
                found.modules[name] = parse_module(name, path, source)
        except (SyntaxError, ValueError):
            found.unparsed.add(path)
    return found


def _inside(paths: Iterable[str], root: str) -> bool:
    return any(path.startswith(root + "/") for path in paths)


def _below(path: str, roots: Iterable[str]) -> str | None:
    """`src/shop/cart.py` -> `shop/cart.py`. None if the file is in none of the roots."""
    chosen = [r for r in roots if r not in ("", ".")]
    for root in chosen or ["src"]:
        if path.startswith(root + "/"):
            return path[len(root) + 1 :]
    return None if chosen and len(chosen) == len(list(roots)) else path


def module_name(path: str) -> str | None:
    """`shop/cart.py` -> `shop.cart`. None if no `import` can name the file."""
    parts = path.removesuffix(".py").split("/")
    if parts[-1] == "__init__":
        parts.pop()
    if not parts or not all(p.isidentifier() for p in parts):
        return None
    return ".".join(parts)


def compare_modules(
    before: Mapping[str, Module], after: Mapping[str, Module], config: Config | None = None,
    older: Mapping[str, str] | None = None,
) -> Plan:  # fmt: skip
    config = config or Config()
    plan = Plan("", "", [], {}, [], [], [], [], [])
    parsed: dict[str, Module] = {}
    origins: dict[str, Module] = {}
    for fid, source in (older or {}).items():
        if source not in parsed:
            name = fid.partition(":")[0]
            parsed[source] = parse_module(name, name.replace(".", "/") + ".py", source)
        origins[fid] = parsed[source]
    for name, new in sorted(after.items()):
        old = before.get(name)
        if old is None:
            plan.new_functions += [f"{name}:{q}" for q in new.functions]
            continue
        carried = [m for fid, m in origins.items() if fid.partition(":")[0] == name]
        if old is new and not carried:
            continue  # the file is the same
        for qualname, function in new.functions.items():
            fid = f"{name}:{qualname}"
            origin = origins.get(fid, old)
            previous = origin.functions.get(qualname)
            if previous is None:
                plan.new_functions.append(fid)
            elif previous.form != function.form:
                if fid in config.skip:
                    plan.skipped.append(fid)
                    continue
                if fid in origins:
                    plan.carried.append(fid)
                removed, added = changed_lines(previous.node, function.node)
                plan.changes.append(
                    Change(
                        fid, new.path, function.node.lineno, previous, function, origin,
                        lines=len(removed) + len(added),
                    )
                )  # fmt: skip
        plan.removed_functions += [f"{name}:{q}" for q in old.functions if q not in new.functions]
        plan.values += sorted(
            {f"{name}:{v}" for m in (old, *carried) for v in (*m.values, MODULE_CODE)
             if new.values.get(v) != m.values.get(v)}
        )  # fmt: skip
    for name, old in before.items():
        if name not in after:
            plan.removed_functions += [f"{name}:{q}" for q in old.functions]
    _finish(plan, after, config)
    return plan


def _finish(plan: Plan, after: Mapping[str, Module], config: Config) -> None:
    """Decide what is supported, and form the groups."""
    app = App(after)
    plan.packages = sorted({name.partition(".")[0] for name in after})
    changed = {c.id: c for c in plan.changes}
    skipped = set(plan.skipped)
    changed_values = {(v.partition(":")[0], v.partition(":")[2]) for v in plan.values}
    old_refs = {c.id: app.read(c.id.partition(":")[0], c.old) for c in plan.changes}
    new_refs = {c.id: app.refs(c.id) for c in plan.changes}
    both = {fid: _union(old_refs[fid], new_refs[fid]) for fid in changed}
    rules = Rules(config.allow)
    for change in plan.changes:
        change.reasons = _shape_problems(change)
        old_side = {change.id: old_refs[change.id], **app.reachable(old_refs[change.id], old_refs)}
        change.reasons += _missing(change, old_refs[change.id], app, after)
        change.reasons += _stale_values(change.id, old_side, changed_values)
        everything = {  # in this order, so that a certain reason is preferred to a guess
            change.id: both[change.id],
            **app.reachable(both[change.id], both, guess=False),
            **app.reachable(both[change.id], both),
        }
        change.uses = sorted(set().union(*(refs.uses for refs in everything.values())))
        calls = functools.partial(_calls, app, both, change.id)
        change.reasons += _effects(change.id, everything, app, rules, calls)
        for other in sorted(skipped & everything.keys()):
            change.reasons.append(f"{calls(other)}, which changed but is skipped")
    _cached_callers(app, changed, both)
    # Old A must call old B. If B has no usable old version, A can't be tested either.
    reach = {fid: set(app.reachable(both[fid], both)) & changed.keys() for fid in changed}
    bad = {c.id for c in plan.changes if c.reasons}
    for change in plan.changes:
        if not change.reasons:
            blockers = sorted((reach[change.id] & bad) - {change.id})
            if blockers:
                called = _calls(app, both, change.id, blockers[0])
                change.reasons.append(f"{called}, which can't go on probation")
    _group(plan, reach)


def _union(a: Refs, b: Refs) -> Refs:
    return Refs(
        a.functions | b.functions, a.values | b.values, a.external | b.external,
        a.methods | b.methods, a.own_methods | b.own_methods, a.effects | b.effects,
        a.uses | b.uses,
    )  # fmt: skip


def _shape_problems(change: Change) -> list[str]:
    old, new = change.old, change.new
    problems = []
    if new.earlier or old.earlier:
        problems.append("is defined more than once under this name")
    if new.node.name in UNSAFE_METHODS:
        problems.append(f"{new.node.name} is used by the comparison itself")
    if old.is_generator or new.is_generator:
        problems.append("is a generator")
    if old.is_async != new.is_async:
        problems.append("changed between sync and async")
    decorators = [ast.dump(d) for d in new.node.decorator_list]
    if [ast.dump(d) for d in old.node.decorator_list] != decorators:
        problems.append("has changed decorators")
    if any("cache" in ast.unparse(d).lower() for d in new.node.decorator_list):
        problems.append("is cached, so one version's results would be served by the other")
    if not problems:
        problem = _signature_problem(old, new)
        if problem:
            problems.append(problem)
    return problems


def _signature_problem(old: Function, new: Function) -> str | None:
    """Every call that is valid for the new version must be valid for the old one."""
    a, b = _parameters(old), _parameters(new)
    for name, (kind, position, optional) in b.items():
        if name not in a:
            return f"has a new parameter {name}, which the old version doesn't accept"
        old_kind, old_position, old_optional = a[name]
        if (kind, position) != (old_kind, old_position):
            return f"takes parameter {name} differently"
        if optional and not old_optional:
            return f"no longer requires {name}, which the old version needs"
    for name, (_, _, optional) in a.items():
        if name not in b and not optional:
            return f"no longer takes {name}, which the old version needs"
    return None


def _parameters(function: Function) -> dict[str, tuple[str, int, bool]]:
    arguments = function.node.args
    positional = [*arguments.posonlyargs, *arguments.args]
    first_optional = len(positional) - len(arguments.defaults)
    out = {
        a.arg: (
            "positional-only" if i < len(arguments.posonlyargs) else "positional",
            i,
            i >= first_optional,
        )
        for i, a in enumerate(positional)
    }
    for a, default in zip(arguments.kwonlyargs, arguments.kw_defaults, strict=True):
        out[a.arg] = ("keyword", 0, default is not None)
    for star, extra in (("*", arguments.vararg), ("**", arguments.kwarg)):
        if extra is not None:
            out[star + extra.arg] = (star, 0, True)
    return out


def _missing(change: Change, refs: Refs, app: App, after: Mapping[str, Module]) -> list[str]:
    """Names the old version uses that no longer exist."""
    module = change.id.partition(":")[0]
    if any(
        isinstance(n, ast.ImportFrom) and any(a.name == "*" for a in n.names)
        for n in ast.walk(after[module].tree)
    ):
        return []  # can't tell statically; checked again when the old code is loaded
    gone = []
    old, new = change.old_module, after[module]
    known = set(old.values) | set(old.functions) | set(old.classes)
    for _, name in sorted(v for v in refs.values if v[0] == module):
        if name in known and app.lookup(module, name) is None and name not in new.values:
            gone.append(name)
    if change.old.owner:
        for name in sorted(refs.own_methods):
            if f"{change.old.owner}.{name}" in old.functions:
                gone.append(f"self.{name}")
    return [f"the old version uses {name}, which no longer exists" for name in gone]


def _stale_values(
    fid: str, reach: Mapping[str, Refs], changed_values: set[tuple[str, str]]
) -> list[str]:
    for name, refs in reach.items():
        hit = sorted(refs.values & changed_values)
        if hit:
            value = ".".join(hit[0])
            through = "" if name == fid else f" through {name}"
            return [f"the old version reads {value}{through}, which also changed"]
    return []


def _effects(
    fid: str, reach: Mapping[str, Refs], app: App, rules: Rules, calls: Callable[[str], str]
) -> list[str]:
    own = {name.partition(".")[0] for name in app.modules}

    def refuses(dotted: str) -> str | None:
        if dotted.partition(".")[0] in own:
            return f"uses {dotted}, which is not in the files that could be read"
        return rules.refuses(dotted)

    for name, refs in reach.items():
        refused = map(refuses, sorted(refs.external))
        problem = next((p for p in (*sorted(refs.effects), *refused) if p), None)
        if problem:
            return [problem if name == fid else f"{calls(name)}, which {problem}"]
    return []


def _calls(app: App, both: Mapping[str, Refs], fid: str, goal: str) -> str:
    """How `fid` gets to `goal`, for a reason that a person can check."""
    chain, certain = app.path(both[fid], goal, both)
    through = f" (through {', '.join(chain[:-1])})" if len(chain) > 1 else ""
    return f"{'calls' if certain else 'may call'} {goal}{through}"


def _cached_callers(app: App, changed: dict[str, Change], both: dict[str, Refs]) -> None:
    """A cache above a changed function would hand one version's result to the other."""
    for name, module in app.modules.items():
        for function in module.functions.values():
            fid = f"{name}:{function.qualname}"
            if fid in changed or not any(
                "cache" in ast.unparse(d).lower() for d in function.node.decorator_list
            ):
                continue
            for reached in app.reachable(app.refs(fid), both):
                if reached in changed:
                    reason = f"is called by {fid}, which caches its result"
                    if reason not in changed[reached].reasons:
                        changed[reached].reasons.append(reason)


def _group(plan: Plan, reach: dict[str, set[str]]) -> None:
    """Functions that can reach each other are promoted together."""
    supported = {c.id: c for c in plan.on_probation}
    parent = {fid: fid for fid in supported}

    def find(x: str) -> str:
        while parent[x] != x:
            x = parent[x]
        return x

    for fid in supported:
        for other in reach[fid]:
            if other in supported:
                parent[find(fid)] = find(other)
    members: dict[str, list[str]] = {}
    for fid in sorted(supported):
        members.setdefault(find(fid), []).append(fid)
    plan.groups = {}
    for ids in members.values():
        gid = group_id([(i, supported[i].old, supported[i].new) for i in ids])
        plan.groups[gid] = ids
        for fid in ids:
            supported[fid].group = gid


def _keep_ai_changes(repo: Repo, plan: Plan) -> None:
    """Drop changes that no AI-marked commit touched."""
    kept = []
    for change in plan.changes:
        node = change.new.node
        commits = {c.sha: c for c in repo.commits(plan.base, plan.head, change.path)}
        touched = repo.last_commits(
            plan.base, plan.head, change.path, node.lineno, node.end_lineno or node.lineno
        )
        # A change that only removed lines leaves nothing to blame: consider every commit.
        relevant = [commits[s] for s in touched if s in commits] or list(commits.values())
        if any(c.by_ai for c in relevant):
            kept.append(change)
        else:
            plan.skipped.append(change.id)
    plan.changes = kept
