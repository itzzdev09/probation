"""Runs one change to the billing service through probation, from git to a decision.

Everything is real except time: the change is committed to a git repository, planned and
built with the command line, installed into the running FastAPI application, and driven
with requests that use Postgres and an HTTP provider. To finish in seconds instead of a
day, most requests reach the changed code, every call is compared instead of one in ten,
and the canary is shorter. The evidence needed to leave shadow is the default.
"""

from __future__ import annotations

import asyncio
import contextlib
import importlib
import io
import json
import os
import platform
import re
import subprocess
import sys
import tempfile
import time
import uuid
from collections.abc import Callable, Iterator
from concurrent.futures import ProcessPoolExecutor, as_completed
from dataclasses import dataclass
from datetime import datetime
from multiprocessing import get_context
from pathlib import Path
from typing import Any
from urllib.parse import urlencode

SERVICE = Path(__file__).parent / "service"
RESULTS = Path(__file__).parent / "results"
DATABASE_URL = os.environ.get("DATABASE_URL", "postgresql://postgres@localhost/probation")
JOBS = min(10, max(1, (os.cpu_count() or 1) - 1))  # each trial keeps about one core busy

COMPRESSED = {
    "sample_rate": 1.0,
    "shadow_budget": 1000.0,
    "queue_size": 5000,
    "canary_steps": (0.05, 0.25, 0.5),
    "canary_calls": 100,
    "canary_seconds": 0.0,
}


def read_service() -> dict[str, str]:
    return {
        path.relative_to(SERVICE).as_posix(): path.read_text(encoding="utf-8")
        for path in sorted(SERVICE.rglob("*.py"))
    }


@dataclass(frozen=True)
class Trial:
    """One change, one seed."""

    name: str
    before: dict[str, str]
    after: dict[str, str]
    traffic: tuple[str, ...]
    seed: int = 1
    approve: str = ""
    policy: tuple[tuple[str, Any], ...] = ()
    max_requests: int = 15_000


def commit_versions(root: Path, before: dict[str, str], after: dict[str, str]) -> None:
    def git(*args: str) -> None:
        who = ["-c", "user.name=eval", "-c", "user.email=eval@example.com"]
        quiet = ["-c", "core.autocrlf=false", "-c", "gc.auto=0"]
        subprocess.run(["git", *who, *quiet, *args], cwd=root, check=True, capture_output=True)

    git("init", "-q")
    for files in (before, after):
        for name, text in files.items():
            path = root / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text, encoding="utf-8", newline="\n")
        git("add", "-A")
        git("commit", "-q", "--allow-empty", "-m", "version")


def cli(*args: str) -> str:
    from probation.cli import main

    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        code = main(list(args))
    if code:
        raise RuntimeError(f"probation {args[0]} failed: {out.getvalue()}")
    return out.getvalue()


@contextlib.contextmanager
def private_schema() -> Iterator[str]:
    """A database URL whose tables nobody else sees."""
    import psycopg

    name = f"eval_{uuid.uuid4().hex[:12]}"
    with psycopg.connect(DATABASE_URL, autocommit=True) as admin:
        admin.execute(f"CREATE SCHEMA {name}")
        joiner = "&" if "?" in DATABASE_URL else "?"
        try:
            yield f"{DATABASE_URL}{joiner}options=-csearch_path%3D{name}"
        finally:
            admin.execute(f"DROP SCHEMA {name} CASCADE")


@contextlib.contextmanager
def running_service(
    root: Path, seed: int, now: datetime | None = None
) -> Iterator[tuple[Any, Any, Any]]:
    """Import the application from `root`, with its own tables and its own provider."""
    import psycopg

    from .provider import Provider
    from .traffic import seed_database

    with private_schema() as url, psycopg.connect(url) as conn:
        conn.execute((SERVICE / "schema.sql").read_text(encoding="utf-8"))
        world = seed_database(conn, seed, now)
        conn.execute("ANALYZE customers, invoices, payments")
        conn.commit()
        provider = Provider().start()
        os.environ.update(DATABASE_URL=url, PROVIDER_URL=provider.url)
        sys.path.insert(0, str(root))
        try:
            app = importlib.import_module("billing.app")
            try:
                yield app, world, provider
            finally:
                app.pool.close()
        finally:
            sys.path.remove(str(root))
            for name in [n for n in sys.modules if n.partition(".")[0] == "billing"]:
                del sys.modules[name]
            provider.shutdown()


@dataclass(frozen=True)
class Answer:
    status: int
    body: bytes


async def ask(app: Any, call: Any) -> Answer:
    """One request, straight into the ASGI application."""
    content = b"" if call.json is None else json.dumps(call.json).encode()
    scope = {
        "type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1", "scheme": "http",
        "method": call.method, "path": call.path, "raw_path": call.path.encode(),
        "root_path": "", "query_string": urlencode(call.params or {}, doseq=True).encode(),
        "headers": [(b"host", b"service"), (b"content-type", b"application/json"),
                    (b"content-length", str(len(content)).encode()),
                    (b"x-user", call.user.encode())],
        "client": ("127.0.0.1", 1), "server": ("service", 80),
    }  # fmt: skip
    status, body = 0, b""
    done = asyncio.Event()

    async def receive() -> dict[str, Any]:
        if done.is_set():
            return {"type": "http.disconnect"}
        done.set()
        return {"type": "http.request", "body": content, "more_body": False}

    async def send(message: dict[str, Any]) -> None:
        nonlocal status, body
        status = message.get("status", status)
        body += message.get("body", b"")

    try:
        await app(scope, receive, send)
    except Exception:  # the framework has already answered with a 500
        status = status or 500
    return Answer(status, body)


async def drive(app: Any, calls: Iterator[Any], count: int, each: Callable[..., bool]) -> int:
    """Send requests one by one until `each(number, call, answer)` returns False."""
    for number, call in enumerate(calls, 1):
        if not each(number, call, await ask(app, call)) or number == count:
            return number
    return 0


def run_trial(trial: Trial) -> dict[str, Any]:
    """Put the change on probation and send traffic until there is a decision."""
    started = time.perf_counter()
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as folder:
        root = Path(folder)
        commit_versions(root, trial.before, trial.after)
        bundle = root / "bundle.json"
        cli("build", "--base", "HEAD~1", "--repo", str(root), "-o", str(bundle))
        plan = json.loads(cli("plan", "--base", "HEAD~1", "--repo", str(root), "--format", "json"))
        result: dict[str, Any] = {"name": trial.name, "seed": trial.seed}
        refused = {c["function"]: c["reasons"] for c in plan["unsupported"]}
        if refused:
            return result | {"outcome": "refused", "refused": refused}
        with running_service(root, trial.seed) as (module, world, provider):
            result |= _probation(trial, root, bundle, module, world, provider)
    return result | {"seconds": round(time.perf_counter() - started, 1)}


def _probation(
    trial: Trial, root: Path, bundle: Path, module: Any, world: Any, provider: Any
) -> dict[str, Any]:
    import probation
    from probation.context import Version

    from .traffic import calls

    policy = probation.Policy(**{**COMPRESSED, **dict(trial.policy)})
    run = probation.install(bundle, store=root / "state.db", policy=policy)
    if run.unsupported:
        refused = dict(run.unsupported)
        probation.stop()
        return {"outcome": "refused", "refused": refused}
    seen: dict[str, Any] = {
        "first": None, "affected": 0, "approvals": 0, "created": 0, "canary": 0,
    }  # fmt: skip
    judge_mismatch, take_time = run._mismatch, run._time

    def compared() -> int:
        return sum(run.stats[k] for k in ("matched", "mismatched", "expected"))

    def spy(job: Any, found: Any, lines: Any) -> None:
        before = run.stats["mismatched"]
        position = compared() + 1
        judge_mismatch(job, found, lines)
        if run.stats["mismatched"] > before:  # nobody has approved this difference
            seen["first"] = seen["first"] or position
            seen["affected"] += job.version is Version.NEW

    def count(group: Any, version: Any, *rest: Any) -> None:
        seen["canary"] += version is Version.NEW
        take_time(group, version, *rest)

    run._mismatch, run._time = spy, count

    def look() -> str | None:
        """What has been decided so far."""
        run.drain()
        groups = list(run.groups.values())
        if any(g.rolled_back for g in groups):
            return "rolled back"
        if all(g.stage == "promoted" for g in groups):
            return "approved" if seen["approvals"] else "promoted"
        if trial.approve:
            for cluster in run.store.clusters():
                if not cluster.approved and re.search(trial.approve, cluster.summary):
                    run.store.approve(cluster.id, "reviewer")
                    seen["approvals"] += 1
            run._tick(flush=True)
        return None

    decided: str | None = None
    extra = 0  # requests after the evidence was clear, to see how often it happens

    def each(number: int, call: Any, answer: Answer) -> bool:
        nonlocal decided, extra
        seen["created"] += call.kind == "invoice" and answer.status == 200
        if number % 50:
            return True
        decided = look()
        rows = [g.row for g in run.groups.values()]
        if any(r.unexplained for r in rows) or all(r.matched >= 4000 for r in rows):
            extra += 50
        return decided is None and extra < 500

    requests = asyncio.run(drive(module.app, calls(world, trial.seed, trial.traffic),
                                 trial.max_requests, each))  # fmt: skip
    decided = decided or look()
    rows = [g.row for g in run.groups.values()]
    if decided is None:
        blocked = any(r.unexplained for r in rows)
        unproven = any(r.unproven for r in rows)
        decided = "blocked" if blocked else "unproven" if unproven else "undecided"
    clusters = [
        {"summary": c.summary, "count": c.count, "approved": bool(c.approved),
         "example": c.example}
        for c in run.store.clusters()
    ]  # fmt: skip
    with module.pool.connection() as conn:
        payments = conn.execute("SELECT count(*) AS n FROM payments").fetchone()["n"]
        invoices = conn.execute("SELECT count(*) AS n FROM invoices").fetchone()["n"]
    seeded = sum(world.counts.values())
    result = {
        "outcome": decided,
        "requests": requests,
        "compared": compared(),
        "first_difference_at": seen["first"],
        "canary_calls": seen["canary"],  # served by the new version before the decision
        "wrong_canary_calls": seen["affected"],
        "approvals": seen["approvals"],
        "clusters": clusters,
        "unproven": sorted({f"{m}:{line}" for r in rows for m, _, line in r.unproven}),
        "inconclusive": dict(run.stats).get("inconclusive", 0),
        "reasons": {k: v for r in rows for k, v in run.store.inconclusive(r.id).items()},
        "rollback_reason": next((r.reason for r in rows if r.reason), None),
        "internal_errors": run.stats["internal errors"],
        # Two checks that don't trust probation: did a shadow run write anything for real?
        "extra_charges": len(provider.charges()) - payments,
        "extra_invoices": invoices - seeded - seen["created"],
    }
    probation.stop()
    return result


def run_all(
    work: Callable[[Any], dict[str, Any]], jobs: list[Any], processes: int
) -> list[dict[str, Any]]:
    """Run each job in a fresh process, several at a time, and keep their order."""
    results: list[dict[str, Any] | None] = [None] * len(jobs)
    with ProcessPoolExecutor(processes, get_context("spawn"), max_tasks_per_child=1) as pool:
        futures = {pool.submit(work, job): i for i, job in enumerate(jobs)}
        for done, future in enumerate(as_completed(futures), 1):
            results[futures[future]] = future.result()
            if sys.stderr.isatty():
                print(f"\r{done}/{len(jobs)}", end="", file=sys.stderr)
    return [r for r in results if r is not None]


def environment() -> dict[str, Any]:
    root = Path(__file__).parent.parent

    def git(*args: str) -> str:
        return subprocess.run(["git", *args], cwd=root, capture_output=True, text=True).stdout

    return {
        "commit": git("rev-parse", "--short", "HEAD").strip(),
        "modified": bool(git("status", "--porcelain", "src", "eval").strip()),
        "python": platform.python_version(),
        "system": f"{platform.system()} {platform.machine()}",
    }


def save(name: str, results: Any, **details: Any) -> Path:
    RESULTS.mkdir(exist_ok=True)
    path = RESULTS / f"{name}.json"
    content = {"environment": environment(), **details, "results": results}
    path.write_text(json.dumps(content, indent=1, default=str) + "\n", encoding="utf-8")
    return path
