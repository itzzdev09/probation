"""What probation costs the caller: python -m eval.latency [--no-service]

1. Single calls of a tiny function, timed one by one and interleaved, against the same
   function without probation. This isolates what the caller pays: no shadow thread runs.
2. Requests to two uvicorn workers that run the same release, one with probation at its
   default settings and one without. Every request goes to both, in random order.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import random
import subprocess
import sys
import tempfile
from collections.abc import Callable
from pathlib import Path
from time import perf_counter_ns
from typing import Any

import probation

from .harness import read_service, save
from .scenarios import ALL

BLOCKS, CALLS = 60, 2000
ORDER = {"customer": 17, "items": [{"name": "seat", "price": "19.99", "quantity": 2}] * 5}


def _plain(order: dict[str, Any]) -> int:
    return len(order["items"])


async def _plain_async(order: dict[str, Any]) -> int:
    return len(order["items"])


def _old_outer(order: dict[str, Any]) -> int:
    return inner(order)


def _old_inner(order: dict[str, Any]) -> int:
    return len(order["items"])


@probation.trial(old=_old_inner)
def inner(order: dict[str, Any]) -> int:
    return len(order["items"]) + 0


@probation.trial(old=_old_outer)
def outer(order: dict[str, Any]) -> int:
    return inner(order) + 0


async def _old_async(order: dict[str, Any]) -> int:
    return len(order["items"])


@probation.trial(old=_old_async)
async def on_trial_async(order: dict[str, Any]) -> int:
    return len(order["items"]) + 0


def plain_outer(order: dict[str, Any]) -> int:
    return _plain(order)


def time_calls(function: Callable[[Any], Any]) -> list[int]:
    clock, times = perf_counter_ns, [0] * CALLS
    for i in range(CALLS):
        start = clock()
        function(ORDER)
        times[i] = clock() - start
    return times


def time_async(function: Callable[[Any], Any]) -> list[int]:
    async def main() -> list[int]:
        clock, times = perf_counter_ns, [0] * CALLS
        for i in range(CALLS):
            start = clock()
            await function(ORDER)
            times[i] = clock() - start
        return times

    return asyncio.run(main())


def at(times: list[int], share: float) -> float:
    return sorted(times)[int(len(times) * share)] / 1000


def single_calls(stage: str, settings: dict[str, Any]) -> list[dict[str, Any]]:
    """Added time per call in one situation, for each kind of function."""
    policy = probation.Policy(
        max_mismatch_rate=0.05, canary_calls=1, canary_seconds=0.0, queue_size=10 * CALLS,
        **settings,
    )  # fmt: skip
    pairs = [
        ("function", _plain, inner, time_calls),
        ("function in a function", plain_outer, outer, time_calls),
        ("async function", _plain_async, on_trial_async, time_async),
    ]
    found = []
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as folder:
        run = probation.start(Path(folder) / "state.db", policy, packages=["eval"])
        for group in run.groups.values():
            assert not group.held, group.held
            if stage != "shadow":  # skip the evidence: only the cost matters here
                group.stage = stage
                group.share = 0.5
                run._refresh_mode(group)
        run.stopping = True  # no background thread may change the stage or disturb the timing
        run.wake.set()
        run.jobs.put(None)
        run.worker.thread.join()
        for name, bare, tried, timer in pairs:
            without: list[int] = []
            with_it: list[int] = []
            timer(bare), timer(tried)
            for _ in range(BLOCKS):
                without += timer(bare)
                with_it += timer(tried)
                _empty(run)
            row: dict[str, Any] = {"kind": name, "base_p50": round(at(without, 0.5), 3)}
            for p in (50, 99):
                row[f"p{p}"] = round(at(with_it, p / 100) - at(without, p / 100), 3)
            found.append(row)
    return found


def _empty(run: Any) -> None:
    """Drop what was queued, so that shadow work doesn't run during the next block."""
    while not run.jobs.empty():
        run.jobs.get_nowait()


SITUATIONS = {
    "not sampled": ("shadow", {"sample_rate": 1e-12}),
    "sampled": ("shadow", {"sample_rate": 1.0, "shadow_budget": 1e6}),
    "canary, not sampled": ("canary", {"sample_rate": 1e-12, "canary_sample_rate": 0.0}),
    "promoted": ("promoted", {"sample_rate": 1e-12}),
}


def requests(count: int) -> list[dict[str, Any]]:
    """The same requests to a worker with and one without probation."""
    from .traffic import calls
    from .workers import Client, workers

    before = read_service()
    after = before
    for name in ("comprehension", "sql_layout", "guard_clause", "async_cleanup"):
        after = ALL[name].apply(after)
    times: dict[bool, list[int]] = {True: [], False: []}
    rng = random.Random(1)
    with workers(before, after, 2, {}, (True, False)) as service:
        clients = {True: Client(service.ports[0]), False: Client(service.ports[1])}
        stream = calls(service.world, 1)
        for number in range(count + 200):
            call = next(c for c in stream if c.kind != "pay")  # paying twice isn't the same twice
            for on in rng.sample([True, False], 2):
                start = perf_counter_ns()
                clients[on].ask(call.method, call.path, call.params, call.json, call.user)
                if number >= 200:  # both are warm
                    times[on].append(perf_counter_ns() - start)
    return [
        {
            "probation": on,
            **{f"p{p}_ms": round(at(times[on], p / 100) / 1000, 3) for p in (50, 90, 99)},
        }
        for on in (False, True)
    ]


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--no-service", action="store_true")
    parser.add_argument("--requests", type=int, default=6000)
    parser.add_argument("--only", help="run one situation and print it (used internally)")
    args = parser.parse_args()
    if args.only:
        print(json.dumps(single_calls(*SITUATIONS[args.only])))
        return
    singles = {}
    for name in SITUATIONS:  # each in its own process
        command = [sys.executable, "-m", "eval.latency", "--only", name]
        singles[name] = json.loads(subprocess.run(command, check=True, capture_output=True).stdout)
        for row in singles[name]:
            print(f"{name:20} {row['kind']:24} p50 +{row['p50']:.2f} us  p99 +{row['p99']:.2f} us")
    results: dict[str, Any] = {"calls": singles}
    if not args.no_service:
        results["requests"] = requests(args.requests)
        for row in results["requests"]:
            print(row)
    print("saved", save("latency", results, samples=BLOCKS * CALLS))


if __name__ == "__main__":
    main()
