"""How long until every worker is back on the old version? python -m eval.rollback

Four uvicorn workers serve the new version of `list_invoices` to half of the users. One
client per worker keeps asking as such a user. Then either a person rolls back, or one
worker gets the only request that the new version answers wrongly. For each worker we
measure the time until it answers with the old version again, for good.
"""

from __future__ import annotations

import argparse
import threading
import time
from collections.abc import Callable
from typing import Any

from .harness import read_service, save
from .scenarios import ALL
from .workers import Client, Service, workers

WORKERS = 4
POLICY = {
    "sample_rate": 1.0, "shadow_budget": 100.0, "max_mismatch_rate": 0.05,
    "canary_steps": (0.5,), "canary_calls": 10**9, "canary_seconds": 0.0,
}  # fmt: skip
BUG = (
    '"size": size, "more": len(rows) > size}',
    '"size": size, "more": len(rows) > size or size == 13}',
)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--rounds", type=int, default=10)
    args = parser.parse_args()
    before = read_service()
    after = ALL["new_field"].apply(before)
    name = "billing/invoices.py"
    assert after[name].count(BUG[0]) == 1
    after[name] = after[name].replace(*BUG)
    results: dict[str, list[list[dict[str, float]]]] = {"manual": [], "automatic": []}
    for _ in range(args.rounds):
        for kind, found in results.items():
            with workers(before, after, WORKERS, POLICY) as service:
                found.append(measure(service, kind))
    for kind, rounds in results.items():
        times = sorted(r["ms"] for one in rounds for r in one)
        middle = times[len(times) // 2]
        print(f"{kind:10} median {middle:.0f} ms, worst {times[-1]:.0f} ms, n={len(times)}")
    if args.rounds >= 10:
        print("saved", save("rollback", results, workers=WORKERS, poll_ms=50))


def reach_canary(service: Service) -> tuple[Any, str]:
    """Traffic and an approval, until all workers serve the canary. Returns a user who gets it."""
    from probation.store import SQLiteStore

    store = SQLiteStore(service.store)
    clients = [Client(port) for port in service.ports]
    end = time.monotonic() + 60
    while time.monotonic() < end:
        for client in clients:
            for customer in range(1, 16):
                client.ask("GET", f"/customers/{customer}/invoices")
        for cluster in store.clusters():
            if not cluster.approved:
                store.approve(cluster.id, "reviewer")
        if all(row.stage == "canary" for row in store.load().values()):
            break
    for user in map("user-{}".format, range(1000)):
        answers = [c.ask("GET", "/customers/1/invoices", user=user)[1] for c in clients]
        if all("size" in a for a in answers):
            return store, user
    raise RuntimeError("no worker serves the canary")


def measure(service: Service, kind: str) -> list[dict[str, float]]:
    store, user = reach_canary(service)
    answers: list[list[tuple[float, bool]]] = [[] for _ in service.ports]
    stop = threading.Event()

    def ask(port: int, seen: list[tuple[float, bool]]) -> None:
        client = Client(port)
        while not stop.is_set():
            _, answer = client.ask("GET", "/customers/1/invoices", user=user)
            seen.append((time.perf_counter(), "size" in answer))

    threads = [
        threading.Thread(target=ask, args=pair) for pair in zip(service.ports, answers, strict=True)
    ]
    for thread in threads:
        thread.start()
    time.sleep(0.5)
    act: Callable[[], object]
    if kind == "manual":
        (group,) = store.load()
        act = lambda: store.rollback(group, "measured")  # noqa: E731
        began = time.perf_counter()
        act()
    else:
        trigger = Client(service.ports[0])
        trigger.ask("GET", "/customers/1/invoices", {"size": 13}, user=user)
        began = time.perf_counter()  # the one wrong answer has just reached a user
    time.sleep(1.0)
    stop.set()
    for thread in threads:
        thread.join()
    store.close()
    found = []
    for worker, seen in enumerate(answers):
        last_new = max(i for i, (_, new) in enumerate(seen) if new)
        if last_new + 1 >= len(seen):
            raise RuntimeError(f"worker {worker} never rolled back")
        late = sum(1 for at, new in seen if new and at > began)
        found.append({"worker": worker, "ms": (seen[last_new + 1][0] - began) * 1000,
                      "answers_after": late})  # fmt: skip
    return found


if __name__ == "__main__":
    main()
