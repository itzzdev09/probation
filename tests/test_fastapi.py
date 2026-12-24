"""A FastAPI application on probation, through real requests."""

from __future__ import annotations

import collections
import importlib
import logging
import queue
import threading
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import pytest

import probation
from probation import Policy
from probation.bundle import Bundle

from .conftest import FAST, Project, group, summaries

pytest.importorskip("fastapi")
from fastapi.testclient import TestClient

APP = """
    from fastapi import BackgroundTasks, Depends, FastAPI, HTTPException, Request, Response
    from fastapi.responses import JSONResponse
    from pydantic import BaseModel

    from probation.integrations.fastapi import ProbationMiddleware

    app = FastAPI()
    app.add_middleware(ProbationMiddleware, key=lambda r: r.headers.get("x-user"))
    app.state.rates = {"EU": 20, "US": 0}
    sent = []

    class Item(BaseModel):
        name: str
        cents: int

    class Order(BaseModel):
        items: list[Item]
        region: str = "EU"

    def notify(address, total):
        sent.append((address, total))

    def current_user(request: Request):
        return {"id": request.headers.get("x-user"), "limit": 1000}

    BODY
    """


@pytest.fixture
def serve(project: Project, tmp_path: Path) -> Iterator[Callable[..., Any]]:
    """Release `new` over `old` and return the running application's client."""

    def make(old: str, new: str, **settings: Any) -> tuple[Any, Any, Any]:
        bodies = [APP.replace("BODY", text.strip()) for text in (old, new)]
        project.commit(shopapi=bodies[0])
        project.commit(shopapi=bodies[1])
        bundle = tmp_path / "bundle.json"
        plan = project.plan()
        assert not plan.unsupported, plan.unsupported
        Bundle.from_plan(plan).write(bundle)
        importlib.invalidate_caches()
        module = importlib.import_module("shopapi")
        policy = Policy(**{**FAST, **settings})
        run = probation.install(bundle, store=tmp_path / "state.db", policy=policy)
        assert not run.unsupported
        return TestClient(module.app, raise_server_exceptions=False), run, module

    yield make
    probation.stop()


def counts(run: Any) -> tuple[int, int, int]:
    run.drain()
    return run.stats["matched"], run.stats["mismatched"], run.stats["inconclusive"]


ORDER = {"items": [{"name": "pen", "cents": 105}, {"name": "ink", "cents": 250}]}

ENDPOINTS = {
    "sync with a model and a dependency": (
        """
    @app.post("/total")
    def total(order: Order, user: dict = Depends(current_user)):
        cents = sum(i.cents for i in order.items)
        if cents > user["limit"]:
            raise HTTPException(status_code=402, detail="over the limit")
        return {"cents": cents, "items": order.items}
    """,
        ("sum(i.cents for i in order.items)", "sum([i.cents for i in order.items])"),
        ("sum(i.cents for i in order.items)", "sum(i.cents for i in order.items[1:])"),
    ),
    "async that returns a model": (
        """
    @app.post("/total")
    async def total(order: Order) -> Order:
        order.items.sort(key=lambda i: i.cents)
        return order
    """,
        (
            "order.items.sort(key=lambda i: i.cents)",
            "order.items = sorted(order.items, key=lambda i: i.cents)",
        ),
        ("lambda i: i.cents", "lambda i: -i.cents"),
    ),
    "reads the body itself": (
        """
    @app.post("/total")
    async def total(request: Request):
        data = await request.json()
        rate = request.app.state.rates[data.get("region", "EU")]
        request.state.seen = len(data["items"])
        return JSONResponse({"rate": rate, "n": len(data["items"])}, headers={"x-a": "1"})
    """,
        ('{"rate": rate, "n": len(data["items"])}', 'dict(rate=rate, n=len(data["items"]))'),
        ('{"x-a": "1"}', '{"x-a": "2"}'),
    ),
    "sets headers and starts a background task": (
        """
    @app.post("/total")
    def total(order: Order, response: Response, tasks: BackgroundTasks):
        response.headers["x-region"] = order.region
        tasks.add_task(notify, "ann", len(order.items))
        return len(order.items)
    """,
        ("return len(order.items)", "n = len(order.items)\n        return n"),
        ('"ann", len(order.items)', '"ann", len(order.items) + 1'),
    ),
}


@pytest.mark.parametrize("name", ENDPOINTS)
def test_endpoints(serve: Any, name: str) -> None:
    old, safe, _ = ENDPOINTS[name]
    client, run, module = serve(old, old.replace(*safe))
    answer = client.post("/total", json=ORDER, headers={"x-user": "ann"})
    assert answer.status_code == 200
    assert counts(run) == (1, 0, 0)
    assert module.sent in ([], [("ann", 2)])  # a background task ran once, for the user


@pytest.mark.parametrize("name", ENDPOINTS)
def test_broken_endpoints(serve: Any, name: str) -> None:
    old, _, broken = ENDPOINTS[name]
    client, run, module = serve(old, old.replace(*broken))
    before = client.post("/total", json=ORDER, headers={"x-user": "ann"})
    assert counts(run) == (0, 1, 0)
    assert before.status_code == 200
    assert module.sent in ([], [("ann", 2)])
    assert len(summaries(run)) == 1


def test_refused_requests_are_compared(serve: Any) -> None:
    old, _, _ = ENDPOINTS["sync with a model and a dependency"]
    client, run, _ = serve(old, old.replace("status_code=402", "status_code=400"))
    big = {"items": [{"name": "car", "cents": 10_000}]}
    assert client.post("/total", json=big).status_code == 402
    assert counts(run) == (0, 1, 0)


def test_a_new_version_that_reads_more_of_the_request(serve: Any) -> None:
    old = """
    @app.post("/total")
    async def total(request: Request):
        return 1
    """
    new = old.replace("return 1", "return len(await request.body()) and 1")
    client, run, _ = serve(old, new)
    assert client.post("/total", json=ORDER).json() == 1
    assert counts(run) == (0, 1, 0)
    assert summaries(run) == ["call request body: made by the new version only"]


def test_shadow_runs_do_not_touch_application_state(serve: Any) -> None:
    old = """
    @app.post("/total")
    def total(request: Request):
        return request.app.state.rates.setdefault("X", 1)
    """
    client, run, module = serve(old, old.replace('("X", 1)', '("X", 2)'))
    assert client.post("/total").json() == 1
    assert counts(run)[1] == 1
    assert module.app.state.rates == {"EU": 20, "US": 0, "X": 1}


def test_each_user_sees_one_version(serve: Any) -> None:
    old = """
    @app.get("/version")
    async def version():
        return Response(content="same", headers={"x-v": "x"})
    """
    new = old.replace('content="same"', 'content="sam" + "e"')
    client, run, _ = serve(
        old, new, canary_steps=(0.3, 0.6), canary_calls=10**6, canary_sample_rate=0.0
    )
    for _ in range(60):
        client.get("/version")
    counts(run)
    the_group = group(run, "version")
    assert the_group.stage == "canary"
    served: dict[str, collections.Counter[int]] = collections.defaultdict(collections.Counter)
    choose = run._choose

    def spy(g: Any) -> Any:
        version = choose(g)
        served[probation.context.STICKY.get()][int(version)] += 1
        return version

    run._choose = spy
    run._tick = lambda **_: None  # it would read the share from the store again
    for _ in range(3):
        for n in range(200):
            client.get("/version", headers={"x-user": f"user {n}"})
    assert len(served) == 200
    assert all(len(versions) == 1 for versions in served.values())
    first = {user for user, versions in served.items() if 1 in versions}
    assert 35 <= len(first) <= 85  # 30% of 200
    # A bigger share adds users and never takes the new version away from anyone.
    served.clear()
    the_group.share = 0.6
    for n in range(200):
        client.get("/version", headers={"x-user": f"user {n}"})
    second = {user for user, versions in served.items() if 1 in versions}
    assert first < second


def test_a_broken_key_function_does_not_break_requests(caplog: Any) -> None:
    from fastapi import FastAPI

    from probation.integrations.fastapi import ProbationMiddleware

    app = FastAPI()
    app.add_middleware(ProbationMiddleware, key=lambda r: r.cookies["missing"])
    app.get("/")(lambda: "fine")
    with caplog.at_level(logging.ERROR, "probation"):
        client = TestClient(app)
        assert [client.get("/").json() for _ in range(3)] == ["fine"] * 3
    assert len(caplog.records) == 1


def test_the_default_key() -> None:
    from starlette.requests import HTTPConnection

    from probation.integrations.fastapi import client_key

    def ask(**scope: Any) -> str | None:
        return client_key(HTTPConnection({"type": "http", "headers": [], **scope}))

    assert ask() is None
    assert ask(client=("10.0.0.1", 5)) == "10.0.0.1"
    assert ask(client=("10.0.0.1", 5), headers=[(b"authorization", b"Bearer t")]) == "Bearer t"


def test_objects_in_app_state_are_looked_at_one_by_one(serve: Callable[..., Any]) -> None:
    """What a function doesn't use, such as a lock next to it, is no reason to refuse it."""
    old = """
    def push(n):
        return n + app.state.step

    def store(n):
        if app.state.jobs is not None:
            app.state.jobs.put(n)
        return n

    @app.get("/push/{n}")
    def push_it(n: int):
        return push(n) + store(n)
    """
    new = old.replace("return n +", "return 0 + n +").replace("return n\n", "return n + 0\n")
    client, run, module = serve(old, new)
    module.app.state.step, module.app.state.lock = 1, threading.Lock()
    module.app.state.jobs = None
    assert client.get("/push/1").json() == 3
    assert counts(run) == (2, 0, 0)
    module.app.state.jobs = queue.SimpleQueue()
    assert client.get("/push/1").json() == 3
    assert counts(run) == (3, 0, 1)
    assert group(run, ":push").held is None
    assert group(run, ":store").held.endswith(
        "app.state.jobs, which is a queue shared with live calls"
    )
    assert module.app.state.jobs.qsize() == 1
