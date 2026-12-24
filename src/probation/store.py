"""Shared state between workers.

`StateStore` is the interface; `SQLiteStore` implements it for one host. The rules that
matter for safety live inside the transactions here, not in the callers:

* a rollback is a column of its own and can't be cleared (a trigger enforces it)
* an advance re-reads the evidence and checks it in the same write transaction
"""

from __future__ import annotations

import json
import os
import secrets
import sqlite3
import time
from collections.abc import Callable, Iterable, Iterator
from contextlib import contextmanager
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Protocol

from .errors import StoreUnavailable
from .machine import GroupRow, combine, judge, next_position
from .policy import Policy

SCHEMA_VERSION = 1

_SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS groups (
    id TEXT PRIMARY KEY,
    members TEXT NOT NULL,
    stage TEXT NOT NULL DEFAULT 'shadow',
    step INTEGER NOT NULL DEFAULT 0,
    step_since REAL NOT NULL,
    rolled_back_at REAL,
    reason TEXT,
    held TEXT,
    epoch INTEGER NOT NULL DEFAULT 0,
    matched INTEGER NOT NULL DEFAULT 0,
    mismatched INTEGER NOT NULL DEFAULT 0,
    expected INTEGER NOT NULL DEFAULT 0,
    inconclusive INTEGER NOT NULL DEFAULT 0,
    step_calls INTEGER NOT NULL DEFAULT 0,
    created_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS lines (
    group_id TEXT NOT NULL, member TEXT NOT NULL, version INTEGER NOT NULL,
    line INTEGER NOT NULL, proven INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (group_id, member, version, line)
);
CREATE TABLE IF NOT EXISTS clusters (
    id TEXT NOT NULL, group_id TEXT NOT NULL, member TEXT NOT NULL,
    summary TEXT NOT NULL, example TEXT NOT NULL, size INTEGER NOT NULL,
    count INTEGER NOT NULL, first_seen REAL NOT NULL, approved_at REAL, approved_by TEXT,
    PRIMARY KEY (id, group_id)
);
CREATE TABLE IF NOT EXISTS inconclusive (
    group_id TEXT NOT NULL, reason TEXT NOT NULL, count INTEGER NOT NULL,
    PRIMARY KEY (group_id, reason)
);
CREATE TABLE IF NOT EXISTS releases (
    id TEXT PRIMARY KEY, started_at REAL NOT NULL, groups TEXT NOT NULL, policy TEXT NOT NULL,
    unsupported TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS links (
    a TEXT NOT NULL, b TEXT NOT NULL, PRIMARY KEY (a, b)
);
CREATE TABLE IF NOT EXISTS history (
    at REAL NOT NULL, group_id TEXT NOT NULL, event TEXT NOT NULL, detail TEXT
);
CREATE TRIGGER IF NOT EXISTS rollback_is_final
BEFORE UPDATE OF rolled_back_at ON groups
WHEN OLD.rolled_back_at IS NOT NULL AND NEW.rolled_back_at IS NOT OLD.rolled_back_at
BEGIN SELECT RAISE(ABORT, 'a rollback is final'); END;
CREATE TRIGGER IF NOT EXISTS no_advance_after_rollback
BEFORE UPDATE OF stage, step ON groups
WHEN OLD.rolled_back_at IS NOT NULL AND (NEW.stage <> OLD.stage OR NEW.step <> OLD.step)
BEGIN SELECT RAISE(ABORT, 'group was rolled back'); END;
"""


@dataclass(slots=True)
class ClusterHit:
    """One kind of difference seen by a worker since its last flush."""

    id: str
    member: str
    summary: str
    example: dict[str, Any]
    size: int  # the smallest example wins
    count: int = 1


@dataclass(slots=True)
class Evidence:
    """What one worker learned about one group since its last flush."""

    epoch: int
    stage: str
    step: int
    matched: int = 0
    inconclusive: dict[str, int] = field(default_factory=dict)
    clusters: dict[str, ClusterHit] = field(default_factory=dict)
    lines: set[tuple[str, int, int]] = field(default_factory=set)
    held: str | None = None


@dataclass(frozen=True, slots=True)
class ClusterRow:
    id: str
    group_id: str
    member: str
    summary: str
    example: dict[str, Any]
    count: int
    approved: bool


@dataclass(frozen=True, slots=True)
class Release:
    """What the workers of one release run with, so that the CLI can report it."""

    id: str
    groups: tuple[str, ...]
    policy: Policy
    unsupported: dict[str, str]


class StateStore(Protocol):
    """Everything the runtime and the CLI need. Methods raise `StoreUnavailable`.

    `close` is also called before a process forks. The next use must connect again.
    """

    def announce(self, release: Release) -> None: ...
    def latest(self) -> Release | None: ...
    def register(
        self, group: str, members: Iterable[str], lines: Iterable[tuple[str, int, int]]
    ) -> None: ...
    def changed(self) -> bool: ...
    def load(self, groups: Iterable[str] | None = None) -> dict[str, GroupRow]: ...
    def record(self, group: str, evidence: Evidence) -> None: ...
    def link(self, a: str, b: str) -> None: ...
    def try_advance(self, group: str, policy: Policy, now: float | None = None) -> bool: ...
    def rollback(self, group: str, reason: str) -> None: ...
    def approve(self, cluster: str, by: str) -> list[str]: ...
    def clusters(self, group: str | None = None) -> list[ClusterRow]: ...
    def inconclusive(self, group: str) -> dict[str, int]: ...
    def key(self) -> bytes: ...
    def close(self) -> None: ...


class SQLiteStore:
    """State for every worker on one host, in one SQLite file."""

    def __init__(
        self, path: str | os.PathLike[str], *, timeout: float = 2.0,
        clock: Callable[[], float] = time.time,
    ) -> None:  # fmt: skip
        self.path = Path(path)
        self.timeout = timeout
        self.clock = clock
        self._db: sqlite3.Connection | None = None
        self._version: int | None = None
        self._files: tuple[int, ...] | None = None  # identity of the open files

    # -- connection ----------------------------------------------------------------

    def _connect(self) -> sqlite3.Connection:
        if self._db is not None and self._identity() != self._files:
            self.close()  # someone replaced the files; the ones we hold are no longer shared
        if self._db is None:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            db = sqlite3.connect(
                self.path, timeout=self.timeout, isolation_level=None, check_same_thread=False
            )
            db.row_factory = sqlite3.Row
            try:
                # On close, SQLite removes its log by name. If the file was replaced in the
                # meantime, that would be the new file's log.
                db.setconfig(sqlite3.SQLITE_DBCONFIG_NO_CKPT_ON_CLOSE, True)
                db.execute("PRAGMA synchronous=NORMAL")
                found = _schema(db)
                if found is None:  # a new file; opening an existing one needs no write lock
                    self._create(db)
                    found = _schema(db)
            except BaseException:
                db.close()
                raise
            if found != str(SCHEMA_VERSION):
                db.close()
                raise StoreUnavailable(f"{self.path} has schema {found}, expected {SCHEMA_VERSION}")
            self._db, self._files, self._version = db, self._identity(), None
        return self._db

    def _create(self, db: sqlite3.Connection) -> None:
        give_up = time.monotonic() + self.timeout
        while True:
            try:
                db.execute("PRAGMA journal_mode=WAL")
                break
            except sqlite3.OperationalError:
                # Another worker is doing the same. SQLite doesn't wait for this one by itself.
                if time.monotonic() > give_up:
                    raise
                time.sleep(0.01)
        db.executescript(_SCHEMA)  # every statement is safe to repeat: workers may race here
        db.execute("INSERT OR IGNORE INTO meta VALUES ('key', ?)", (secrets.token_hex(32),))
        db.execute("INSERT OR IGNORE INTO meta VALUES ('schema', ?)", (str(SCHEMA_VERSION),))

    def _identity(self) -> tuple[int, ...] | None:
        """The database and its log, which must belong together."""
        try:
            found = [os.stat(f"{self.path}{suffix}") for suffix in ("", "-wal")]
        except OSError:
            return None
        return tuple(number for info in found for number in (info.st_dev, info.st_ino))

    @contextmanager
    def _errors(self) -> Iterator[sqlite3.Connection]:
        try:
            yield self._connect()
        except (sqlite3.Error, OSError) as exc:
            self.close()
            raise StoreUnavailable(str(exc)) from exc

    @contextmanager
    def _write(self) -> Iterator[sqlite3.Connection]:
        with self._errors() as db:
            db.execute("BEGIN IMMEDIATE")
            try:
                yield db
            except BaseException:
                db.execute("ROLLBACK")
                raise
            db.execute("COMMIT")

    def close(self) -> None:
        if self._db is not None:
            try:
                self._db.close()
            except sqlite3.Error:
                pass
        self._db = None

    # -- runtime -------------------------------------------------------------------

    def announce(self, release: Release) -> None:
        with self._write() as db:
            db.execute(
                "INSERT INTO releases VALUES (?, ?, ?, ?, ?) ON CONFLICT DO UPDATE SET"
                " started_at = excluded.started_at, groups = excluded.groups,"
                " policy = excluded.policy, unsupported = excluded.unsupported",
                (
                    release.id, self.clock(), json.dumps(release.groups),
                    json.dumps(asdict(release.policy)), json.dumps(release.unsupported),
                ),
            )  # fmt: skip

    def latest(self) -> Release | None:
        """The release whose workers started last."""
        with self._errors() as db:
            row = db.execute(
                "SELECT * FROM releases ORDER BY started_at DESC, rowid DESC LIMIT 1"
            ).fetchone()
        if row is None:
            return None
        policy = json.loads(row["policy"])
        policy["canary_steps"] = tuple(policy["canary_steps"])
        return Release(
            row["id"], tuple(json.loads(row["groups"])), Policy(**policy),
            json.loads(row["unsupported"]),
        )  # fmt: skip

    def register(
        self, group: str, members: Iterable[str], lines: Iterable[tuple[str, int, int]]
    ) -> None:
        now = self.clock()
        with self._write() as db:
            added = db.execute(
                "INSERT OR IGNORE INTO groups (id, members, step_since, created_at)"
                " VALUES (?, ?, ?, ?)",
                (group, json.dumps(sorted(members)), now, now),
            ).rowcount
            db.executemany(
                "INSERT OR IGNORE INTO lines (group_id, member, version, line) VALUES (?, ?, ?, ?)",
                [(group, *line) for line in lines],
            )
            if added:
                self._log(db, group, "registered")

    def changed(self) -> bool:
        """True if another connection wrote since the last `load`. Very cheap."""
        with self._errors() as db:
            version = int(db.execute("PRAGMA data_version").fetchone()[0])
            return version != self._version

    def load(self, groups: Iterable[str] | None = None) -> dict[str, GroupRow]:
        with self._errors() as db:
            self._version = int(db.execute("PRAGMA data_version").fetchone()[0])
            db.execute("BEGIN")
            try:
                return self._load(db, groups)
            finally:
                db.execute("COMMIT")

    def _load(self, db: sqlite3.Connection, only: Iterable[str] | None) -> dict[str, GroupRow]:
        wanted = None if only is None else set(only)
        rows: dict[str, GroupRow] = {}
        for r in db.execute("SELECT * FROM groups ORDER BY created_at, id"):
            if wanted is not None and r["id"] not in wanted:
                continue
            rows[r["id"]] = GroupRow(
                id=r["id"], members=tuple(json.loads(r["members"])), stage=r["stage"],
                step=r["step"], step_since=r["step_since"], rolled_back_at=r["rolled_back_at"],
                reason=r["reason"], held=r["held"], epoch=r["epoch"], matched=r["matched"],
                mismatched=r["mismatched"], expected=r["expected"],
                inconclusive=r["inconclusive"], step_calls=r["step_calls"],
            )  # fmt: skip
        for r in db.execute("SELECT id, group_id, approved_at FROM clusters ORDER BY first_seen"):
            row = rows.get(r["group_id"])
            if row is not None:
                if r["approved_at"] is None:
                    row.unexplained += (r["id"],)
                else:
                    row.approved += (r["id"],)
        for r in db.execute(
            "SELECT group_id, member, version, line FROM lines WHERE proven = 0"
            " ORDER BY member, version DESC, line"
        ):
            row = rows.get(r["group_id"])
            if row is not None:
                row.unproven += ((r["member"], r["version"], r["line"]),)
        for r in db.execute("SELECT a, b FROM links"):
            for one, other in ((r["a"], r["b"]), (r["b"], r["a"])):
                if one in rows and other in rows:
                    rows[one].links += (other,)
        return rows

    def record(self, group: str, evidence: Evidence) -> None:
        with self._write() as db:
            row = db.execute(
                "SELECT epoch, stage, step FROM groups WHERE id = ?", (group,)
            ).fetchone()
            if row is None:
                raise StoreUnavailable(f"group {group} is not registered")
            if evidence.held:
                db.execute(
                    "UPDATE groups SET held = coalesce(held, ?) WHERE id = ?",
                    (evidence.held, group),
                )
            for hit in evidence.clusters.values():
                self._hit(db, group, hit)
            db.executemany(
                "UPDATE lines SET proven = 1"
                " WHERE group_id = ? AND member = ? AND version = ? AND line = ?",
                [(group, *line) for line in evidence.lines],
            )
            if row["epoch"] != evidence.epoch:
                return  # counted under rules that no longer apply
            approved = {
                r[0]
                for r in db.execute(
                    "SELECT id FROM clusters WHERE group_id = ? AND approved_at IS NOT NULL",
                    (group,),
                )
            }
            hits = evidence.clusters.values()
            expected = sum(h.count for h in hits if h.id in approved)
            mismatched = sum(h.count for h in hits if h.id not in approved)
            same_step = (row["stage"], row["step"]) == (evidence.stage, evidence.step)
            db.execute(
                "UPDATE groups SET matched = matched + ?, expected = expected + ?,"
                " mismatched = mismatched + ?, inconclusive = inconclusive + ?,"
                " step_calls = step_calls + ? WHERE id = ?",
                (
                    evidence.matched, expected, mismatched, sum(evidence.inconclusive.values()),
                    evidence.matched + expected if same_step else 0, group,
                ),
            )  # fmt: skip
            for reason, count in evidence.inconclusive.items():
                db.execute(
                    "INSERT INTO inconclusive VALUES (?, ?, ?)"
                    " ON CONFLICT DO UPDATE SET count = count + excluded.count",
                    (group, reason, count),
                )

    def _hit(self, db: sqlite3.Connection, group: str, hit: ClusterHit) -> None:
        db.execute(
            "INSERT INTO clusters (id, group_id, member, summary, example, size, count, first_seen)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?) ON CONFLICT DO UPDATE SET"
            " count = count + excluded.count,"
            " example = CASE WHEN excluded.size < size THEN excluded.example ELSE example END,"
            " size = min(size, excluded.size)",
            (
                hit.id, group, hit.member, hit.summary, json.dumps(hit.example), hit.size,
                hit.count, self.clock(),
            ),
        )  # fmt: skip

    def link(self, a: str, b: str) -> None:
        with self._write() as db:
            pair = (min(a, b), max(a, b))
            if db.execute("INSERT OR IGNORE INTO links VALUES (?, ?)", pair).rowcount:
                self._log(db, a, "linked", b)

    def try_advance(self, group: str, policy: Policy, now: float | None = None) -> bool:
        """Move the group, and all groups linked to it, one step. False if not allowed.

        The evidence is read again inside the write transaction, so a rollback or a new
        mismatch from any other worker is seen here or happens after us and still wins.
        """
        now = self.clock() if now is None else now
        with self._write() as db:
            rows = self._load(db, None)
            if group not in rows:
                return False
            component = connected(rows, group)
            stage, step, rolled = combine(component)
            if rolled is not None:
                return False
            behind = [r for r in component if (r.stage, r.step) == (stage, step)]
            if not all(judge(r, policy, now).ready for r in behind):
                return False
            if any(r.unexplained or r.held for r in component):
                return False
            for row in behind:
                target, target_step = next_position(row, policy)
                moved = db.execute(
                    "UPDATE groups SET stage = ?, step = ?, step_since = ?, step_calls = 0"
                    " WHERE id = ? AND stage = ? AND step = ? AND rolled_back_at IS NULL",
                    (target, target_step, now, row.id, row.stage, row.step),
                ).rowcount
                if moved != 1:
                    raise sqlite3.IntegrityError("group changed during the transaction")
                self._log(db, row.id, "advanced", f"{target} {target_step}")
            return True

    def rollback(self, group: str, reason: str) -> None:
        with self._write() as db:
            rows = self._load(db, None)
            if group not in rows:
                raise StoreUnavailable(f"group {group} is not registered")
            for row in connected(rows, group):
                if row.rolled_back_at is None:
                    db.execute(
                        "UPDATE groups SET rolled_back_at = ?, reason = ?"
                        " WHERE id = ? AND rolled_back_at IS NULL",
                        (self.clock(), reason, row.id),
                    )
                    self._log(db, row.id, "rolled back", reason)

    # -- people --------------------------------------------------------------------

    def approve(self, cluster: str, by: str) -> list[str]:
        """Mark a kind of difference as intended, and start counting again.

        Approval changes what counts as a mismatch after seeing the data. Keeping the old
        counts would break the guarantee behind the limit, so they are reset.
        """
        with self._write() as db:
            groups = [
                r[0]
                for r in db.execute(
                    "SELECT group_id FROM clusters WHERE id = ? AND approved_at IS NULL", (cluster,)
                )
            ]
            for group in groups:
                db.execute(
                    "UPDATE clusters SET approved_at = ?, approved_by = ?"
                    " WHERE id = ? AND group_id = ?",
                    (self.clock(), by, cluster, group),
                )
                db.execute(
                    "UPDATE groups SET epoch = epoch + 1, matched = 0, mismatched = 0,"
                    " expected = 0, inconclusive = 0, step_calls = 0 WHERE id = ?",
                    (group,),
                )
                db.execute("DELETE FROM inconclusive WHERE group_id = ?", (group,))
                self._log(db, group, "approved", f"{cluster} by {by}")
            return groups

    def clusters(self, group: str | None = None) -> list[ClusterRow]:
        with self._errors() as db:
            return [
                ClusterRow(
                    r["id"], r["group_id"], r["member"], r["summary"], json.loads(r["example"]),
                    r["count"], r["approved_at"] is not None,
                )
                for r in db.execute(
                    "SELECT * FROM clusters WHERE ? IS NULL OR group_id = ? ORDER BY count DESC",
                    (group, group),
                )
            ]  # fmt: skip

    def inconclusive(self, group: str) -> dict[str, int]:
        with self._errors() as db:
            return {
                r["reason"]: r["count"]
                for r in db.execute(
                    "SELECT reason, count FROM inconclusive WHERE group_id = ? ORDER BY count DESC",
                    (group,),
                )
            }

    def history(self, group: str) -> list[tuple[float, str, str | None]]:
        with self._errors() as db:
            return [
                (r["at"], r["event"], r["detail"])
                for r in db.execute(
                    "SELECT * FROM history WHERE group_id = ? ORDER BY at, rowid", (group,)
                )
            ]

    def key(self) -> bytes:
        """Secret used to hash values, so stored hashes can't be guessed from outside."""
        with self._errors() as db:
            row = db.execute("SELECT value FROM meta WHERE key = 'key'").fetchone()
            return bytes.fromhex(row[0])

    def _log(self, db: sqlite3.Connection, group: str, event: str, detail: str = "") -> None:
        db.execute(
            "INSERT INTO history VALUES (?, ?, ?, ?)", (self.clock(), group, event, detail or None)
        )


def _schema(db: sqlite3.Connection) -> str | None:
    """The version of an existing file, or None if it hasn't been set up completely."""
    if not db.execute("SELECT 1 FROM sqlite_master WHERE name = 'meta'").fetchone():
        return None
    row = db.execute("SELECT value FROM meta WHERE key = 'schema'").fetchone()
    return None if row is None else str(row[0])


def connected(rows: dict[str, GroupRow], start: str) -> list[GroupRow]:
    """The group and everything linked to it, directly or not."""
    found, todo = {start}, [start]
    while todo:
        for other in rows[todo.pop()].links:
            if other not in found:
                found.add(other)
                todo.append(other)
    return [rows[g] for g in found]
