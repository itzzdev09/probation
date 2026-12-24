"""psycopg 3 adapter, sync and async, including psycopg_pool.

A recorded statement keeps the `PGresult` objects it produced, and the rows as the live
connection decodes them (its time zone and loaders matter). The shadow cursor is a real
psycopg cursor loaded with both: row factories, `description`, `scroll` and iteration
all behave.

Shadow code never gets a live connection. It gets a *twin*: a real connection object
built around `_Detached`, which stands in for libpq and refuses to do anything.
"""

from __future__ import annotations

import contextlib
import copy
import re
from collections.abc import AsyncIterator, Callable, Iterator
from typing import Any
from weakref import WeakKeyDictionary

import psycopg
from psycopg import adapt, pq, sql

from ..compare import register_view
from ..context import Frame, Mode, bypass, effect_frame
from ..errors import SnapshotError, UncontrolledEffect
from ..snapshot import register_snapshot, snapshot
from . import guard
from .patching import Patcher
from .tape import Entry

_READ = re.compile(r"\s*(select|with|show|values|table)\b", re.IGNORECASE)
_NOT_READ = re.compile(
    r"\b(insert\s+into|update\s+\S+\s+set|delete\s+from|merge\s+into|for\s+(no\s+key\s+)?update"
    r"|for\s+(key\s+)?share|nextval|setval|pg_notify|pg_advisory\w*|pg_try_advisory\w*|dblink\w*"
    r"|set_config|lo_\w+|pg_terminate_backend|pg_cancel_backend)\b|\binto\s+\w+\s+from\b",
    re.IGNORECASE,
)
MAX_VALUES = 50_000  # per statement; decoding happens twice while recording
_LITERAL = re.compile(r"'(?:[^']|'')*'|\$\d+(?!\w)|\b\d+(?:\.\d+)?\b")


class _Detached:
    """Stands where a libpq connection would be. Knows its encoding and nothing else."""

    def __init__(self, encoding: str) -> None:
        self._encoding = encoding
        self.status = pq.ConnStatus.OK
        self.transaction_status = pq.TransactionStatus.IDLE
        self.notice_handler: Any = None
        self.notify_handler: Any = None

    def parameter_status(self, name: bytes) -> bytes | None:
        return b"UTF8" if name == b"client_encoding" else None

    def __getattr__(self, name: str) -> Any:
        if name.startswith("__"):
            raise AttributeError(name)
        what = f"libpq {name}"
        frame = effect_frame()
        if frame is not None and frame.replay is not None:
            frame.replay.block(what)
        raise UncontrolledEffect(what)


def _is_twin(connection: Any) -> bool:
    return isinstance(connection.__dict__.get("pgconn"), _Detached)


def _make_twin(cls: Any, source: Any = None) -> Any:
    """`source` must not be in use by another thread: this reads libpq state from it."""
    detached = _Detached("utf-8")
    if source is not None:
        detached._encoding = source.pgconn._encoding
    twin = cls(detached)
    if source is not None:
        twin._adapters = adapt.AdaptersMap(source.adapters)
        for name in ("row_factory", "cursor_factory", "server_cursor_factory", "_autocommit"):
            if name in source.__dict__:
                twin.__dict__[name] = source.__dict__[name]
    twin._pool = None  # psycopg warns about unclosed connections unless this is set
    return twin


def _per_connection(notes: dict[Any, Any], name: str) -> WeakKeyDictionary[Any, Any]:
    found: WeakKeyDictionary[Any, Any] = notes.setdefault(name, WeakKeyDictionary())
    return found


def _remember(frame: Frame, source: Any, connection: Any) -> None:
    """While recording, note what `connection` is like, so a replay needn't touch it."""
    assert frame.tape is not None
    templates = _per_connection(frame.tape.notes, "templates")
    if source not in templates:
        templates[source] = _make_twin(type(connection), connection)


def _twin_of(frame: Frame, connection: Any) -> Any:
    """The stand-in for a live connection that shadow code reached through a global."""
    assert frame.replay is not None
    twins = _per_connection(frame.replay.notes, "twins")
    if connection not in twins:
        template = _per_connection(frame.replay.tape.notes, "templates").get(connection)
        twins[connection] = _make_twin(type(connection), template)
    return twins[connection]


# -- describing statements ---------------------------------------------------------


def _text(query: Any) -> str:
    if isinstance(query, bytes):
        query = query.decode("utf-8", "replace")
    if isinstance(query, sql.Composable):
        query = _composed(query)
    if not isinstance(query, str):
        query = repr(query)
    return _reflowed(query)


def _split(query: Any, params: Any) -> tuple[str, Any]:
    """The text of a statement and the values that go with it."""
    if type(query).__name__ != "Template":
        return _text(query), params
    values: list[Any] = []
    return _reflowed(_template(query, values)), (values, params)


def _template(query: Any, values: list[Any]) -> str:
    """A template string, new in Python 3.14: t"... WHERE id = {number}"."""
    text = ""
    for part in query:
        if isinstance(part, str):
            text += part
        elif type(part.value) is type(query):
            text += _template(part.value, values)
        elif isinstance(part.value, sql.Composable):
            text += _composed(part.value)
        else:
            how = f":{part.format_spec}" if part.format_spec else ""
            text += "{" + (f"!{part.conversion}" if part.conversion else "") + how + "}"
            values.append(part.value)
    return text


def _reflowed(query: str) -> str:
    """Reflowing a statement is not a change, unless the spaces are inside quotes."""
    if "--" in query or "/*" in query or "$" in query:  # comments and dollar quotes: leave it
        return query
    # Every second piece is quoted.
    pieces = re.split(r"""('(?:[^']|'')*'|"(?:[^"]|"")*")""", query)
    pieces[::2] = [re.sub(r"\s+", " ", piece) for piece in pieces[::2]]
    return "".join(pieces).strip()


def _composed(part: Any) -> str:
    """Text of a composed query. Quoting for real needs a connection, which a replay lacks."""
    if isinstance(part, sql.SQL):
        return part._obj
    if isinstance(part, sql.Composed):
        return "".join(_composed(p) for p in part)
    if isinstance(part, sql.Identifier):
        return ".".join(f'"{name}"' for name in part._obj)
    return repr(part)


def _is_write(text: str) -> bool:
    return _READ.match(text) is None or _NOT_READ.search(text) is not None


def _label(text: str) -> str:
    short = " ".join(_LITERAL.sub("?", text).split())
    return f"postgres: {short[:200]}"


def _dirty(frame: Frame) -> WeakKeyDictionary[Any, Any]:
    """The connections whose open transaction has written something."""
    holder: Any = frame.replay if frame.mode is Mode.REPLAY else frame.tape
    return _per_connection(holder.notes, "dirty")


def _start(frame: Frame, cursor: Any, query: Any, params: Any, many: bool) -> Entry:
    text, params = _split(query, params)
    write = _is_write(text)
    if write:
        _dirty(frame)[cursor.connection] = True
    if frame.mode is Mode.REPLAY:
        assert frame.replay is not None
        return frame.replay.take("postgres", _label(text), (text, params, many), write=write)
    assert frame.tape is not None
    try:
        kept = snapshot(params)
    except SnapshotError as exc:
        frame.tape.spoil(f"postgres parameters: {exc}")
        kept = None
    return frame.tape.begin("postgres", _label(text), (text, kept, many), write=write)


class _Rows:
    """Takes the place of psycopg's `Transformer`: hands out rows that are already decoded."""

    def __init__(self, tables: list[tuple[Any, list[Any]]]) -> None:
        self.tables = tables
        self.rows: list[Any] = []

    def set_pgresult(self, result: Any, **_: Any) -> None:
        self.rows = next((rows for known, rows in self.tables if known is result), [])

    def load_row(self, row: int, make_row: Callable[[Any], Any]) -> Any:
        return make_row(self.rows[row]) if 0 <= row < len(self.rows) else None

    def load_rows(self, first: int, last: int, make_row: Callable[[Any], Any]) -> list[Any]:
        return [make_row(values) for values in self.rows[first:last]]


def _keep(frame: Frame, entry: Entry, cursor: Any) -> None:
    results = list(cursor._results)
    tables: list[tuple[Any, list[Any]]] = []
    if sum(r.ntuples * r.nfields for r in results) > MAX_VALUES:
        assert frame.tape is not None
        frame.tape.spoil("a postgres result was too large to keep")
    else:
        for i, result in enumerate(results):
            if len(results) > 1:
                cursor._select_current_result(i)
            rows = cursor._tx.load_rows(0, result.ntuples, tuple) if result.ntuples else []
            tables.append((result, rows))
        if len(results) > 1:
            cursor._select_current_result(0)
    entry.response = (tables, cursor._rowcount)
    entry.done = True


def _load(entry: Entry, cursor: Any, query: Any) -> Any:
    if entry.error is not None:
        raise copy.copy(entry.error).with_traceback(None)
    tables, rowcount = entry.response
    results = [result for result, _ in tables]
    cursor._reset()
    cursor._tx = _Rows([(result, snapshot(rows)) for result, rows in tables])
    if results:
        cursor._set_results(results)
    cursor._rowcount = rowcount
    cursor._last_query = query
    return cursor


def _boundary(frame: Frame, connection: Any, name: str) -> Entry | None:
    """A commit or rollback matters only if the transaction wrote something."""
    if not _dirty(frame).pop(connection, False):
        return None
    label = f"postgres: {name}"
    if frame.mode is Mode.REPLAY:
        assert frame.replay is not None
        return frame.replay.take("postgres", label, name, write=True)
    assert frame.tape is not None
    return frame.tape.begin("postgres", label, name, write=True)


def _done(entry: Entry | None, error: BaseException | None = None) -> None:
    if entry is not None:
        entry.error, entry.done = error, True


# -- patches -----------------------------------------------------------------------

_DENIED = ("pipeline", "notifies", "cancel", "cancel_safe", "tpc_begin", "tpc_prepare",
           "tpc_commit", "tpc_rollback", "tpc_recover")  # fmt: skip
_SETTINGS = ("set_autocommit", "set_isolation_level", "set_read_only", "set_deferrable",
             "_set_autocommit", "_set_isolation_level", "_set_read_only",
             "_set_deferrable")  # fmt: skip


def _patch_connection(patcher: Patcher, cls: Any, is_async: bool) -> None:
    def redirect(name: str) -> None:
        real = getattr(cls, name)

        def method(self: Any, *args: Any, **kwargs: Any) -> Any:
            frame = effect_frame()
            if frame is not None and not _is_twin(self):
                if frame.mode is Mode.REPLAY:
                    return getattr(_twin_of(frame, self), name)(*args, **kwargs)
                _remember(frame, self, self)
            return real(self, *args, **kwargs)

        method.__name__ = name
        patcher.set(cls, name, method)

    redirect("cursor")
    redirect("execute")
    for name in ("__aenter__", "__aexit__") if is_async else ("__enter__", "__exit__"):
        redirect(name)

    def deny(name: str) -> None:
        real = getattr(cls, name, None)
        if real is None:
            return

        def method(self: Any, *args: Any, **kwargs: Any) -> Any:
            guard.check(f"psycopg {name}")
            return real(self, *args, **kwargs)

        method.__name__ = name
        patcher.set(cls, name, method)

    for name in _DENIED:
        deny(name)

    def setting(name: str) -> None:
        real = getattr(cls, name, None)
        if real is None:
            return

        def method(self: Any, value: Any) -> Any:
            frame = effect_frame()
            if frame is None or frame.mode is Mode.RECORD:
                return real(self, value)
            twin = self if _is_twin(self) else _twin_of(frame, self)
            twin.__dict__[name.removeprefix("_").replace("set_", "_", 1)] = value
            return _nothing() if is_async else None

        method.__name__ = name
        patcher.set(cls, name, method)

    for name in _SETTINGS:
        setting(name)

    for name in ("commit", "rollback"):
        _patch_boundary(patcher, cls, name, is_async)
    _patch_close(patcher, cls, is_async)
    (_patch_async_transaction if is_async else _patch_transaction)(patcher, cls)


async def _nothing() -> None:
    return None


def _patch_boundary(patcher: Patcher, cls: Any, name: str, is_async: bool) -> None:
    real = getattr(cls, name)

    def replayed(frame: Frame, self: Any) -> None:
        connection = self if _is_twin(self) else _twin_of(frame, self)
        entry = _boundary(frame, connection, name)
        if entry is not None and entry.error is not None:
            raise copy.copy(entry.error).with_traceback(None)

    def method(self: Any) -> Any:
        frame = effect_frame()
        if frame is None:
            return real(self)
        if frame.mode is Mode.REPLAY:
            return replayed(frame, self)
        entry = _boundary(frame, self, name)
        try:
            with bypass():
                real(self)
        except BaseException as exc:
            _done(entry, exc)
            raise
        return _done(entry)

    async def async_method(self: Any) -> Any:
        frame = effect_frame()
        if frame is None:
            return await real(self)
        if frame.mode is Mode.REPLAY:
            return replayed(frame, self)
        entry = _boundary(frame, self, name)
        try:
            with bypass():
                await real(self)
        except BaseException as exc:
            _done(entry, exc)
            raise
        return _done(entry)

    patcher.set(cls, name, async_method if is_async else method)


def _patch_close(patcher: Patcher, cls: Any, is_async: bool) -> None:
    real = cls.close

    def close(self: Any) -> Any:
        frame = effect_frame()
        if frame is not None and frame.mode is Mode.REPLAY:
            twin = self if _is_twin(self) else _twin_of(frame, self)
            twin.pgconn.status = pq.ConnStatus.BAD
            twin._closed = True
            return _nothing() if is_async else None
        return real(self)

    patcher.set(cls, "close", close)


def _patch_transaction(patcher: Patcher, cls: Any) -> None:
    real = cls.transaction

    @contextlib.contextmanager
    def transaction(
        self: Any, savepoint_name: str | None = None, force_rollback: bool = False
    ) -> Iterator[Any]:
        frame = effect_frame()
        if frame is None:
            with real(self, savepoint_name, force_rollback) as tx:
                yield tx
            return
        connection = self
        if frame.mode is Mode.REPLAY:
            connection = self if _is_twin(self) else _twin_of(frame, self)
            context: Any = contextlib.nullcontext()
        else:
            context = real(self, savepoint_name, force_rollback)
        try:
            with context as tx:
                yield tx
        except psycopg.Rollback:
            _done(_boundary(frame, connection, "rollback"))
            if frame.mode is Mode.RECORD:
                raise
        except BaseException:
            _done(_boundary(frame, connection, "rollback"))
            raise
        else:
            _done(_boundary(frame, connection, "rollback" if force_rollback else "commit"))

    patcher.set(cls, "transaction", transaction)


def _patch_async_transaction(patcher: Patcher, cls: Any) -> None:
    real = cls.transaction

    @contextlib.asynccontextmanager
    async def transaction(
        self: Any, savepoint_name: str | None = None, force_rollback: bool = False
    ) -> AsyncIterator[Any]:
        frame = effect_frame()
        if frame is None:
            async with real(self, savepoint_name, force_rollback) as tx:
                yield tx
            return
        connection = self
        if frame.mode is Mode.REPLAY:
            connection = self if _is_twin(self) else _twin_of(frame, self)
            context: Any = contextlib.nullcontext()
        else:
            context = real(self, savepoint_name, force_rollback)
        try:
            async with context as tx:
                yield tx
        except psycopg.Rollback:
            _done(_boundary(frame, connection, "rollback"))
            if frame.mode is Mode.RECORD:
                raise
        except BaseException:
            _done(_boundary(frame, connection, "rollback"))
            raise
        else:
            _done(_boundary(frame, connection, "rollback" if force_rollback else "commit"))

    patcher.set(cls, "transaction", transaction)


def _patch_cursor(patcher: Patcher, cls: Any, is_async: bool) -> None:
    def statement(name: str, many: bool) -> None:
        real = getattr(cls, name)

        def check_twin(self: Any) -> None:
            if not _is_twin(self.connection):
                guard.check("a cursor created outside the function")

        def execute(self: Any, query: Any, params: Any = None, **options: Any) -> Any:
            frame = effect_frame()
            if frame is None:
                return real(self, query, params, **options)
            if many:
                params = list(params)  # an iterator can be read only once
            if frame.mode is Mode.REPLAY:
                check_twin(self)
                cursor = _load(_start(frame, self, query, params, many), self, query)
                return None if many else cursor
            entry = _start(frame, self, query, params, many)
            try:
                with bypass():
                    result = real(self, query, params, **options)
            except BaseException as exc:
                _done(entry, exc)
                raise
            _keep(frame, entry, self)
            return result

        async def async_execute(self: Any, query: Any, params: Any = None, **options: Any) -> Any:
            frame = effect_frame()
            if frame is None:
                return await real(self, query, params, **options)
            if many:
                params = list(params)
            if frame.mode is Mode.REPLAY:
                check_twin(self)
                cursor = _load(_start(frame, self, query, params, many), self, query)
                return None if many else cursor
            entry = _start(frame, self, query, params, many)
            try:
                with bypass():
                    result = await real(self, query, params, **options)
            except BaseException as exc:
                _done(entry, exc)
                raise
            _keep(frame, entry, self)
            return result

        patcher.set(cls, name, async_execute if is_async else execute)

    statement("execute", many=False)
    statement("executemany", many=True)
    for name in ("stream", "copy"):
        guard.guard_methods(patcher, cls, "psycopg cursor", (name,))


def _patch_connect(patcher: Patcher, cls: Any, is_async: bool) -> None:
    real = cls.connect.__func__

    def replayed(target: Any, kwargs: dict[str, Any]) -> Any:
        twin = _make_twin(target)
        _configure(twin, kwargs)
        return twin

    def connect(target: Any, *args: Any, **kwargs: Any) -> Any:
        frame = effect_frame()
        if frame is not None and frame.mode is Mode.REPLAY:
            return replayed(target, kwargs)
        with bypass():
            return real(target, *args, **kwargs)

    async def async_connect(target: Any, *args: Any, **kwargs: Any) -> Any:
        frame = effect_frame()
        if frame is not None and frame.mode is Mode.REPLAY:
            return replayed(target, kwargs)
        with bypass():
            return await real(target, *args, **kwargs)

    patcher.set(cls, "connect", classmethod(async_connect if is_async else connect))
    if not is_async:
        by_name = patcher.set(psycopg, "connect", cls.connect)
        patcher.rebind(by_name, cls.connect)


def _configure(twin: Any, kwargs: dict[str, Any]) -> None:
    if kwargs.get("row_factory") is not None:
        twin.row_factory = kwargs["row_factory"]
    if kwargs.get("cursor_factory") is not None:
        twin.cursor_factory = kwargs["cursor_factory"]
    twin.__dict__["_autocommit"] = bool(kwargs.get("autocommit", False))


def _patch_pool(patcher: Patcher, cls: Any, is_async: bool) -> None:
    real_get, real_put = cls.getconn, cls.putconn

    def borrow(self: Any, frame: Frame) -> Any:
        """A twin that behaves like one of the pool's connections."""
        assert frame.replay is not None
        template = _per_connection(frame.replay.tape.notes, "templates").get(self)
        twin = _make_twin(self.connection_class, template)
        if template is None:
            _configure(twin, self.kwargs if isinstance(self.kwargs, dict) else {})
        twin._pool = self
        return twin

    def remember(self: Any, frame: Frame | None, connection: Any) -> Any:
        if frame is not None:
            _remember(frame, self, connection)
        return connection

    def getconn(self: Any, *args: Any, **kwargs: Any) -> Any:
        frame = effect_frame()
        if frame is not None and frame.mode is Mode.REPLAY:
            return borrow(self, frame)
        with bypass():
            connection = real_get(self, *args, **kwargs)
        return remember(self, frame, connection)

    def putconn(self: Any, conn: Any) -> None:
        if not _is_twin(conn):
            with bypass():
                real_put(self, conn)

    async def async_getconn(self: Any, *args: Any, **kwargs: Any) -> Any:
        frame = effect_frame()
        if frame is not None and frame.mode is Mode.REPLAY:
            return borrow(self, frame)
        with bypass():
            connection = await real_get(self, *args, **kwargs)
        return remember(self, frame, connection)

    async def async_putconn(self: Any, conn: Any) -> None:
        if not _is_twin(conn):
            with bypass():
                await real_put(self, conn)

    guard.guard_methods(
        patcher, cls, "psycopg pool", ("open", "close", "resize", "drain", "check", "pop_stats")
    )
    patcher.set(cls, "getconn", async_getconn if is_async else getconn)
    patcher.set(cls, "putconn", async_putconn if is_async else putconn)


def _view(connection: Any) -> Any:
    return ("psycopg connection", bool(connection.autocommit))


def install(patcher: Patcher) -> None:
    register_view(psycopg.Error, lambda e: (e.args, e.sqlstate))
    for cls, is_async in ((psycopg.Connection, False), (psycopg.AsyncConnection, True)):
        _patch_connect(patcher, cls, is_async)
        _patch_connection(patcher, cls, is_async)
        copier: Callable[[Any], Any] = lambda c: _make_twin(type(c), c)  # noqa: E731
        register_snapshot(cls, copier)
        register_view(cls, _view)
    for cursor_cls, is_async in ((psycopg.Cursor, False), (psycopg.AsyncCursor, True)):
        _patch_cursor(patcher, cursor_cls, is_async)
        register_view(cursor_cls, lambda c: ("psycopg cursor", c.rowcount))
    for server_cls in (psycopg.ServerCursor, psycopg.AsyncServerCursor):
        # These fetch from the server as they go, so their results can't be replayed.
        guard.guard_methods(patcher, server_cls, "psycopg server cursor", ("execute",))
    try:
        import psycopg_pool
    except ImportError:
        return
    pools = ((psycopg_pool.ConnectionPool, False), (psycopg_pool.AsyncConnectionPool, True))
    for pool_cls, is_async in pools:
        _patch_pool(patcher, pool_cls, is_async)
        register_snapshot(pool_cls, lambda p: p)  # its getconn is redirected instead
        register_view(pool_cls, lambda p: ("psycopg pool", p.name))
