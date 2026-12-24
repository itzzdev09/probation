"""Does a mutant behave differently at all? Decided without any of probation's code.

The original and the mutant each serve the same long series of requests on their own
database and provider, with a stopped clock. Then we compare what every request returned,
what was sent to the provider, what ended up in the database, what the changed function
itself returned or raised, and which queries it made.
"""

from __future__ import annotations

import ast
import asyncio
import builtins
import functools
import hashlib
import inspect
import sys
import tempfile
from collections.abc import Callable
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from itertools import islice
from pathlib import Path
from typing import Any

NOW = datetime(2026, 3, 20, 10, 0, tzinfo=UTC)
REQUESTS = 3000
SEED = 77  # not a seed used on probation

# From what users would notice to what nobody would.
KINDS = ("visible", "inside", "queries")


def watched(source: str, name: str) -> str:
    """The module with a recorder around one function."""
    tree = ast.parse(source)
    *owner, last = name.split(".")
    body = tree.body
    if owner:
        body = next(n for n in body if isinstance(n, ast.ClassDef) and n.name == owner[0]).body
    for node in body:
        if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef) and node.name == last:
            node.decorator_list.append(ast.Name("__watch__", ast.Load()))
    return ast.unparse(ast.fix_missing_locations(tree)) + "\n"


def plain(value: Any) -> Any:
    """Data as text that is equal only for equal data."""
    if isinstance(value, dict):
        return {str(k): plain(v) for k, v in sorted(value.items(), key=lambda i: str(i[0]))}
    if isinstance(value, list | tuple):
        return [plain(v) for v in value]
    if value is None or isinstance(value, bool | int | float | str | Decimal | date | datetime):
        return f"{type(value).__name__} {value}"
    if isinstance(value, BaseException):
        return [type(value).__name__, plain(value.args), plain(vars(value))]
    if hasattr(value, "obj"):  # Jsonb
        return plain(value.obj)
    return type(value).__name__


def digest(value: Any) -> str:
    return hashlib.sha256(repr(value).encode()).hexdigest()[:16]


class Watcher:
    """Collects what happened during the current request."""

    def __init__(self) -> None:
        self.inside: list[Any] = []
        self.queries: list[Any] = []

    def decorate(self, function: Callable[..., Any]) -> Callable[..., Any]:
        def note(args: Any, kwargs: Any, outcome: Any) -> None:
            self.inside.append(plain([args, kwargs, outcome]))

        if inspect.iscoroutinefunction(function):

            @functools.wraps(function)
            async def watching(*args: Any, **kwargs: Any) -> Any:
                try:
                    result = await function(*args, **kwargs)
                except Exception as exc:
                    note(args, kwargs, exc)
                    raise
                note(args, kwargs, result)
                return result

            return watching

        @functools.wraps(function)
        def watch(*args: Any, **kwargs: Any) -> Any:
            try:
                result = function(*args, **kwargs)
            except Exception as exc:
                note(args, kwargs, exc)
                raise
            note(args, kwargs, result)
            return result

        return watch


def observe(
    files: dict[str, str], function: str, traffic: tuple[str, ...], file: str,
    reference: list[tuple[str, str, str]] | None = None,
) -> tuple[list[tuple[str, str, str]], dict[str, int]]:  # fmt: skip
    """Serve the requests. Returns a digest per request, and where it first left `reference`."""
    import psycopg

    from .harness import drive, running_service
    from .traffic import calls

    name = function.partition(".")[2]
    watcher = Watcher()
    builtins.__watch__ = watcher.decorate  # type: ignore[attr-defined]
    execute = psycopg.Cursor.execute

    def spying(self: Any, query: Any, params: Any = None, **options: Any) -> Any:
        watcher.queries.append([" ".join(str(query).split()), plain(params)])
        return execute(self, query, params, **options)

    seen: list[tuple[str, str, str]] = []
    first: dict[str, int] = {}
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as folder:
        root = Path(folder)
        for path, text in files.items():
            target = root / path
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(watched(text, name) if path == file else text, encoding="utf-8")
        with running_service(root, SEED, NOW) as (module, world, provider):
            clock = NOW

            class Stopped(datetime):
                @classmethod
                def now(cls, tz: Any = None) -> Any:
                    return clock.astimezone(tz)

            for loaded in [m for n, m in sys.modules.items() if n.startswith("billing.")]:
                if getattr(loaded, "datetime", None) is datetime:
                    loaded.datetime = Stopped
            psycopg.Cursor.execute = spying
            sent = 0

            def each(number: int, call: Any, answer: Any) -> bool:
                nonlocal clock, sent
                clock = NOW + timedelta(seconds=number)
                visible = [answer.status, answer.body, provider.log[sent:]]
                sent = len(provider.log)
                one = (digest(visible), digest(watcher.inside), digest(watcher.queries))
                watcher.inside.clear()
                watcher.queries.clear()
                seen.append(one)
                if reference is not None:
                    for kind, mine, theirs in zip(KINDS, one, reference[number - 1], strict=True):
                        if mine != theirs:
                            first.setdefault(kind, number)
                return "visible" not in first

            requests = islice(calls(world, SEED, traffic, True, NOW), REQUESTS)
            asyncio.run(drive(module.app, requests, REQUESTS, each))
            psycopg.Cursor.execute = execute
            with module.pool.connection() as conn:
                tables = [
                    plain(conn.execute(f"SELECT * FROM {table} ORDER BY id").fetchall())
                    for table in ("customers", "invoices", "payments")
                ]
            final = (digest(tables), "", "")
            if reference is not None and "visible" not in first and reference[-1] != final:
                first["visible"] = REQUESTS + 1
            seen.append(final)
    return seen, first
