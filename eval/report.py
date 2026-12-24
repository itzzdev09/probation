"""Fills the tables of README.md and docs/EVALUATION.md from eval/results/*.json.

python -m eval.report          rewrite the tables
python -m eval.report --check  fail if a table doesn't match the results
"""

from __future__ import annotations

import json
import re
import sys
from collections import Counter
from collections.abc import Callable, Iterable
from pathlib import Path
from statistics import median
from typing import Any

from .oracle import KINDS
from .scenarios import ALL

ROOT = Path(__file__).parent.parent
PAGES = (ROOT / "README.md", ROOT / "docs" / "EVALUATION.md")
STOPPED = ("blocked", "unproven", "refused")  # before any user got the new version
EXPECTED = json.loads(Path(__file__).with_name("expected.json").read_text(encoding="utf-8"))

type Rows = list[dict[str, Any]]


def load(name: str) -> dict[str, Any]:
    path = Path(__file__).parent / "results" / f"{name}.json"
    content: dict[str, Any] = json.loads(path.read_text(encoding="utf-8"))
    return content


def table(head: tuple[str, ...], rows: Iterable[tuple[Any, ...]]) -> str:
    lines = [head, tuple("---" for _ in head), *rows]
    return "\n".join(
        "| " + " | ".join(str(cell).replace("|", "\\|") for cell in line) + " |" for line in lines
    )


def number(x: float) -> str:
    return f"{x:,.0f}"


def outcomes(runs: Rows) -> str:
    """ "promoted", or "blocked (2 of 3), rolled back (1 of 3)"."""
    found = Counter(shown(r) for r in runs)
    if len(found) == 1:
        return next(iter(found))
    return ", ".join(f"{name} ({n} of {len(runs)})" for name, n in found.most_common())


def shown(run: dict[str, Any]) -> str:
    return "still in shadow" if run["outcome"] == "undecided" else str(run["outcome"])


def by_name(results: Rows) -> dict[str, Rows]:
    return {name: [r for r in results if r["name"] == name] for name in ALL}


def as_expected(name: str, runs: Rows) -> bool:
    return {r["outcome"] for r in runs} == {EXPECTED["scenarios"][name]["outcome"]}


def firsts(runs: Rows) -> list[int]:
    return [r["first_difference_at"] for r in runs if r["first_difference_at"]]


# -- the tables --------------------------------------------------------------------


def summary() -> str:
    changes, mutants = by_name(load("changes")["results"]), load("mutants")["results"]
    rollback, latency = load("rollback")["results"], load("latency")["results"]
    projects = load("coverage")["results"]
    planned = {name: EXPECTED["scenarios"][name]["outcome"] for name in ALL}
    kinds = {name: change.kind for name, change in ALL.items()}

    def count(kind: str, *wanted: str) -> tuple[str, str]:
        """How many changes of a kind were expected to end like this, and how many did."""
        names = [n for n in ALL if kinds[n] == kind]
        hoped = sum(planned[n] in wanted for n in names)
        got = sum(all(r["outcome"] in wanted for r in changes[n]) for n in names)
        return f"{hoped} of {len(names)}", f"**{got} of {len(names)}**"

    limits = {name: EXPECTED["scenarios"][name].get("within_calls") for name in ALL}
    found = [at for name in ALL if limits[name] for at in firsts(changes[name])]
    soon = sum(at <= limits[name] for name in ALL if limits[name] for at in firsts(changes[name]))
    tries = sum(len(changes[name]) for name in ALL if limits[name])
    differ = [r for r in mutants if r["differs"] != "none"]
    same = [r for r in mutants if r["differs"] == "none"]
    stopped = [r for r in differ if r["outcome"] != "promoted"]
    alarms = [r for r in same if r["outcome"] in ("blocked", "rolled back")]
    runs = [r for r in (*load("changes")["results"], *mutants) if "compared" in r]
    times = sorted(r["ms"] for rounds in rollback.values() for one in rounds for r in one)
    plain = latency["calls"]["not sampled"]
    rows = [
        ("Mistakes stopped before any user got the new version", *count("bug", *STOPPED)),
        ("Mistakes stopped before or during the canary", *count("bug", *STOPPED, "rolled back")),
        ("Runs that found the mistake within the calls predicted for it", f"{tries} of {tries}",
         f"**{soon} of {tries}** (median {number(median(found))} calls,"
         f" worst {number(max(found))})"),
        ("Refactors promoted without help", *count("safe", "promoted")),
        ("Intended changes promoted after approval", *count("intended", "approved")),
        ("Generated mutants that change behaviour, stopped", "at least 90%",
         f"**{len(stopped) / len(differ):.1%}** ({len(stopped)} of {len(differ)})"),
        ("Generated mutants that change nothing, reported as different", "at most 5%",
         f"**{len(alarms) / len(same):.1%}** ({len(alarms)} of {len(same)})" if same else "-"),
        ("Real writes or charges made by shadow runs", "0",
         f"**{sum(abs(r['extra_charges']) + abs(r['extra_invoices']) for r in runs)}** in "
         f"{number(sum(r['compared'] for r in runs))} compared calls"),
        ("All 4 workers back on the old version", "median 100 ms, worst 250 ms",
         f"**median {median(times):.0f} ms, worst {times[-1]:.0f} ms**"),
        ("Added to a call that isn't sampled, at the median", "under 5 µs",
         f"**{min(r['p50'] for r in plain):.1f} to {max(r['p50'] for r in plain):.1f} µs**"),
        ("Added to a call that isn't sampled, at p99", "-",
         f"{min(r['p99'] for r in plain):.1f} to {max(r['p99'] for r in plain):.1f} µs"),
        ("Changed functions in 5 open-source projects that could go on probation", "-",
         f"**{share(projects)}** of {number(sum(p['changed'] for p in projects))}"),
    ]  # fmt: skip
    return table(("", "Expected", "Measured"), rows)


def changes() -> str:
    rows = []
    for name, runs in by_name(load("changes")["results"]).items():
        limit = EXPECTED["scenarios"][name].get("within_calls")
        first = [f"**{number(at)}**" if limit and at > limit else number(at) for at in firsts(runs)]
        measured = outcomes(runs)
        rows.append((
            f"`{name}`: {ALL[name].about}", ALL[name].kind,
            EXPECTED["scenarios"][name]["outcome"],
            measured if as_expected(name, runs) else f"**{measured}**",
            f"within {number(limit)}" if limit else "-",
            ", ".join(first) or "-",
            number(median(r["compared"] for r in runs)),
        ))  # fmt: skip
    head = ("Change", "Kind", "Expected", "Measured", "Expected at call", "First different at call",
            "Calls compared")  # fmt: skip
    return table(head, rows)


def mutants() -> str:
    results = load("mutants")["results"]
    names = {
        "visible": "A response, a request to the provider, or the database",
        "inside": "Only what the function returns or raises",
        "queries": "Only the queries it makes",
        "none": "Nothing",
    }
    rows = []
    for kind in (*KINDS, "none"):
        mine = [r for r in results if r["differs"] == kind]
        found = Counter(r["outcome"] for r in mine)
        rows.append((names[kind], len(mine), found["blocked"], found["unproven"],
                     found["undecided"], found["rolled back"], found["promoted"]))  # fmt: skip
    head = ("What the mutant changes", "Mutants", "Blocked", "Unproven", "Undecided",
            "Rolled back", "Promoted")  # fmt: skip
    return table(head, rows)


def exceptions(wanted: Callable[[dict[str, Any]], bool]) -> str:
    rows = [
        (f"`{r['function']}`", r["operator"], f"`{r['change']}`", shown(r), reason(r))
        for r in load("mutants")["results"]
        if wanted(r)
    ]
    return table(("Function", "Mutation", "Change", "Outcome", "Detail"), rows) if rows else "None."


def reason(run: dict[str, Any]) -> str:
    if run["outcome"] == "promoted":
        return f"first different at request {number(run['differs_at_request'])} of the longer test"
    if run.get("refused"):
        return "; ".join(str(why) for why in run["refused"].values())
    if run.get("clusters"):
        return str(run["clusters"][0]["summary"])
    if run.get("unproven"):
        lines = [int(where.rpartition(":")[2]) for where in run["unproven"]]
        if all(line < 0 for line in lines):  # see `Member.default_line`
            return "the changed default is never used"
        return f"lines never run: {', '.join(map(str, lines))}"
    return str(run.get("rollback_reason") or "")


def rare() -> str:
    """The changes that needed more requests than the others got."""
    rows = [
        (f"`{r['name']}`", number(r["requests"]), number(r["compared"]), shown(r))
        for r in load("rare")["results"]
    ]
    return table(("Change", "Requests", "Calls compared", "Measured"), rows)


def rollback() -> str:
    rows = []
    names = {"manual": "A person", "automatic": "One wrong answer in one worker"}
    for kind, rounds in load("rollback")["results"].items():
        times = sorted(r["ms"] for one in rounds for r in one)
        late = [sum(r["answers_after"] for r in one) for one in rounds]
        rows.append((names[kind], len(rounds), f"{median(times):.0f} ms",
                     f"{times[int(len(times) * 0.9)]:.0f} ms", f"{times[-1]:.0f} ms",
                     number(median(late))))  # fmt: skip
    head = (
        "Started by",
        "Rounds",
        "Median",
        "p90",
        "Worst",
        "Answers by the new version meanwhile",
    )
    return table(head, rows)


def latency() -> str:
    rows = [
        (
            situation,
            row["kind"],
            f"{row['base_p50']:.2f}",
            f"+{row['p50']:.2f}",
            f"+{row['p99']:.2f}",
        )
        for situation, kinds in load("latency")["results"]["calls"].items()
        for row in kinds
    ]
    return table(
        ("The call is", "Kind", "Without, µs", "Added at p50, µs", "Added at p99, µs"), rows
    )


def requests() -> str:
    rows = [
        (
            "on" if r["probation"] else "off",
            *(f"{r[p]:.2f} ms" for p in ("p50_ms", "p90_ms", "p99_ms")),
        )
        for r in load("latency")["results"]["requests"]
    ]
    return table(("Probation", "p50", "p90", "p99"), rows)


def share(projects: Rows) -> str:
    return f"{sum(p['accepted'] for p in projects) / sum(p['changed'] for p in projects):.0%}"


def coverage() -> str:
    projects = load("coverage")["results"]
    rows = [
        (f"[{p['repository']}](https://github.com/{p['repository']}/commits/{p['commit']})",
         p["about"], p["commits"], number(p["changed"]), number(p["accepted"]), share([p]))
        for p in projects
    ]  # fmt: skip
    everything = [sum(p[key] for p in projects) for key in ("commits", "changed", "accepted")]
    rows.append(("All", "", *map(number, everything), share(projects)))
    return table(("Project", "Uses", "Commits", "Changed functions", "Accepted", "Share"), rows)


def causes() -> str:
    projects = load("coverage")["results"]
    found = sum((Counter(p["causes"]) for p in projects), Counter[str]())
    changed = sum(p["changed"] for p in projects)
    rows = [(name, number(n), f"{n / changed:.0%}") for name, n in found.most_common()]
    return table(("Why not", "Functions", "Share of all"), rows)


def environments() -> str:
    rows = []
    for name in ("changes", "rare", "mutants", "rollback", "latency", "coverage"):
        where = load(name)["environment"]
        state = " with local changes" if where["modified"] else ""
        rows.append((name, where["system"], where["python"], f"`{where['commit']}`{state}"))
    return table(("Part", "System", "Python", "Commit"), rows)


TABLES: dict[str, Callable[[], str]] = {
    "summary": summary,
    "changes": changes,
    "mutants": mutants,
    "missed": lambda: exceptions(lambda r: r["differs"] != "none" and r["outcome"] == "promoted"),
    "alarms": lambda: exceptions(lambda r: r["differs"] == "none" and r["outcome"] != "promoted"),
    "rare": rare,
    "rollback": rollback,
    "latency": latency,
    "requests": requests,
    "coverage": coverage,
    "causes": causes,
    "environments": environments,
}


def fill(text: str) -> str:
    def replace(found: re.Match[str]) -> str:
        return f"<!-- table:{found[1]} -->\n{TABLES[found[1]]()}\n<!-- /table -->"

    return re.sub(r"<!-- table:(\w+) -->\n.*?<!-- /table -->", replace, text, flags=re.DOTALL)


def main() -> None:
    stale = []
    for page in PAGES:
        text = page.read_text(encoding="utf-8")
        filled = fill(text)
        if filled != text:
            stale.append(page.name)
            if "--check" not in sys.argv:
                page.write_text(filled, encoding="utf-8", newline="\n")
    if "--check" in sys.argv and stale:
        sys.exit(f"tables don't match eval/results: {', '.join(stale)}. Run python -m eval.report")
    print("up to date" if not stale else f"updated {', '.join(stale)}")


if __name__ == "__main__":
    main()
