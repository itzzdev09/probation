"""Turn a mismatch into something a person can read, group and store.

A mismatch becomes a set of `Finding`s. Their signatures decide the cluster: where the
values differ, their types, and how they relate. Values themselves are never part of a
signature, and are only stored when full capture is on.
"""

from __future__ import annotations

import ast
import datetime as dt
import hashlib
import hmac
import re
import types
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from decimal import Decimal
from fractions import Fraction
from typing import Any

from .compare import Diff, Path, compare, viewed
from .context import inspecting
from .effects.tape import EffectDiff
from .errors import ShadowAbort, SnapshotError
from .snapshot import exception_fields

_MAX_FINDINGS = 5
_MAX_ITEMS = 8
_INSTEAD = "made instead of "


@dataclass(slots=True)
class Failure:
    """An exception a version raised, without its traceback."""

    kind: str
    args: Any  # and public attributes: HTTPException(status_code=404) has no args

    @classmethod
    def of(cls, exc: BaseException) -> Failure:
        details: Any = viewed(exc)
        if details is exc:
            state = {k: v for k, v in vars(exc).items() if not k.startswith("_")}
            for name, value in exception_fields(exc).items():
                if value is not None and all(value is not arg for arg in exc.args):
                    state[name] = value  # OSError.filename, for one, is not among its args
            custom = state and isinstance(type(exc).__init__, types.FunctionType)
            # A custom exception's args only show how it was called: E(404) or E(status=404).
            details = (_message(exc) if custom else exc.args, state) if state else exc.args
        return cls(f"{type(exc).__module__}.{type(exc).__qualname__}", details)


def _message(exc: BaseException) -> Any:
    try:
        with inspecting(SnapshotError):
            return str(exc)
    except Exception:
        return exc.args


@dataclass(slots=True)
class Outcome:
    """Everything one version did with one input."""

    result: Any = None
    failure: Failure | None = None
    arguments: Any = None  # after the call: {name: value}
    effect: EffectDiff | None = None  # difference from the tape; replays only
    timed_out: bool = False
    blocked: str | None = None
    lines: set[tuple[str, int, int]] = field(default_factory=set)


@dataclass(frozen=True, slots=True)
class Finding:
    where: str
    path: Path
    relation: str
    old: Any = None
    new: Any = None
    valued: bool = True  # old and new hold values worth showing


def findings(old: Outcome, new: Outcome, tolerance: float) -> list[Finding]:
    """How `new` differs from `old`. Raises `Incomparable` if that can't be decided."""
    late = new if new.timed_out else old if old.timed_out else None
    if late is not None:
        who = "new" if late is new else "old"
        return [Finding("time", (), f"{who} version ran past the time limit", valued=False)]
    effect = new.effect or old.effect
    if effect is not None:
        return _effect_findings(effect, reverse=new.effect is None)
    if old.failure is not None or new.failure is not None:
        return _failure_findings(old, new) or _value_findings("arguments", old, new, tolerance)
    return _value_findings("result", old, new, tolerance) + _value_findings(
        "arguments", old, new, tolerance
    )


def _value_findings(where: str, old: Outcome, new: Outcome, tolerance: float) -> list[Finding]:
    a, b = (old.result, new.result) if where == "result" else (old.arguments, new.arguments)
    return [_from_diff(where, d) for d in compare(a, b, tolerance=tolerance)]


def _from_diff(where: str, d: Diff) -> Finding:
    if d.kind == "missing":
        return Finding(where, d.path, f"missing ({_type(d.old)})", d.old, None)
    if d.kind == "extra":
        return Finding(where, d.path, f"added ({_type(d.new)})", None, d.new)
    if d.kind == "length":
        change = len(d.new) - len(d.old)
        size = "one item" if abs(change) == 1 else "several items"
        return Finding(
            where, d.path, f"{size} {'more' if change > 0 else 'fewer'}", d.old, d.new
        )  # fmt: skip
    return Finding(where, d.path, relation(d.old, d.new), d.old, d.new)


def _failure_findings(old: Outcome, new: Outcome) -> list[Finding]:
    a, b = old.failure, new.failure
    if a is None:
        assert b is not None
        return [Finding("error", (), f"new version raises {b.kind}", None, b.args)]
    if b is None:
        return [Finding("error", (), f"new version no longer raises {a.kind}", a.args, None)]
    if a.kind != b.kind:
        return [Finding("error", (), f"raises {b.kind} instead of {a.kind}", a.args, b.args)]
    diffs = compare(a.args, b.args)
    return [Finding("error", (), f"{a.kind} with different details", a.args, b.args)][: len(diffs)]


def _effect_findings(effect: EffectDiff, *, reverse: bool) -> list[Finding]:
    kind = effect.kind
    if reverse:  # the new version served and was recorded; the old one was replayed
        kind = {"extra": "missing", "missing": "extra"}.get(kind, kind)
    if kind == "different" and effect.diffs:
        out = [_from_diff(f"call {effect.label}", d) for d in effect.diffs]
        if reverse:
            out = [Finding(f.where, f.path, _swap(f), f.new, f.old) for f in out]
        return out
    if kind == "different":
        first, second = effect.expected, effect.label
        if reverse:
            first, second = second, first or ""
        return [Finding(f"call {second}", (), f"{_INSTEAD}{first}", valued=False)]
    text = "made by the new version only" if kind == "extra" else "no longer made"
    return [Finding(f"call {effect.label}", (), text, valued=False)]


def _swap(f: Finding) -> str:
    if f.relation.startswith("missing") or f.relation.startswith("added"):
        value = f.old if f.new is None else f.new
        return f"{'added' if f.relation.startswith('missing') else 'missing'} ({_type(value)})"
    if "item" in f.relation:
        words = f.relation.rsplit(" ", 1)
        return f"{words[0]} {'fewer' if words[1] == 'more' else 'more'}"
    return relation(f.new, f.old)


# -- relations ---------------------------------------------------------------------

_NUMBERS = (int, float, Decimal, Fraction)


def _is_number(x: Any) -> bool:
    return isinstance(x, _NUMBERS) and not isinstance(x, bool)


def _type(x: Any) -> str:
    return "None" if x is None else type(x).__name__


def relation(old: Any, new: Any) -> str:
    """Describe how two different values relate, without revealing either."""
    if _is_number(old) and _is_number(new):
        return _number_relation(old, new)
    if old is None or new is None or type(old) is not type(new):
        return f"{_type(old)} became {_type(new)}"
    if isinstance(old, bool):
        return f"{old} became {new}"
    if isinstance(old, str):
        if old.casefold() == new.casefold():
            return "text differs only in case"
        if "".join(old.split()) == "".join(new.split()):
            return "text differs only in spaces"
        if not old or not new:
            return "text was empty" if not old else "text became empty"
        return "different text"
    if isinstance(old, dt.datetime):
        return _datetime_relation(old, new)
    if isinstance(old, dt.date | dt.timedelta):
        return f"{type(old).__name__} {'later' if new > old else 'earlier'}"
    return f"different {type(old).__name__}"


def _number_relation(old: Any, new: Any) -> str:
    a, b = _fraction(old), _fraction(new)
    kinds = "" if type(old) is type(new) else f"{_type(old)} became {_type(new)}, "
    if a is None or b is None:
        return f"{kinds}not a finite number"
    if a == b:
        return f"{kinds}same value, different form" if not kinds else f"{kinds}same value"
    direction = "larger" if b > a else "smaller"
    if a == 0:
        return f"{kinds}{direction}, was zero"
    small = abs(b - a) <= abs(a) / 100
    return f"{kinds}{direction}, {'within 1%' if small else 'by more than 1%'}"


def _fraction(x: Any) -> Fraction | None:
    try:
        return Fraction(x)
    except (ValueError, OverflowError):
        return None


def _datetime_relation(old: dt.datetime, new: dt.datetime) -> str:
    if (old.tzinfo is None) != (new.tzinfo is None):
        return "datetime lost its time zone" if new.tzinfo is None else "datetime got a time zone"
    if old == new:
        return "same moment, different time zone"
    direction = "later" if new > old else "earlier"
    seconds = abs((new - old).total_seconds())
    if seconds % 3600 == 0 and seconds <= 14 * 3600:
        return f"datetime {direction} by whole hours"
    return f"datetime {direction}"


_SQL = frozenset({"call", "postgres", "commit", "rollback"})  # words of our own


# -- redaction ---------------------------------------------------------------------


class Describer:
    """Renders findings, showing only what is already public in the source code."""

    def __init__(self, key: bytes, words: Iterable[str], *, full: bool = False) -> None:
        self.key = key
        self.words = frozenset(words)
        self.full = full

    def signature(self, items: list[Finding]) -> list[str]:
        """Sorted, value-free lines that identify the kind of mismatch."""
        lines = {f"{self.place(f)}: {self.what(f)}" for f in items}
        return sorted(lines)[:_MAX_FINDINGS]

    def place(self, f: Finding) -> str:
        where = self.label(f.where)
        if f.path:
            where += (" " if f.where.startswith("call ") else "") + self.path(f.path)
        return where

    def what(self, f: Finding) -> str:
        if f.relation.startswith(_INSTEAD):
            other = self.label(f"call {f.relation.removeprefix(_INSTEAD)}")
            return _INSTEAD + other.removeprefix("call ")
        return f.relation

    def path(self, path: Path) -> str:
        out = ""
        for kind, name in path:
            if kind == "attr":
                out += f".{name}"
            elif kind == "index":
                out += "[*]"
            else:
                shown = isinstance(name, str) and (self.full or name in self.words)
                out += f"[{name!r}]" if shown else "[*]"
        return out

    def label(self, label: str) -> str:
        """Hide parts of URLs and SQL that don't appear in the source: they may be data."""
        if label.startswith("call postgres: "):
            known = self.words | _SQL
            return re.sub(r"[^\W\d]\w*", lambda m: m[0] if m[0] in known else "?", label)
        match = re.match(r"(call \w+ \w+://[^/ ]+)(/.*)?$", label)
        if match is None or match[2] is None:
            return label
        parts = [p if not p or p == "*" or p in self.words else "*" for p in match[2].split("/")]
        return match[1] + "/".join(parts)

    def example(self, items: list[Finding], arguments: Any) -> dict[str, Any]:
        shown = []
        for f in items[:_MAX_FINDINGS]:
            entry = {"where": self.place(f), "what": self.what(f)}
            if f.valued:
                entry |= {"old": self.render(f.old), "new": self.render(f.new)}
                if _is_number(f.old) and _is_number(f.new):
                    entry["by"] = _rough_difference(f.old, f.new)
            shown.append(entry)
        inputs = {name: self.render(value) for name, value in arguments.items()}
        return {"differences": shown, "input": inputs}

    def render(self, x: Any, depth: int = 2) -> str:
        if self.full:
            try:
                text = repr(x)
            except (Exception, ShadowAbort):  # the application's code
                text = f"{_type(x)}, whose repr fails"
            return text if len(text) <= 300 else text[:297] + "..."
        if x is None or isinstance(x, bool):
            return repr(x)
        if _is_number(x):
            return _render_number(x)
        if isinstance(x, str | bytes):
            return f"{_type(x)} of {len(x)} (#{self.hash(x)})"
        if isinstance(x, dt.datetime):
            return f"datetime ({'naive' if x.tzinfo is None else 'with time zone'})"
        if isinstance(x, Mapping):
            if depth == 0 or not x:
                return f"{_type(x)} of {len(x)}"
            parts = [
                f"{self.key_name(k)}: {self.render(v, depth - 1)}"
                for k, v in list(x.items())[:_MAX_ITEMS]
            ]
            return "{" + ", ".join(parts) + (", ..." if len(x) > _MAX_ITEMS else "") + "}"
        if isinstance(x, list | tuple | set | frozenset):
            if depth == 0 or not x:
                return f"{_type(x)} of {len(x)}"
            return f"{_type(x)} of {len(x)}, first: {self.render(next(iter(x)), depth - 1)}"
        if viewed(x) is not x:
            return _type(x)  # a live handle, such as a client: its attributes tell nothing
        state = getattr(x, "__dict__", None)
        if state and depth:
            parts = [
                f"{k}={self.render(v, depth - 1)}" for k, v in list(state.items())[:_MAX_ITEMS]
            ]
            return f"{_type(x)}({', '.join(parts)})"
        return _type(x)

    def key_name(self, key: Any) -> str:
        """A key that is a literal in the source is a field name; any other may be data."""
        return key if isinstance(key, str) and key in self.words else "*"

    def hash(self, x: str | bytes) -> str:
        data = x.encode("utf-8", "replace") if isinstance(x, str) else x
        return hmac.new(self.key, data, hashlib.sha256).hexdigest()[:6]


def _render_number(x: Any) -> str:
    value = _fraction(x)
    if value is None:
        return f"{_type(x)} (not finite)"
    if value == 0:
        return f"{_type(x)} 0"
    digits = len(str(int(abs(value))))
    places = ""
    if isinstance(x, Decimal):
        exponent = x.as_tuple().exponent
        places = f", {max(0, -int(exponent))} places"
    sign = "negative, " if value < 0 else ""
    return f"{_type(x)} ({sign}{digits} digit{'s' * (digits > 1)}{places})"


def _rough_difference(old: Any, new: Any) -> str:
    a, b = _fraction(old), _fraction(new)
    if a is None or b is None:
        return "unknown"
    return f"about {float(b - a):+.1g}"


def measure(x: Any, limit: int = 10_000) -> int:
    """Rough size of a value, used to keep the smallest example of each cluster."""
    size, todo, seen = 0, [x], set()
    while todo and size < limit:
        item = todo.pop()
        size += 1
        if id(item) in seen:
            continue
        seen.add(id(item))
        if isinstance(item, str | bytes):
            size += len(item) // 8
        elif isinstance(item, Mapping):
            todo.extend(item.values())
        elif isinstance(item, list | tuple | set | frozenset):
            todo.extend(item)
        elif hasattr(item, "__dict__") and not isinstance(item, type):
            todo.extend(vars(item).values())
    return size


def words_in(source: str) -> set[str]:
    """String literals in a source file, whole and split into words."""
    found: set[str] = set()
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return found
    for node in ast.walk(tree):
        if isinstance(node, ast.Constant) and isinstance(node.value, str) and len(node.value) < 500:
            found.add(node.value)
            found.update(re.findall(r"[A-Za-z_][\w-]*", node.value))
        elif isinstance(node, ast.arg | ast.keyword) and node.arg:
            found.add(node.arg)
    return found


def cluster_id(group: str, member: str, signature: list[str]) -> str:
    text = "\n".join([group, member, *signature])
    return hashlib.sha256(text.encode()).hexdigest()[:10]
