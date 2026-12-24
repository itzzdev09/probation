"""From compared calls to a decision: clusters, proven lines, approval."""

from __future__ import annotations

from decimal import Decimal
from typing import Any

import probation

from .conftest import group, summaries


def test_one_cluster_for_each_kind_of_difference(start: Any) -> None:
    def old(n: int, name: str) -> dict[str, Any]:
        return {"total": Decimal(n), "name": name, "tags": ["a", "b"]}

    @probation.trial(old=old)
    def new(n: int, name: str) -> dict[str, Any]:
        total = Decimal(n) + (Decimal("0.01") if n % 2 else 0)
        return {"total": total, "name": name.upper() if n % 3 == 0 else name, "tags": ["a", "b"]}

    run = start(packages=["tests"])
    for n in range(100, 160):
        new(n, f"customer number {n}")
    run.drain()
    found = {c.summary: c.count for c in run.store.clusters()}
    row = group(run, "new").row
    assert sum(found.values()) == row.mismatched
    assert set(found) == {
        "result['total']: larger, within 1%",
        "result['name']: text differs only in case",
        "result['name']: text differs only in case; result['total']: larger, within 1%",
    }


def test_lines_are_proven_only_by_matching_calls(start: Any) -> None:
    def old(n: int) -> int:
        return n

    @probation.trial(old=old)
    def new(n: int) -> int:
        if n == 7:
            n += 1
            n -= 1
        elif n > 90:
            return n + 1
        return n

    run = start(packages=["tests"])
    for n in range(7):
        new(n)
    run.drain()
    before = len(group(run, "new").row.unproven)
    new(7)
    new(95)
    run.drain()
    row = group(run, "new").row
    assert before == 3
    assert len(row.unproven) == 1  # the line that returned a wrong result
    assert row.mismatched == 1


def test_a_rare_line_blocks_promotion_until_it_runs(start: Any) -> None:
    def old(n: int) -> str:
        return "big" if n > 1000 else "small"

    @probation.trial(old=old)
    def new(n: int) -> str:
        if n > 1000:
            return "big"
        return "small"

    run = start(packages=["tests"])
    for n in range(200):
        new(n)
    run.drain()
    row = group(run, "new").row
    assert (row.stage, len(row.unproven)) == ("shadow", 1)
    new(1001)
    run.drain()
    assert group(run, "new").row.stage == "canary"


def test_approved_differences_let_a_change_through(start: Any) -> None:
    def old(n: int) -> int:
        return n // 2

    @probation.trial(old=old)
    def new(n: int) -> int:
        return round(n / 2 + 0.01)

    run = start(packages=["tests"])
    for n in range(100, 200):
        new(n)
    run.drain()
    row = group(run, "new").row
    assert row.stage == "shadow"
    assert row.matched == 50
    (cluster,) = run.store.clusters()
    assert cluster.count == 50
    assert run.store.approve(cluster.id, "ann") == [row.id]
    run._tick(flush=True)
    for n in range(100, 200):
        new(n)
    run.drain()
    row = group(run, "new").row
    assert (row.matched, row.expected, row.stage) == (50, 50, "canary")


def test_differences_hidden_behind_an_approved_one_show_up_later(start: Any) -> None:
    """Approving `larger` must not wave through `smaller`."""

    def old(n: int) -> int:
        return n

    @probation.trial(old=old)
    def new(n: int) -> int:
        return n + 1 if n < 500 else n - 1

    run = start(packages=["tests"])
    new(100)
    run.drain()
    (cluster,) = run.store.clusters()
    run.store.approve(cluster.id, "ann")
    run._tick(flush=True)
    for n in range(100, 300):
        new(n)
    new(900)
    run.drain()
    assert group(run, "new").row.stage == "shadow"
    assert len(summaries(run)) == 2
