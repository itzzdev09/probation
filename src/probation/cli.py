"""Command line: plan, build, status, diffs, approve, rollback."""

from __future__ import annotations

import argparse
import getpass
import json
import os
import sys
import time
from collections.abc import Sequence
from itertools import groupby
from typing import Any

from .api import DEFAULT_STORE
from .bundle import DEFAULT_BUNDLE, Bundle
from .errors import ProbationError
from .evidence import rate_limit
from .gitio import Repo
from .machine import GroupRow, judge, share
from .plan import Config, Plan, make_plan
from .policy import Policy
from .store import Release, SQLiteStore


def main(argv: Sequence[str] | None = None) -> int:
    parser = _parser()
    args = parser.parse_args(argv)
    try:
        code: int = args.run(args)
        return code
    except ProbationError as exc:
        print(f"probation: {exc}", file=sys.stderr)
        return 2


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="probation", description=__doc__)
    commands = parser.add_subparsers(required=True, metavar="command")

    def command(name: str, run: Any, text: str) -> argparse.ArgumentParser:
        sub = commands.add_parser(name, help=text, description=text)
        sub.set_defaults(run=run)
        return sub

    for name, run, text in (
        ("plan", _plan, "show what goes on probation, what can't, and why"),
        ("build", _build, "package the old versions for release"),
    ):
        sub = command(name, run, text)
        sub.add_argument("--base", default="origin/main", help="what is running now")
        sub.add_argument("--head", default="HEAD", help="what will be deployed")
        sub.add_argument("--repo", default=".", help="path to the git repository")
        sub.add_argument("--only-ai", action="store_true", help="only commits with AI markers")
        sub.add_argument("--carry", metavar="BUNDLE", help="bundle of the running release")
        sub.add_argument(
            "--promoted", metavar="STATUS", help="output of `probation status --json` for it"
        )
        if name == "plan":
            sub.add_argument("--format", choices=("text", "markdown", "json"), default="text")
            sub.add_argument("--strict", action="store_true", help="exit 1 if anything can't go")
        else:
            sub.add_argument("--output", "-o", default=DEFAULT_BUNDLE)

    status = command("status", _status, "show state, calls compared, mismatches, unproven lines")
    status.add_argument("--json", action="store_true")
    status.add_argument("--all", action="store_true", help="include earlier releases")
    diffs = command("diffs", _diffs, "show clustered mismatches with small examples")
    diffs.add_argument("function", nargs="?", help="name or part of it; all if left out")
    approve = command("approve", _approve, "mark a difference as intended")
    approve.add_argument("cluster")
    approve.add_argument("--by", default=None, help="who approves; defaults to the current user")
    rollback = command("rollback", _rollback, "serve the old version everywhere, for good")
    rollback.add_argument("function")
    rollback.add_argument("--reason", default="manual rollback")
    for sub in (status, diffs, approve, rollback):
        sub.add_argument("--store", default=os.environ.get("PROBATION_STORE", DEFAULT_STORE))
    return parser


# -- plan and build ----------------------------------------------------------------


def _make(args: argparse.Namespace) -> tuple[Plan, Config]:
    repo = Repo(args.repo)
    config = Config.load(repo.root)
    older: dict[str, str] = {}
    if args.carry:
        older = Bundle.read(args.carry).unfinished(_promoted(args.promoted))
    plan = make_plan(repo, args.base, args.head, config=config, only_ai=args.only_ai, older=older)
    if plan.empty:  # an empty plan would look like a safe one
        raise ProbationError(f"[tool.probation] source: no Python files in {', '.join(plan.empty)}")
    return plan, config


def _promoted(status: str | None) -> list[str]:
    if status is None:
        return []
    try:
        with open(status, encoding="utf-8") as file:
            groups = json.load(file)["groups"]
        return [g["id"] for g in groups if g["status"] == "promoted"]
    except (OSError, ValueError, LookupError, TypeError) as exc:
        raise ProbationError(
            f"{status} is not the output of `probation status --json`: {exc}"
        ) from exc


def _plan(args: argparse.Namespace) -> int:
    plan, _ = _make(args)
    if args.format == "json":
        print(json.dumps(_plan_json(plan), indent=2))
    elif args.format == "markdown":
        print(plan_markdown(plan))
    else:
        print(_plan_text(plan))
    return 1 if args.strict and _uncovered(plan) else 0


def _uncovered(plan: Plan) -> list[str]:
    """Changes that reach users without probation, apart from new functions."""
    return [c.id for c in plan.unsupported] + plan.values + plan.unparsed + plan.unnamed


def _build(args: argparse.Namespace) -> int:
    plan, config = _make(args)
    Bundle.from_plan(plan, config.allow).write(args.output)
    print(
        f"{args.output}: {_count(len(plan.on_probation), 'function')} on probation, "
        f"{len(plan.unsupported)} shipping without it"
    )
    return 0


def _plan_json(plan: Plan) -> dict[str, Any]:
    return {
        "base": plan.base,
        "head": plan.head,
        "on_probation": [
            {"function": c.id, "path": c.path, "line": c.line, "group": c.group}
            for c in plan.on_probation
        ],
        "unsupported": [
            {"function": c.id, "path": c.path, "line": c.line, "reasons": c.reasons}
            for c in plan.unsupported
        ],
        "changed_values": plan.values,
        "new_functions": plan.new_functions,
        "removed_functions": plan.removed_functions,
        "skipped": plan.skipped,
        "carried": plan.carried,
        "unparsed": plan.unparsed,
        "unnamed": plan.unnamed,
        "uncovered": _uncovered(plan),
    }


def _count(n: int, noun: str) -> str:
    return f"{n} {noun}{'' if n == 1 else 's'}"


def _title(plan: Plan) -> str:
    return (
        f"{_count(len(plan.changes), 'changed function')}: "
        f"{len(plan.on_probation)} on probation, {len(plan.unsupported)} without"
    )


def _plan_text(plan: Plan) -> str:
    lines = [_title(plan)]
    if plan.on_probation:
        lines += ["", "On probation (the old version serves until the new one is proven)"]
        for number, ids in enumerate(plan.groups.values(), 1):
            for fid in ids:
                change = next(c for c in plan.changes if c.id == fid)
                together = f"  group {number}" if len(ids) > 1 else ""
                old = "  compared with an earlier release" if fid in plan.carried else ""
                lines.append(f"  {fid}  {change.path}:{change.line}{together}{old}")
    if plan.unsupported:
        lines += ["", "Without probation (the new version serves right after the deploy)"]
        for change in plan.unsupported:
            lines.append(f"  {change.id}  {change.path}:{change.line}")
            lines += [f"      {reason}" for reason in change.reasons]
    for title, items in _notes(plan):
        lines += ["", title, *(f"  {item}" for item in items)]
    return "\n".join(lines)


def _notes(plan: Plan) -> list[tuple[str, list[str]]]:
    notes = [
        ("Changed outside functions: not covered", plan.values),
        ("New functions: no old version to compare with", plan.new_functions),
        ("Skipped by configuration or --only-ai", plan.skipped),
        ("Files that can't be parsed: not covered", plan.unparsed),
        ("Changed files that no import can name: not covered; set `source`", plan.unnamed),
    ]
    return [(title, items) for title, items in notes if items]


COMMENT_MARKER = "<!-- probation-plan -->"
_COMMENT_LIMIT = 60_000  # GitHub refuses comments with more than 65,536 characters


def plan_markdown(plan: Plan) -> str:
    """The pull request comment."""
    lines = [COMMENT_MARKER, f"### Probation: {_title(plan)}"]
    if plan.on_probation:
        lines += [
            "",
            "The old version of these keeps serving until the new one is proven on live calls.",
            "",
            "| Function | Where | Promoted together with |",
            "|---|---|---|",
        ]
        for change in plan.on_probation:
            others = [f"`{o}`" for o in plan.groups[change.group] if o != change.id]
            lines.append(
                f"| `{change.id}` | `{change.path}:{change.line}` | {', '.join(others) or '-'} |"
            )
    if plan.unsupported:
        lines += [
            "",
            "**These can't go on probation. Their new version serves right after the deploy, "
            "so review them with care.**",
            "",
            "| Function | Where | Why |",
            "|---|---|---|",
        ]
        for change in plan.unsupported:
            why = "; ".join(change.reasons).replace("|", "\\|")
            lines.append(f"| `{change.id}` | `{change.path}:{change.line}` | {why} |")
    for title, items in _notes(plan):
        lines += ["", f"<details><summary>{title} ({len(items)})</summary>", ""]
        lines += [f"- `{item}`" for item in items]
        lines += ["", "</details>"]
    if not plan.changes and not plan.values:
        lines += ["", "No existing function changed its behaviour-relevant code."]
    text = "\n".join(lines)
    if len(text) > _COMMENT_LIMIT:
        text = text[:_COMMENT_LIMIT].rpartition("\n")[0]
        if text.count("<details>") > text.count("</details>"):
            text += "\n\n</details>"
        text += "\n\nThis is not all: `probation plan` shows the rest."
    return text


# -- state -------------------------------------------------------------------------


def _open(args: argparse.Namespace) -> SQLiteStore:
    if not os.path.exists(args.store):
        raise ProbationError(f"no state at {args.store}; pass --store or set PROBATION_STORE")
    return SQLiteStore(args.store)


def _status(args: argparse.Namespace) -> int:
    store = _open(args)
    release = store.latest() or Release("", (), Policy(), {})
    policy = release.policy
    rows = list(store.load(None if args.all else release.groups).values())
    if args.json:
        data = {
            "release": release.id,
            "groups": [_row_json(r, policy) for r in rows],
            "unsupported": release.unsupported,
        }
        print(json.dumps(data, indent=2))
        return 0
    if not rows:
        print("Nothing on probation.")
    for row in rows:
        print(_row_text(row, policy, store.inconclusive(row.id)))
        print()
    if release.unsupported:
        print("Without probation (the new version serves)")
        for function, reason in sorted(release.unsupported.items()):
            print(f"  {function}\n      {reason}")
    return 0


def _row_json(row: GroupRow, policy: Policy) -> dict[str, Any]:
    return {
        "id": row.id,
        "functions": list(row.members),
        "status": row.status,
        "canary_step": row.step if row.stage == "canary" else None,
        "reason": row.reason,
        "held": row.held,
        "compared": row.compared,
        "matched": row.matched,
        "mismatched": row.mismatched,
        "expected": row.expected,
        "inconclusive": row.inconclusive,
        "rate_limit": rate_limit(row.compared, row.mismatched, policy.confidence),
        "unproven": [_line(*line) for line in row.unproven],
        "unexplained": list(row.unexplained),
        "linked": list(row.links),
    }


def _line(member: str, version: int, line: int) -> str:
    if line < 0:
        return f"{member}: changed default value #{-line} never used"
    return f"{member}: line {line}{' of the old version' if version == 0 else ''}"


def _unproven(row: GroupRow) -> list[str]:
    """Like `_line`, with neighbouring lines joined."""
    found: list[str] = []
    for (member, version), group in groupby(sorted(row.unproven), key=lambda u: u[:2]):
        runs: list[list[int]] = []
        for _, _, line in group:
            if line < 0:
                found.append(_line(member, version, line))
            elif runs and line == runs[-1][1] + 1:
                runs[-1][1] = line
            else:
                runs.append([line, line])
        numbers = ", ".join(f"{a}" if a == b else f"{a}-{b}" for a, b in runs)
        if runs:
            plural = "s" * (len(runs) > 1 or runs[0][0] != runs[0][1])
            old = " of the old version" if version == 0 else ""
            found.append(f"{member}: line{plural} {numbers}{old}")
    return found


def _row_text(row: GroupRow, policy: Policy, inconclusive: dict[str, int]) -> str:
    stage = row.status
    if row.rolled_back_at is None and row.stage == "canary":
        stage += f" ({share(row, policy):.0%} of calls)"
    lines = [f"{', '.join(row.members)}", f"  {stage}" + (f": {row.reason}" if row.reason else "")]
    counts = [f"{row.compared:,} calls compared", f"{row.mismatched:,} mismatched"]
    counts += [f"{row.expected:,} different as approved"] if row.expected else []
    counts += [f"{row.inconclusive:,} inconclusive"] if row.inconclusive else []
    lines.append("  " + ", ".join(counts))
    limit = rate_limit(row.compared, row.mismatched, policy.confidence)
    if limit <= policy.max_mismatch_rate:
        lines.append(f"  mismatch rate below {limit:.2%} ({policy.confidence:.0%} confidence)")
    if row.rolled_back_at is None and row.stage != "promoted":
        verdict = judge(row, policy, time.time())
        lines += [f"  waiting: {b}" for b in verdict.blockers]
    lines += [f"  unproven: {text}" for text in _unproven(row)]
    lines += [f"  inconclusive x{count}: {reason}" for reason, count in inconclusive.items()]
    return "\n".join(lines)


def _match(store: SQLiteStore, name: str) -> list[GroupRow]:
    """Groups whose function matches, in the newest release that has one."""
    release = store.latest()
    for only in (release.groups if release else (), None):
        rows = list(store.load(only).values())
        exact = [r for r in rows if name in r.members or name == r.id]
        found = exact or [r for r in rows if any(name in m for m in r.members)]
        if found:
            return found
    raise ProbationError(f"no function on probation matches {name!r}")


def _diffs(args: argparse.Namespace) -> int:
    store = _open(args)
    wanted = {r.id for r in _match(store, args.function)} if args.function else None
    clusters = [c for c in store.clusters() if wanted is None or c.group_id in wanted]
    if not clusters:
        print("No differences found.")
    for cluster in clusters:
        state = "approved" if cluster.approved else "unexplained"
        print(f"{cluster.id}  {cluster.member}  x{cluster.count}  {state}")
        for item in cluster.example["differences"]:
            print(f"  {item['where']}: {item['what']}")
            if "old" in item:
                by = f"   ({item['by']})" if "by" in item else ""
                print(f"    old {item['old']}\n    new {item['new']}{by}")
        for name, value in cluster.example["input"].items():
            print(f"  with {name} = {value}")
        print()
    return 0


def _approve(args: argparse.Namespace) -> int:
    store = _open(args)
    by = args.by or getpass.getuser()
    groups = store.approve(args.cluster, by)
    if not groups:
        raise ProbationError(f"no unexplained difference with id {args.cluster!r}")
    print(f"Approved {args.cluster}. Counting starts again, because the rules changed.")
    return 0


def _rollback(args: argparse.Namespace) -> int:
    store = _open(args)
    rows = _match(store, args.function)
    if len(rows) > 1:
        names = ", ".join(sorted(m for r in rows for m in r.members))
        raise ProbationError(f"{args.function!r} matches more than one group: {names}")
    store.rollback(rows[0].id, args.reason)
    print(f"Rolled back {', '.join(rows[0].members)}. Workers switch within a moment.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
