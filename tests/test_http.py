"""httpx: the server must see every request once, from the served version only."""

from __future__ import annotations

import asyncio
import json
from collections.abc import Callable
from typing import Any

import pytest

import probation

from .conftest import group, summaries

httpx = pytest.importorskip("httpx")


def compared(run: Any, name: str = "new") -> tuple[int, int, int]:
    run.drain()
    row = group(run, name).row
    return row.matched, row.mismatched, row.inconclusive


def test_requests_reach_the_server_once(start: Any, server: Any, client: Any) -> None:
    def old(n: int) -> Any:
        rate = client.get("/rate", params={"day": n}).json()["number"]
        return rate, client.post("/charge", json={"amount": n}).json()

    @probation.trial(old=old)
    def new(n: int) -> Any:
        rate = client.get("/rate", params={"day": n}).json()
        paid = client.post("/charge", json={"amount": n})
        return rate["number"], paid.json()

    run = start(packages=["tests"])
    results = [new(n) for n in range(5)]
    assert compared(run) == (5, 0, 0)
    assert len(server.seen) == 10
    assert [r[1]["number"] for r in results] == [2, 4, 6, 8, 10]


def pay(c: Any, n: int) -> None:
    c.post("/charge", json={"amount": n})


DIFFERENT: list[tuple[Callable[..., Any], Callable[..., Any], str]] = [
    (lambda c, n: pay(c, n), lambda c, n: (pay(c, n), pay(c, n))[0], "new version only"),
    (lambda c, n: pay(c, n), lambda c, n: None, "no longer made"),
    (lambda c, n: pay(c, n), lambda c, n: pay(c, n + 1), "amount"),
    (lambda c, n: pay(c, n), lambda c, n: c.post("/refund") and None, "/refund"),
    (lambda c, n: c.get("/a") and None, lambda c, n: None, "no longer made"),
    (lambda c, n: c.get("/a?x=1") and None, lambda c, n: c.get("/a?x=2") and None, "query"),
    (
        lambda c, n: (c.get("/a"), pay(c, n))[1],
        lambda c, n: (pay(c, n), c.get("/a"))[0],
        "GET",  # the read moved across a write, so its answer could have been another
    ),
]


@pytest.mark.parametrize(("old", "new", "words"), DIFFERENT)
def test_different_requests_are_caught_and_never_sent(
    start: Any, server: Any, client: Any, old: Any, new: Any, words: str
) -> None:
    def before(n: int) -> Any:
        return old(client, n)

    @probation.trial(old=before)
    def after(n: int) -> Any:
        return new(client, n)

    run = start(packages=["tests"])
    after(1)
    expected = list(server.seen)
    assert compared(run, "after") == (0, 1, 0)
    assert server.seen == expected
    (summary,) = summaries(run)
    assert words in summary


def test_independent_reads_may_change_places(start: Any, client: Any) -> None:
    def old() -> Any:
        a = client.get("/a").json()["path"]
        return a, client.get("/b").json()["path"]

    @probation.trial(old=old)
    def new() -> Any:
        b = client.get("/b").json()["path"]
        return client.get("/a").json()["path"], b

    run = start(packages=["tests"])
    assert new() == ("/a", "/b")
    assert compared(run) == (1, 0, 0)


def test_async_requests_and_gather(start: Any, server: Any) -> None:
    async def old(client: Any) -> Any:
        a = await client.get("/a")
        b = await client.get("/b")
        await client.post("/done", json={})
        return a.json()["path"] + b.json()["path"]

    @probation.trial(old=old)
    async def new(client: Any) -> Any:
        b, a = await asyncio.gather(client.get("/b"), client.get("/a"))
        await client.post("/done", json={})
        return a.json()["path"] + b.json()["path"]

    async def main() -> list[Any]:
        async with httpx.AsyncClient(base_url=server.url) as client:
            return list(await asyncio.gather(*(new(client) for _ in range(10))))

    run = start(packages=["tests"])
    assert asyncio.run(main()) == ["/a/b"] * 10
    assert compared(run) == (10, 0, 0)
    assert len(server.seen) == 30


def test_clients_made_inside_the_function(start: Any, server: Any) -> None:
    url = server.url

    def old(n: int) -> Any:
        return httpx.post(url, json={"n": n}).json()

    @probation.trial(old=old)
    def new(n: int) -> Any:
        with httpx.Client(base_url=url) as client:
            return client.post("", json={"n": n}).json()

    run = start(packages=["tests"])
    new(1)
    assert compared(run) == (1, 0, 0)
    assert len(server.seen) == 1


def test_failures_are_replayed_too(start: Any) -> None:
    def old() -> str:
        try:
            httpx.get("http://127.0.0.1:9/")
        except httpx.ConnectError as exc:
            return type(exc).__name__
        return "fine"

    @probation.trial(old=old)
    def new() -> str:
        try:
            httpx.get("http://127.0.0.1:9/")
        except httpx.TransportError as exc:
            return type(exc).__name__
        return "fine"

    run = start(packages=["tests"])
    assert new() == "ConnectError"
    assert compared(run) == (1, 0, 0)


def test_a_client_held_by_an_object(start: Any, server: Any, client: Any) -> None:
    class Gateway:
        def __init__(self) -> None:
            self.client = client
            self.sent = 0

        def old(self, n: int) -> Any:
            self.sent += 1
            return self.client.post("/pay", json={"n": n}).json()["path"]

    @probation.trial(old=Gateway.old)
    def new(self: Any, n: int) -> Any:
        self.sent += 1
        self.client.post("/pay", json={"n": n})
        return self.client.post("/pay", json={"n": n}).json()["path"]

    run = start(packages=["tests"])
    gateway = Gateway()
    assert new(gateway, 3) == "/pay"
    assert compared(run) == (0, 1, 0)
    assert (len(server.seen), gateway.sent) == (1, 1)


def test_going_around_the_adapter_on_an_open_connection(
    start: Any, server: Any, client: Any
) -> None:
    client.get("/warm-up")  # leaves an open connection in the pool

    def old() -> int:
        return 1

    @probation.trial(old=old)
    def new() -> int:
        request = client.build_request("POST", "/charge", json={"amount": 1})
        client._transport.handle_request(request)
        return 1

    run = start(packages=["tests"])
    assert new() == 1
    assert compared(run) == (0, 0, 1)
    assert [path for _, path, _ in server.seen] == ["/warm-up"]
    assert "uncontrolled effect" in group(run, "new").row.held


def test_streaming_is_not_shadowed(start: Any, server: Any, client: Any) -> None:
    def old() -> int:
        with client.stream("GET", "/big") as response:
            return len(response.read())

    @probation.trial(old=old)
    def new() -> int:
        with client.stream("GET", "/big") as response:
            return sum(map(len, response.iter_bytes()))

    run = start(packages=["tests"])
    assert new() > 0
    assert compared(run) == (0, 0, 1)
    assert "httpx streaming response" in group(run, "new").row.held
    assert len(server.seen) == 1


def test_shadow_code_cannot_swallow_the_refusal(start: Any, server: Any, client: Any) -> None:
    def old(n: int) -> int:
        return n

    @probation.trial(old=old)
    def new(n: int) -> int:
        try:
            client.post("/charge", json={"amount": n})
        except Exception:
            pass
        return n

    run = start(packages=["tests"])
    new(1)
    assert compared(run) == (0, 1, 0)
    assert server.seen == []
    assert "made by the new version only" in summaries(run)[0]


@pytest.mark.parametrize("changed", ["/customers/{}/card?full=1", "/refunds/{}"])
def test_data_in_urls_is_not_stored(start: Any, client: Any, changed: str) -> None:
    secret = "".join(chr(ord(c) + 1) for c in "bmjdf")  # not a word in this file

    def old() -> None:
        client.post(f"/customers/{secret}/card")

    @probation.trial(old=old)
    def new() -> None:
        client.post(changed.format(secret))

    run = start(packages=["tests"])
    new()
    assert compared(run) == (0, 1, 0)
    (cluster,) = run.store.clusters()
    assert "/customers/*/card" in cluster.summary
    assert secret not in json.dumps(cluster.example) + cluster.summary


def test_examples_do_not_show_the_insides_of_a_client(start: Any, server: Any) -> None:
    @probation.trial(old=lambda client: client.get("/a").json()["path"])
    def fetch(client: httpx.Client) -> str:
        return str(client.get("/a").json()["path"]) + "!"

    run = start()
    with httpx.Client(base_url=server.url) as client:
        fetch(client)
    run.drain()
    (cluster,) = run.store.clusters()
    assert cluster.example["input"] == {"client": "Client"}
