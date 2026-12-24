"""Bundles: old code runs inside the live module, and versions never mix."""

from __future__ import annotations

import asyncio
import importlib
import queue
import sys
import threading
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

import pytest

import probation
from probation import Policy, loader
from probation.bundle import Bundle

from .conftest import FAST, Project, group


@pytest.fixture
def release(project: Project, tmp_path: Path) -> Any:
    """Commit old and new, build a bundle, import the application and install."""

    def make(old: str, new: str, module: str = "app", **settings: Any) -> tuple[Any, Any]:
        name = module.replace(".", "__")
        project.commit(**{name: old})
        project.commit(**{name: new})
        bundle = tmp_path / "bundle.json"
        Bundle.from_plan(project.plan()).write(bundle)
        importlib.invalidate_caches()
        live = importlib.import_module(module)
        run = probation.install(
            bundle, store=tmp_path / "state.db", policy=Policy(**{**FAST, **settings})
        )
        return live, run

    yield make
    probation.stop()


def serve(run: Any, version: str) -> None:
    """Put every group in a stage where `version` serves, and keep it there."""
    run._refresh_mode = lambda group: None  # the state thread would undo it
    for g in run.groups.values():
        g.mode = 2 if version == "new" else 0


NESTED_OLD = """
    import asyncio
    from concurrent.futures import ThreadPoolExecutor
    from threading import Thread

    async def a():
        await asyncio.sleep(0)
        return "a-old", await b(), await asyncio.to_thread(c), in_pool(), in_thread(), \\
            await asyncio.create_task(b())

    async def b():
        await asyncio.sleep(0)
        return "b-old"

    def c():
        return "c-old"

    def in_pool():
        with ThreadPoolExecutor(1) as pool:
            return pool.submit(c).result()

    def in_thread():
        found = []
        thread = Thread(target=lambda: found.append(c()))
        thread.start()
        thread.join()
        return found[0]
    """


def test_old_a_never_calls_new_b(release: Callable[..., Any]) -> None:
    app, run = release(NESTED_OLD, NESTED_OLD.replace("-old", "-new"), sample_rate=0.0)
    old = ("a-old", "b-old", "c-old", "c-old", "c-old", "b-old")
    new = tuple(x.replace("old", "new") for x in old)

    async def many() -> list[Any]:
        return list(await asyncio.gather(*(app.a() for _ in range(20))))

    assert len(run.groups) == 1
    assert asyncio.run(many()) == [old] * 20
    serve(run, "new")
    assert asyncio.run(many()) == [new] * 20

    # In the canary both are served at once; a call must still never see a mixture.
    the_group = next(iter(run.groups.values()))
    the_group.mode, the_group.share = 1, 0.5
    run.policy = Policy(canary_sample_rate=0.0)
    results = asyncio.run(many()) + asyncio.run(many())
    assert set(results) == {old, new}


def test_shadow_runs_follow_the_version_too(release: Callable[..., Any]) -> None:
    app, run = release(NESTED_OLD, NESTED_OLD.replace("-old", "-new"))
    assert asyncio.run(app.a())[0] == "a-old"
    run.drain()
    (cluster,) = run.store.clusters()
    # All six strings differ: the shadow run used new versions throughout.
    assert cluster.summary == "result[*]: different text"
    assert len(cluster.example["differences"]) >= 5


def test_a_long_lived_pool_is_not_pinned_to_one_version(release: Callable[..., Any]) -> None:
    text = """
        from concurrent.futures import ThreadPoolExecutor
        pool = ThreadPoolExecutor(1)
        def a(): return pool.submit(b).result()
        def b(): return "old"
        """
    app, run = release(
        text, text.replace("return pool", "return '' + pool").replace('"old"', '"new"'),
        sample_rate=0.0,
    )  # fmt: skip
    assert app.a() == "old"
    serve(run, "new")
    assert app.a() == "new"
    assert app.pool.submit(app.b).result() == "new"
    app.pool.shutdown()


def test_references_taken_before_install_are_covered(
    project: Project, release: Callable[..., Any]
) -> None:
    app, _ = release(
        """
        def f(): return "old"
        table = {"f": f}
        class C:
            @property
            def p(self): return "old"
            @staticmethod
            def s(): return "old"
            @classmethod
            def k(cls): return "old"
        """,
        """
        def f(): return "new"
        table = {"f": f}
        class C:
            @property
            def p(self): return "new"
            @staticmethod
            def s(): return "new"
            @classmethod
            def k(cls): return "new"
        """,
    )
    c = app.C()
    assert [app.table["f"](), c.p, c.s(), c.k()] == ["old"] * 4


def test_old_code_keeps_its_language_details(release: Callable[..., Any]) -> None:
    app, _ = release(
        """
        from __future__ import annotations
        MISSING = object()
        class Base:
            def price(self, n): return n
        class Shop(Base):
            __rate = 3
            def price(self, n: Undefined, extra=MISSING, *, tax=1 + 1):
                assert extra is MISSING
                return super().price(n) * self.__rate + tax
        """,
        """
        from __future__ import annotations
        MISSING = object()
        class Base:
            def price(self, n): return n
        class Shop(Base):
            __rate = 3
            def price(self, n: Undefined, extra=MISSING, *, tax=1 + 2):
                assert extra is MISSING
                return tax + super().price(n) * self.__rate
        """,
    )
    assert app.Shop().price(5) == 17
    probation.stop()
    assert app.Shop().price(5) == 18


def test_a_bundle_for_other_code_is_not_applied(
    project: Project, tmp_path: Path, release: Callable[..., Any]
) -> None:
    project.commit(app="def f(): return 1\n")
    project.commit(app="def f(): return 2\n")
    bundle = tmp_path / "stale.json"
    Bundle.from_plan(project.plan()).write(bundle)
    project.commit(app="def f(): return 3\n")
    app = importlib.import_module("app")
    run = probation.install(bundle, store=tmp_path / "s.db")
    assert "not the code the bundle was built for" in run.unsupported["app:f"]
    assert app.f() == 3


@pytest.mark.parametrize(
    ("setup", "reason"),
    [
        ("LOG = open(__file__ + '.log', 'w')", "an open file"),
        ("import sqlite3\nDB = {'main': sqlite3.connect(':memory:')}", "sqlite3"),
    ],
)
def test_live_objects_are_checked_at_install(
    release: Callable[..., Any], setup: str, reason: str
) -> None:
    # The plan sees a harmless name; only the running module shows what it holds.
    base = f"{setup}\nLOOK = globals()\nHOLDER = [LOOK.get('LOG'), LOOK.get('DB')]\n"
    _, run = release(
        base + "def f(n):\n    return len(HOLDER) + n\n",
        base + "def f(n):\n    return n + len(HOLDER)\n",
    )
    assert reason in run.unsupported["app:f"]


def test_the_plan_says_which_objects_to_watch(project: Project, tmp_path: Path) -> None:
    """The queue is made at startup, in another module, and used by a method."""
    project.commit(
        state="jobs = None",
        app="""
            class Sender:
                def send(self, n):
                    import state
                    if state.jobs is not None:
                        state.jobs.put(n)
            SENDER = Sender()
            def f(n):
                SENDER.send(n)
                return n
            """,
    )
    code = (project.root / "app.py").read_text(encoding="utf-8")
    project.commit(app=code.replace("return n", "return n + 0"))
    bundle = tmp_path / "bundle.json"
    Bundle.from_plan(project.plan()).write(bundle)
    app, state = importlib.import_module("app"), importlib.import_module("state")
    run = probation.install(bundle, store=tmp_path / "s.db", policy=Policy(**FAST))
    try:
        assert app.f(1) == 1
        run.drain()
        assert run.stats["matched"] == 1
        state.jobs = queue.SimpleQueue()
        assert app.f(2) == 2
        run.drain()
        assert state.jobs.qsize() == 1  # from the live call only
        held = group(run, ":f").held
        assert held == "may use state.jobs, which is a queue shared with live calls"
    finally:
        probation.stop()


def test_places_of_module_level_objects(project: Project) -> None:
    """Exact names, so that the runtime looks at `state.jobs` and not at all of `state`."""
    project.commit(
        shop____init__="",
        shop__state="""
            class Service:
                RATE = 2
                def send(self): return LOG.rows
            service, LOG = Service(), None
            def helper(): return OTHER.x
            """,
        shop__app="""
            import json
            from fastapi import FastAPI
            from . import state
            from .state import service as svc, Service
            app = FastAPI()
            def f(n):
                import shop.state as late
                svc.send(n)
                state.helper()
                json.dumps(n)
                local = state
                return app.state.jobs.size, late.service.rate, Service.RATE, created.later, len(n)
            """,
    )
    code = (project.root / "shop" / "app.py").read_text(encoding="utf-8")
    project.commit(shop__app=code.replace("len(n)", "1 + len(n)"))
    (change,) = project.plan().changes
    assert change.uses == [
        "shop.app:app.state.jobs.size",
        "shop.app:created.later",
        "shop.state:LOG.rows",
        "shop.state:OTHER.x",
        "shop.state:Service.RATE",
        "shop.state:service.rate",
        "shop.state:service.send",
    ]


@pytest.mark.skipif(sys.version_info < (3, 14), reason="annotations are evaluated at once")
def test_annotations_that_only_type_checkers_can_evaluate(release: Callable[..., Any]) -> None:
    text = """
        from typing import TYPE_CHECKING
        if TYPE_CHECKING:
            from decimal import Decimal
        def f(n: Decimal, by: int = 2) -> Decimal: return n * by
        """
    app, run = release(text, text.replace("n * by", "by * n"))
    assert not run.unsupported
    assert app.f(2) == 4
    run.drain()
    assert group(run, ":f").row.matched == 1


def test_generic_functions_and_classes(release: Callable[..., Any]) -> None:
    text = """
        def first[T](items: list[T]) -> T: return items[0]
        class Box[T]:
            def __init__(self, item: T): self.item = item
            def get(self) -> T: return self.item
        """
    new = text.replace("items[0]", "list(items)[0]").replace(
        "return self.item", "return self.item or 0"
    )
    app, run = release(text, new)
    assert not run.unsupported
    assert app.first([3, 4]) == 3
    assert app.Box(5).get() == 5
    run.drain()
    assert group(run, ":first").row.matched == 1
    assert group(run, ":Box.get").row.matched == 1


def test_an_internal_error_does_not_stop_the_application(
    release: Callable[..., Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    def broken(*args: Any) -> Any:
        raise ZeroDivisionError("a bug in probation")

    monkeypatch.setattr(loader, "load_old", broken)
    app, run = release("def f(): return 1", "def f(): return 2")
    assert app.f() == 2
    assert run.unsupported == {"app:f": "internal error: ZeroDivisionError: a bug in probation"}


def test_groups_missed_by_the_plan_are_linked_when_seen(release: Callable[..., Any]) -> None:
    text = """
        NAMES = {}
        def a(): return NAMES["b"]()
        def b(): return "b"
        NAMES["b"] = b
        """
    app, run = release(text, text.replace("return NAMES", "return '' + NAMES").replace(
        'return "b"', 'return str("b")'))  # fmt: skip
    assert len(run.groups) == 2
    app.a()
    run.drain()
    a, b = group(run, ":a"), group(run, ":b")
    assert a.row.links == (b.id,)
    assert a.family == b.family  # so a user gets the new version of both or of neither
    run.store.rollback(b.id, "test")
    run._tick(flush=True)
    assert a.rolled_back == "test"


def test_removed_lines_and_changed_defaults_need_proof(release: Callable[..., Any]) -> None:
    app, run = release(
        """
        def f(n, rate=2):
            if n < 0:
                raise ValueError(n)
            return n * rate
        """,
        """
        def f(n, rate=3):
            return n * rate
        """,
    )
    for i in range(80):
        app.f(i, 4)
    run.drain()
    row = group(run, ":f").row
    assert row.matched == 80
    assert row.status == "shadow"
    assert row.unproven == (("app:f", 1, -1), ("app:f", 0, 3))


def test_threads_started_by_a_shadow_run_stay_in_it(release: Callable[..., Any]) -> None:
    app, run = release(
        """
        import builtins, threading
        def f(n):
            return n
        """,
        """
        import builtins, threading
        def f(n):
            # Spelled so that the plan can't see it: this is what the guard is for.
            write = getattr(builtins, "op" + "en")
            t = threading.Thread(target=lambda: write("leak.txt", "w").close())
            t.start()
            t.join()
            return n
        """,
    )
    threads = threading.active_count()
    assert app.f(1) == 1
    run.drain()
    assert not Path("leak.txt").exists()
    assert "uncontrolled effect" in group(run, ":f").row.held
    assert threading.active_count() <= threads


def test_executors_keep_working(release: Callable[..., Any]) -> None:
    app, run = release("def f(n): return n\n", "def f(n): return n + 0\n")
    with ThreadPoolExecutor(8) as pool:
        assert list(pool.map(app.f, range(500))) == list(range(500))
    run.drain()
    assert group(run, ":f").row.mismatched == 0
