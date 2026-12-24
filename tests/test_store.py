"""Shared state: who may advance, and what can never be undone."""

from __future__ import annotations

import sqlite3
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

import pytest

from probation import Policy
from probation.errors import StoreUnavailable
from probation.store import ClusterHit, Evidence, Release, SQLiteStore

POLICY = Policy(max_mismatch_rate=0.05, canary_steps=(0.1, 0.5), canary_calls=20, canary_seconds=60)
LINE = ("app:f", 1, 10)


class Clock:
    now = 1000.0

    def __call__(self) -> float:
        return self.now


@pytest.fixture
def clock() -> Clock:
    return Clock()


@pytest.fixture
def store(tmp_path: Path, clock: Clock) -> Any:
    one = SQLiteStore(tmp_path / "state.db", clock=clock)
    one.register("g", ["app:f"], [LINE])
    yield one
    one.close()


def seen(store: SQLiteStore, group: str = "g", **what: Any) -> None:
    """Record evidence gathered at the group's present position."""
    row = store.load()[group]
    store.record(group, Evidence(row.epoch, row.stage, row.step, **what))


def hit(cid: str = "c1", size: int = 5, count: int = 1) -> dict[str, ClusterHit]:
    return {cid: ClusterHit(cid, "app:f", "result: larger", {"size": size}, size, count)}


def prove(store: SQLiteStore, group: str = "g") -> None:
    seen(store, group, matched=100, lines={LINE})


def test_the_way_to_promotion(store: SQLiteStore, clock: Clock) -> None:
    prove(store)
    assert store.try_advance("g", POLICY)
    for step in (0, 1):
        row = store.load()["g"]
        assert (row.stage, row.step, row.step_calls) == ("canary", step, 0)
        assert not store.try_advance("g", POLICY)  # no canary calls yet
        seen(store, matched=20)
        assert not store.try_advance("g", POLICY)  # too early
        clock.now += 61
        assert store.try_advance("g", POLICY)
    assert store.load()["g"].stage == "promoted"
    assert not store.try_advance("g", POLICY)
    assert [event for _, event, _ in store.history("g")] == ["registered"] + ["advanced"] * 3


BLOCKERS: dict[str, Callable[[SQLiteStore], Any]] = {
    "nothing seen": lambda s: None,
    "too few calls": lambda s: seen(s, matched=30, lines={LINE}),
    "line not proven": lambda s: seen(s, matched=1000),
    "unexplained difference": lambda s: seen(s, matched=5000, lines={LINE}, clusters=hit()),
    "inconclusive": lambda s: seen(s, matched=100, lines={LINE}, inconclusive={"noise": 20}),
    "held": lambda s: seen(s, matched=100, lines={LINE}, held="uncontrolled effect"),
    "rolled back": lambda s: (prove(s), s.rollback("g", "bad")),
}


@pytest.mark.parametrize("name", BLOCKERS)
def test_what_blocks_an_advance(store: SQLiteStore, name: str) -> None:
    BLOCKERS[name](store)
    assert not store.try_advance("g", POLICY)
    assert store.load()["g"].stage == "shadow"


def test_a_rollback_is_final(store: SQLiteStore, tmp_path: Path) -> None:
    prove(store)
    store.rollback("g", "first reason")
    store.rollback("g", "second reason")
    row = store.load()["g"]
    assert (row.status, row.reason) == ("rolled back", "first reason")
    assert not store.try_advance("g", POLICY)
    # Not even by someone who writes to the database directly.
    db = sqlite3.connect(tmp_path / "state.db")
    for statement in (
        "UPDATE groups SET rolled_back_at = NULL",
        "UPDATE groups SET stage = 'promoted'",
        "UPDATE groups SET step = 3",
    ):
        with pytest.raises(sqlite3.IntegrityError):
            db.execute(statement)
    db.close()


def test_approval_starts_the_count_again(store: SQLiteStore) -> None:
    seen(store, matched=5000, lines={LINE}, clusters=hit(count=40), inconclusive={"noise": 3})
    old_epoch = store.load()["g"].epoch
    assert store.approve("c1", "ann") == ["g"]
    row = store.load()["g"]
    assert (row.compared, row.inconclusive, row.unexplained) == (0, 0, ())
    assert row.approved == ("c1",)
    assert not store.try_advance("g", POLICY)

    # A worker that hasn't noticed yet reports counts from before: they don't count.
    store.record("g", Evidence(old_epoch, "shadow", 0, matched=500, clusters=hit("c2")))
    row = store.load()["g"]
    assert row.compared == 0
    assert row.unexplained == ("c2",)  # but a difference is never lost

    store.approve("c2", "ann")
    seen(store, matched=60, clusters=hit(count=40))
    row = store.load()["g"]
    assert (row.matched, row.expected, row.mismatched) == (60, 40, 0)
    assert store.try_advance("g", POLICY)


def test_a_new_kind_of_difference_blocks_after_an_approval(store: SQLiteStore) -> None:
    seen(store, matched=100, lines={LINE}, clusters=hit("c1"))
    store.approve("c1", "ann")
    seen(store, matched=5000, clusters=hit("c1", count=100) | hit("c2"))
    assert not store.try_advance("g", POLICY)


def test_the_smallest_example_is_kept(store: SQLiteStore) -> None:
    for size in (9, 4, 7):
        seen(store, clusters=hit(size=size))
    (cluster,) = store.clusters()
    assert cluster.count == 3
    assert cluster.example == {"size": 4}


def test_calls_from_an_earlier_step_do_not_count_for_this_one(store: SQLiteStore) -> None:
    prove(store)
    before = store.load()["g"]
    store.try_advance("g", POLICY)
    store.record("g", Evidence(before.epoch, before.stage, before.step, matched=500))
    row = store.load()["g"]
    assert (row.matched, row.step_calls) == (600, 0)


def test_linked_groups_move_together(store: SQLiteStore) -> None:
    store.register("h", ["app:h"], [])
    store.link("g", "h")
    prove(store)
    assert not store.try_advance("g", POLICY)  # h isn't ready
    seen(store, "h", matched=100)
    assert store.try_advance("h", POLICY)
    assert {r.stage for r in store.load().values()} == {"canary"}
    store.rollback("h", "bad")
    assert store.load()["g"].status == "rolled back"


def test_a_group_linked_late_waits_for_the_other(store: SQLiteStore) -> None:
    prove(store)
    store.try_advance("g", POLICY)
    store.register("h", ["app:h"], [])
    store.link("g", "h")
    seen(store, "h", matched=100)
    assert store.try_advance("g", POLICY)  # moves h, which is behind
    rows = store.load()
    assert (rows["g"].stage, rows["g"].step) == (rows["h"].stage, rows["h"].step) == ("canary", 0)


def test_registering_again_keeps_the_evidence(store: SQLiteStore) -> None:
    prove(store)
    store.register("g", ["app:f"], [LINE])
    row = store.load()["g"]
    assert (row.matched, row.unproven) == (100, ())


def test_changes_from_other_connections_are_noticed(store: SQLiteStore, tmp_path: Path) -> None:
    store.load()
    assert not store.changed()
    other = SQLiteStore(tmp_path / "state.db")
    other.rollback("g", "from elsewhere")
    assert store.changed()
    store.load()
    assert not store.changed()
    other.close()


def test_many_workers_may_create_the_file_at_once(tmp_path: Path) -> None:
    for round_ in range(10):
        path = tmp_path / f"{round_}.db"
        with ThreadPoolExecutor(8) as pool:
            keys = {k.result() for k in [pool.submit(SQLiteStore(path).key) for _ in range(8)]}
        assert len(keys) == 1


def test_latest_release(store: SQLiteStore, clock: Clock) -> None:
    assert store.latest() is None
    store.announce(Release("one", ("g",), POLICY, {}))
    clock.now += 1
    store.announce(Release("two", ("g", "h"), Policy(), {"app:x": "is a generator"}))
    found = store.latest()
    assert found == Release("two", ("g", "h"), Policy(), {"app:x": "is a generator"})
    clock.now += 1
    store.announce(Release("one", ("g",), POLICY, {}))  # rolled back to the first release
    assert store.latest() == Release("one", ("g",), POLICY, {})


@pytest.mark.parametrize("damage", ["garbage", "directory", "future"])
def test_an_unusable_file_is_reported(tmp_path: Path, damage: str) -> None:
    path = tmp_path / "bad.db"
    if damage == "garbage":
        path.write_bytes(b"not a database" * 100)
    elif damage == "directory":
        path.mkdir()
    else:
        SQLiteStore(path).load()
        db = sqlite3.connect(path)
        db.execute("UPDATE meta SET value = '99' WHERE key = 'schema'")
        db.commit()
        db.close()
    with pytest.raises(StoreUnavailable):
        SQLiteStore(path).load()


def test_a_locked_file_is_unavailable_not_fatal(store: SQLiteStore, tmp_path: Path) -> None:
    blocker = sqlite3.connect(tmp_path / "state.db", isolation_level=None)
    blocker.execute("BEGIN IMMEDIATE")
    hasty = SQLiteStore(tmp_path / "state.db", timeout=0.05)
    assert "g" in hasty.load()  # readers aren't blocked
    with pytest.raises(StoreUnavailable):
        hasty.record("g", Evidence(0, "shadow", 0, matched=1))
    blocker.execute("ROLLBACK")
    hasty.record("g", Evidence(0, "shadow", 0, matched=1))
    assert hasty.load()["g"].matched == 1
    hasty.close()
    blocker.close()
