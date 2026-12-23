from __future__ import annotations

from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import pytest

import probation
from probation import Policy

FAST = {
    "sample_rate": 1.0,
    "shadow_budget": 100.0,
    "max_mismatch_rate": 0.05,  # 59 clean calls
    "canary_calls": 20,
    "canary_seconds": 0.0,
}


@pytest.fixture
def start(tmp_path: Path) -> Iterator[Callable[..., Any]]:
    """Start probation with quick settings; stops it after the test."""

    def begin(**settings: Any) -> Any:
        packages = settings.pop("packages", ())
        store = settings.pop("store", tmp_path / "state.db")
        return probation.start(store, Policy(**{**FAST, **settings}), packages=packages)

    yield begin
    probation.stop()


def group(run: Any, name: str) -> Any:
    """The group that contains the function called `name`."""
    return next(g for g in run.groups.values() for m in g.members if m.id.endswith(name))


def summaries(run: Any) -> list[str]:
    return [c.summary for c in run.store.clusters()]
