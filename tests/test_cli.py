"""The command line, from the plan in CI to the kill switch in production."""

from __future__ import annotations

import importlib
import json
import sys
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import pytest

import probation
from probation import Policy
from probation.cli import COMMENT_MARKER, main

from .conftest import FAST, Project, group

OLD = """
    import smtplib
    LIMIT = 1

    def price(n): return n * 2
    def tax(n): return n
    def mail(to): smtplib.SMTP(to)
    """
NEW = """
    import smtplib
    LIMIT = 2

    def price(n): return n * 3
    def tax(n): return n + 0
    def mail(to): return smtplib.SMTP(to)
    def fresh(): return 1
    """


@pytest.fixture
def cli(
    project: Project, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: Any
) -> Iterator[Callable[..., tuple[int, str, str]]]:
    project.commit(app=OLD)
    project.commit(app=NEW)
    monkeypatch.chdir(tmp_path)

    def run(*args: str) -> tuple[int, str, str]:
        capsys.readouterr()
        code = main(args)
        out, err = capsys.readouterr()
        return code, out, err

    yield run
    probation.stop()


def serve(bundle: str = "probation.bundle.json", **settings: Any) -> tuple[Any, Any]:
    importlib.invalidate_caches()
    sys.modules.pop("app", None)
    app = importlib.import_module("app")
    run = probation.install(bundle, store="state.db", policy=Policy(**{**FAST, **settings}))
    return app, run


def test_plan_lists_everything_with_reasons(cli: Callable[..., Any]) -> None:
    code, out, _ = cli("plan", "--repo", "repo", "--base", "HEAD~1")
    assert code == 0
    assert out.startswith("3 changed functions: 2 on probation, 1 without")
    assert "app:price  app.py:4" in out
    assert "uses smtplib, which sends email" in out
    assert "Changed outside functions: not covered\n  app:LIMIT" in out
    assert "New functions: no old version to compare with\n  app:fresh" in out


def test_long_plans_fit_into_a_comment(cli: Callable[..., Any], project: Project) -> None:
    names = [f"a_function_with_a_rather_long_name_{n}" for n in range(1500)]
    project.commit(many="".join(f"def {name}(): return 1\n" for name in names))
    code, out, _ = cli("plan", "--repo", "repo", "--base", "HEAD~1", "--format", "markdown")
    assert code == 0
    assert 50_000 < len(out) < 65_536
    assert out.count("<details>") == out.count("</details>")
    assert out.endswith("This is not all: `probation plan` shows the rest.\n")


def test_misspelled_source_folder(cli: Callable[..., Any], project: Project) -> None:
    settings = '[tool.probation]\nsource = ["scr", "."]\n'
    (project.root / "pyproject.toml").write_text(settings)
    code, _, err = cli("plan", "--repo", "repo", "--base", "HEAD~1")
    assert (code, err) == (2, "probation: [tool.probation] source: no Python files in scr\n")


def test_wrong_file_for_promoted(cli: Callable[..., Any], tmp_path: Path) -> None:
    options = ("--repo", "repo", "--base", "HEAD~1")
    assert cli("build", *options)[0] == 0
    (tmp_path / "status.txt").write_text("app:price\n  shadow")
    for name in ("status.txt", "missing.json", "probation.bundle.json"):
        code, _, err = cli("plan", *options, "--carry", "probation.bundle.json", "--promoted", name)
        assert code == 2
        assert "is not the output of `probation status --json`" in err


def test_strict_plan_fails_when_something_is_unprotected(cli: Callable[..., Any]) -> None:
    assert cli("plan", "--repo", "repo", "--base", "HEAD~1", "--strict")[0] == 1
    assert cli("plan", "--repo", "repo", "--base", "HEAD", "--strict")[0] == 0


def test_markdown_plan_is_a_pull_request_comment(cli: Callable[..., Any]) -> None:
    _, out, _ = cli("plan", "--repo", "repo", "--base", "HEAD~1", "--format", "markdown")
    assert out.startswith(COMMENT_MARKER)
    assert "| `app:price` | `app.py:4` | - |" in out
    assert "| `app:mail` | `app.py:6` | uses smtplib, which sends email |" in out


def test_json_plan(cli: Callable[..., Any]) -> None:
    _, out, _ = cli("plan", "--repo", "repo", "--base", "HEAD~1", "--format", "json")
    plan = json.loads(out)
    assert [c["function"] for c in plan["on_probation"]] == ["app:price", "app:tax"]
    assert plan["unsupported"][0]["reasons"] == ["uses smtplib, which sends email"]


def test_the_whole_life_of_a_change(cli: Callable[..., Any]) -> None:
    assert cli("build", "--repo", "repo", "--base", "HEAD~1")[0] == 0
    app, run = serve()
    for n in range(1, 80):
        assert app.price(n) == n * 2
        assert app.tax(n) == n
    run.drain()

    _, out, _ = cli("status", "--store", "state.db")
    assert "app:price\n  shadow\n  79 calls compared, 79 mismatched" in out
    assert "waiting: 1 unexplained difference" in out
    assert "app:tax\n  canary (1% of calls)" in out
    assert "Without probation (the new version serves)\n  app:mail" in out

    _, out, _ = cli("diffs", "price", "--store", "state.db")
    cluster = out.split()[0]
    assert "x79  unexplained" in out
    assert "result: larger, by more than 1%" in out

    code, out, _ = cli("approve", cluster, "--store", "state.db", "--by", "ann")
    assert code == 0
    assert "Counting starts again" in out
    assert cli("approve", cluster, "--store", "state.db")[0] == 2  # already done
    run._tick(flush=True)
    for n in range(1, 80):
        app.price(n)
    run.drain()
    _, out, _ = cli("status", "--store", "state.db")
    assert "79 calls compared, 0 mismatched, 79 different as approved" in out
    assert "app:price\n  canary" in out

    code, out, _ = cli("rollback", "app:price", "--store", "state.db", "--reason", "too scary")
    assert code == 0
    run._tick(flush=False)
    assert group(run, ":price").rolled_back == "too scary"
    assert {app.price(1) for _ in range(200)} == {2}
    _, out, _ = cli("status", "--store", "state.db")
    assert "app:price\n  rolled back: too scary" in out


def test_one_variable_sets_the_store_for_both_sides(
    cli: Callable[..., Any], monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("PROBATION_STORE", str(tmp_path / "shared.db"))
    cli("build", "--repo", "repo", "--base", "HEAD~1")
    importlib.invalidate_caches()
    sys.modules.pop("app", None)
    importlib.import_module("app")
    probation.install("probation.bundle.json")
    code, out, _ = cli("status")
    assert code == 0 and "app:price\n  shadow" in out
    assert (tmp_path / "shared.db").exists()


def test_status_shows_the_policy_of_the_workers(cli: Callable[..., Any]) -> None:
    cli("build", "--repo", "repo", "--base", "HEAD~1")
    serve(max_mismatch_rate=0.25)
    out = cli("status", "--store", "state.db")[1]
    assert "waiting: 0 of the 11 calls that show a mismatch rate below 25.00%" in out


def test_an_unproven_function_survives_the_next_release(
    cli: Callable[..., Any], project: Project
) -> None:
    cli("build", "--repo", "repo", "--base", "HEAD~1", "-o", "one.json")
    app, run = serve("one.json", canary_steps=(0.5,), canary_calls=1)
    for n in range(1, 400):
        app.tax(n)
        if n % 80 == 0:
            run.drain()
    assert app.price(5) == 10
    assert group(run, ":tax").stage == "promoted"
    _, status, _ = cli("status", "--store", "state.db", "--json")
    Path("status.json").write_text(status)
    probation.stop()

    project.commit(app=NEW.replace("return n + 0", "return n + 0 + 0"))
    where = ("--repo", "repo", "--base", "HEAD~1", "-o", "two.json")
    code, out, _ = cli("build", *where, "--carry", "one.json", "--promoted", "status.json")
    assert code == 0, out
    app, run = serve("two.json")
    assert app.price(5) == 10  # still the version from two releases ago
    assert {m.id for g in run.groups.values() for m in g.members} == {"app:price", "app:tax"}

    # The newest release is shown and acted on, not the finished group from the last one.
    out = cli("status", "--store", "state.db")[1]
    assert out.count("app:tax") == 1
    assert cli("status", "--store", "state.db", "--all")[1].count("app:tax") == 2
    assert cli("rollback", "app:tax", "--store", "state.db")[0] == 0
    run._tick(flush=False)
    assert group(run, ":tax").rolled_back


@pytest.mark.parametrize(
    ("args", "message"),
    [
        (["status", "--store", "missing.db"], "no state at missing.db"),
        (["plan", "--repo", "repo", "--base", "nowhere"], "nowhere"),
        (["plan", "--repo", ".", "--base", "HEAD"], "git"),
    ],
)
def test_mistakes_get_one_clear_line(
    cli: Callable[..., Any], args: list[str], message: str
) -> None:
    code, _, err = cli(*args)
    assert code == 2
    assert err.startswith("probation: ")
    assert message in err
    assert len(err.splitlines()) == 1


def test_ambiguous_rollback_is_refused(cli: Callable[..., Any]) -> None:
    cli("build", "--repo", "repo", "--base", "HEAD~1")
    serve()
    code, _, err = cli("rollback", "app:", "--store", "state.db")
    assert code == 2
    assert "matches more than one group: app:price, app:tax" in err
