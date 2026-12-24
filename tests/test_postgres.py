"""psycopg against a real server: statements reach it once, from the served version only."""

from __future__ import annotations

import asyncio
import datetime as dt
import importlib
import json
import os
import sys
import uuid
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import pytest

import probation

from .conftest import group, summaries

psycopg = pytest.importorskip("psycopg")
psycopg_pool = pytest.importorskip("psycopg_pool")
URL = os.environ.get("DATABASE_URL", "")
pytestmark = pytest.mark.skipif(not URL, reason="needs DATABASE_URL")


class Table:
    """A table of its own for each test, and a connection to look at it."""

    def __init__(self, db: Any) -> None:
        self.db = db
        self.name = f"t_{uuid.uuid4().hex[:12]}"
        db.execute(
            f"CREATE TABLE {self.name} (id serial PRIMARY KEY, n int UNIQUE, at timestamptz)"
        )

    @property
    def rows(self) -> list[int]:
        return [r[0] for r in self.db.execute(f"SELECT n FROM {self.name} ORDER BY id")]


@pytest.fixture
def table() -> Iterator[Table]:
    with psycopg.connect(URL, autocommit=True) as db:
        one = Table(db)
        yield one
        db.execute(f"DROP TABLE {one.name}")


@pytest.fixture
def conn() -> Iterator[Any]:
    with psycopg.connect(URL) as one:
        yield one


def compared(run: Any, name: str = "new") -> tuple[int, int, int]:
    run.drain()
    row = group(run, name).row
    return row.matched, row.mismatched, row.inconclusive


def insert(table: Table) -> str:
    return f"INSERT INTO {table.name} (n) VALUES (%s)"


def test_statements_reach_the_server_once(start: Any, table: Table, conn: Any) -> None:
    add, count = insert(table), f"SELECT count(*) FROM {table.name}"

    def old(db: Any, n: int) -> int:
        with db.cursor() as cursor:
            cursor.execute(add, (n,))
            cursor.execute(count)
            total = cursor.fetchone()[0]
        db.commit()
        return int(total)

    @probation.trial(old=old)
    def new(db: Any, n: int) -> int:
        db.execute(add, [n] and (n,))
        (total,) = db.execute(count).fetchone()
        db.commit()
        return int(total)

    run = start(packages=["tests"])
    assert [new(conn, n) for n in range(5)] == [1, 2, 3, 4, 5]
    assert compared(run) == (5, 0, 0)
    assert table.rows == [0, 1, 2, 3, 4]


def test_extra_write_on_an_open_shared_connection(start: Any, table: Table, conn: Any) -> None:
    conn.execute("SELECT 1")  # the connection is open and in a transaction already
    add = insert(table)

    def old(n: int) -> None:
        conn.execute(add, (n,))
        conn.commit()

    @probation.trial(old=old)
    def new(n: int) -> None:
        conn.execute(add, (n,))
        conn.commit()
        conn.execute(add, (n + 100,))
        conn.commit()

    run = start(packages=["tests"])
    new(1)
    assert compared(run) == (0, 1, 0)
    assert table.rows == [1]
    assert "made by the new version only" in summaries(run)[0]


CHANGES: list[tuple[Callable[..., Any], Callable[..., Any], str]] = [
    (lambda c, s: (c.execute(s, (1,)), c.commit())[1], lambda c, s: c.execute(s, (1,)) and None,
     "commit: no longer made"),
    (lambda c, s: (c.execute(s, (1,)), c.commit())[1], lambda c, s: (c.execute(s, (2,)),
     c.commit())[1], "larger"),
    (lambda c, s: (c.execute(s, (1,)), c.commit())[1], lambda c, s: (c.execute(s, (1,)),
     c.rollback())[1], "made instead of"),
    (lambda c, s: c.execute("SELECT 1").fetchone(), lambda c, s: c.execute("SELECT 2").fetchone(),
     "SELECT"),
]  # fmt: skip


@pytest.mark.parametrize(("before", "after", "words"), CHANGES)
def test_changed_statements(
    start: Any, table: Table, conn: Any, before: Any, after: Any, words: str
) -> None:
    add = insert(table)

    def old(db: Any) -> Any:
        return before(db, add)

    @probation.trial(old=old)
    def new(db: Any) -> Any:
        return after(db, add)

    run = start(packages=["tests"])
    new(conn)
    assert compared(run) == (0, 1, 0)
    assert words in summaries(run)[0]
    conn.rollback()
    assert table.rows in ([1], [])


def test_data_in_statements_is_not_stored(start: Any, conn: Any) -> None:
    secret = "".join(chr(ord(c) + 1) for c in "bmjdf")  # not a word in this file

    def old() -> None:
        conn.execute(f"SELECT 1 AS {secret} WHERE '{secret}' = 'x' AND 77 = 78")

    @probation.trial(old=old)
    def new() -> None:
        conn.execute(f"SELECT 2 AS {secret} WHERE '{secret}' = 'x' AND 77 = 78")

    run = start(packages=["tests"])
    new()
    assert compared(run) == (0, 1, 0)
    (cluster,) = run.store.clusters()
    assert "SELECT ? AS ? WHERE ? = ? AND ? = ?" in cluster.summary
    assert secret not in json.dumps(cluster.example) + cluster.summary


def test_composed_queries(start: Any, table: Table, conn: Any) -> None:
    sql = psycopg.sql
    query = sql.SQL("INSERT INTO {} (n) VALUES ({})")

    def old(n: int) -> None:
        conn.execute(query.format(sql.Identifier(table.name), sql.Literal(n)))

    @probation.trial(old=old)
    def new(n: int) -> None:
        conn.execute(query.format(sql.Identifier(table.name), sql.Literal(n + (n == 2))))

    run = start(packages=["tests"])
    for n in (1, 2, 7):
        new(n)
    assert compared(run) == (2, 1, 0)
    conn.commit()
    assert table.rows == [1, 2, 7]


TEMPLATES = """
def old(db, n, name):
    return db.execute(t"SELECT {name}::text WHERE {n} > 0").fetchone()[0]

def same(db, number, name):
    return db.execute(t"SELECT  {str(name)}::text  WHERE {number} > 0").fetchone()[0]

def other(db, n, name):
    return db.execute(t"SELECT {name + '!' * n}::text WHERE {n} > 0").fetchone()[0]
"""


@pytest.mark.skipif(sys.version_info < (3, 14), reason="template strings are new in 3.14")
def test_template_strings(
    start: Any, conn: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "templates_314.py").write_text(TEMPLATES, encoding="utf-8")
    monkeypatch.syspath_prepend(str(tmp_path))
    queries = importlib.import_module("templates_314")
    probation.trial(old=queries.old)(queries.same)
    probation.trial(old=queries.old)(queries.other)
    run = start(packages=["templates_314"])
    assert queries.same(conn, 1, "O'Brien") == queries.other(conn, 1, "O'Brien") == "O'Brien"
    assert compared(run, "same") == (1, 0, 0)
    assert compared(run, "other") == (0, 1, 0)
    (cluster,) = run.store.clusters()
    assert "SELECT {}::text WHERE {} > ?" in cluster.summary
    assert "Brien" not in cluster.summary + json.dumps(cluster.example)


def test_huge_results_are_inconclusive_for_that_call_only(start: Any, conn: Any) -> None:
    def old(n: int) -> int:
        return len(conn.execute("SELECT generate_series(1, %s)", (n,)).fetchall())

    @probation.trial(old=old)
    def new(n: int) -> int:
        return len(list(conn.execute("SELECT generate_series(1, %s)", (n,))))

    run = start(packages=["tests"])
    assert [new(60_000), new(10)] == [60_000, 10]
    assert compared(run) == (1, 0, 1)


@pytest.mark.parametrize(
    ("a", "b", "same"),
    [
        ("SELECT 1  WHERE 'x' <> 'y'", "SELECT 1\n  WHERE 'x' <> 'y'", True),
        ("SELECT 'a  b'", "SELECT 'a b'", False),
        ("SELECT 'it''s  ' ,1", "SELECT 'it''s ' ,1", False),
        ('SELECT 1 AS "a  b"', 'SELECT 1 AS "a b"', False),
        ("SELECT 1 -- one\n+ 1", "SELECT 1 -- one + 1", False),
    ],
)
def test_reflowed_statements(a: str, b: str, same: bool) -> None:
    from probation.effects.postgres import _text

    assert (_text(a) == _text(b)) is same


def test_going_around_the_cursor(start: Any, table: Table, conn: Any) -> None:
    statement = f"INSERT INTO {table.name} (n) VALUES (7); COMMIT"

    def old(db: Any) -> int:
        return 1

    @probation.trial(old=old)
    def new(db: Any) -> int:
        db.pgconn.exec_(statement.encode())
        return 1

    run = start(packages=["tests"])
    assert new(conn) == 1
    assert compared(run) == (0, 0, 1)
    assert "libpq exec_" in group(run, "new").row.held
    assert table.rows == []


def test_transactions(start: Any, table: Table, conn: Any) -> None:
    add = insert(table)

    def old(n: int) -> None:
        with conn.transaction():
            conn.execute(add, (n,))
            with conn.transaction():
                conn.execute(add, (n + 10,))

    @probation.trial(old=old)
    def new(n: int) -> None:
        with conn.transaction():
            for value in (n, n + 10):
                with conn.transaction() if value > n else conn.cursor():
                    conn.execute(add, (value,))

    run = start(packages=["tests"])
    new(1)
    assert compared(run) == (1, 0, 0)
    conn.commit()
    assert table.rows == [1, 11]


def test_lost_transaction_is_caught(start: Any, table: Table, conn: Any) -> None:
    conn.autocommit = True
    add = insert(table)

    def old(n: int) -> None:
        with conn.transaction():
            conn.execute(add, (n,))

    @probation.trial(old=old)
    def new(n: int) -> None:
        conn.execute(add, (n,))

    run = start(packages=["tests"])
    new(1)
    assert compared(run) == (0, 1, 0)
    assert table.rows == [1]


def test_errors_are_replayed(start: Any, table: Table) -> None:
    add = insert(table)
    table.db.execute(add, (1,))
    db = table.db

    def old(n: int) -> str:
        try:
            db.execute(add, (n,))
        except psycopg.errors.UniqueViolation as exc:
            return str(exc.sqlstate)
        return "ok"

    @probation.trial(old=old)
    def new(n: int) -> str:
        try:
            db.execute(add, (n,))
            return "ok"
        except psycopg.IntegrityError as exc:
            return str(exc.sqlstate)

    def old_raising(n: int) -> None:
        db.execute(add, (n,))

    @probation.trial(old=old_raising)
    def raising(n: int) -> None:
        db.execute(add, (n + 0,))

    run = start(packages=["tests"])
    assert new(1) == "23505"
    assert new(2) == "ok"
    with pytest.raises(psycopg.errors.UniqueViolation):
        raising(1)
    assert compared(run) == (2, 0, 0)
    assert compared(run, "raising") == (1, 0, 0)
    assert table.rows == [1, 2]


def test_values_keep_their_types_and_time_zone(start: Any, table: Table) -> None:
    moment = dt.datetime(2026, 3, 1, 12, tzinfo=dt.UTC)
    save = f"INSERT INTO {table.name} (n, at) VALUES (%s, %s)"
    find = f"SELECT n, at, 1.50::numeric AS price, '{{1,2}}'::int[] AS xs FROM {table.name}"
    dict_row = psycopg.rows.dict_row
    with psycopg.connect(URL, row_factory=dict_row, options="-c timezone=Asia/Kolkata") as db:

        def old(n: int) -> Any:
            db.execute(save, (n, moment))
            return db.execute(find).fetchall()

        @probation.trial(old=old)
        def new(n: int) -> Any:
            db.execute(save, (n, moment))
            return list(db.execute(find))

        run = start(packages=["tests"])
        (row,) = new(4)
        assert row["at"].utcoffset() == dt.timedelta(hours=5, minutes=30)
        assert compared(run) == (1, 0, 0)


def test_many_rows_from_a_generator(start: Any, table: Table, conn: Any) -> None:
    add = insert(table)

    def old(ns: list[int]) -> int:
        with conn.cursor() as cursor:
            cursor.executemany(add, ((n,) for n in ns))
            return int(cursor.rowcount)

    @probation.trial(old=old)
    def new(ns: list[int]) -> int:
        with conn.cursor() as cursor:
            cursor.executemany(add, [(n,) for n in ns])
            return int(cursor.rowcount)

    run = start(packages=["tests"])
    assert new([1, 2, 3]) == 3
    assert compared(run) == (1, 0, 0)
    conn.commit()
    assert table.rows == [1, 2, 3]


def test_copy_is_not_shadowed(start: Any, table: Table, conn: Any) -> None:
    copy = f"COPY {table.name} (n) FROM STDIN"

    def old() -> None:
        with conn.cursor() as cursor, cursor.copy(copy) as out:
            out.write_row((5,))

    @probation.trial(old=old)
    def new() -> None:
        with conn.cursor() as cursor, cursor.copy(copy) as out:
            out.write_row((5,))

    run = start(packages=["tests"])
    new()
    assert compared(run) == (0, 0, 1)
    conn.commit()
    assert table.rows == [5]


def test_pool_and_connect(start: Any, table: Table) -> None:
    add = insert(table)
    with psycopg_pool.ConnectionPool(URL, min_size=1, max_size=2) as pool:

        def old(n: int) -> None:
            with pool.connection() as db:
                db.execute(add, (n,))
            with psycopg.connect(URL) as db:
                db.execute(add, (n + 10,))

        @probation.trial(old=old)
        def new(n: int) -> None:
            with pool.connection() as db, db.cursor() as cursor:
                cursor.execute(add, (n,))
            with psycopg.connect(URL) as db:
                db.execute(add, (n + 10,))

        run = start(packages=["tests"])
        for n in range(4):
            new(n)
        assert compared(run) == (4, 0, 0)
        assert table.rows == [0, 10, 1, 11, 2, 12, 3, 13]
        assert pool.get_stats()["requests_num"] == 4  # none of them from a shadow run


def test_shadow_code_cannot_close_a_live_pool(start: Any) -> None:
    with psycopg_pool.ConnectionPool(URL, min_size=1) as pool:

        def old() -> int:
            return 1

        @probation.trial(old=old)
        def new() -> int:
            pool.close()
            return 1

        run = start(packages=["tests"])
        new()
        assert compared(run) == (0, 0, 1)
        assert not pool.closed
        with pool.connection() as db:
            assert db.execute("SELECT 1").fetchone() == (1,)


def test_async_connections_and_pool(start: Any, table: Table) -> None:
    add, find = insert(table), f"SELECT n FROM {table.name} WHERE n = %s"

    async def old(pool: Any, n: int) -> Any:
        async with pool.connection() as db:
            await db.execute(add, (n,))
            found = await db.execute(find, (n,))
            return await found.fetchone()

    @probation.trial(old=old)
    async def new(pool: Any, n: int) -> Any:
        async with pool.connection() as db, db.cursor() as cursor, db.transaction():
            await cursor.execute(add, (n,))
            await cursor.execute(find, (n,))
            return await cursor.fetchone()

    async def main() -> list[Any]:
        async with psycopg_pool.AsyncConnectionPool(URL, min_size=1, max_size=3) as pool:
            return list(await asyncio.gather(*(new(pool, n) for n in range(6))))

    run = start(packages=["tests"])
    loop = asyncio.SelectorEventLoop if sys.platform == "win32" else None
    assert asyncio.run(main(), loop_factory=loop) == [(n,) for n in range(6)]
    assert compared(run) == (6, 0, 0)
    assert sorted(table.rows) == list(range(6))
