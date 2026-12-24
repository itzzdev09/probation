"""Runs every mutant of the billing service: python -m eval.mutants [names...]"""

from __future__ import annotations

import argparse
from collections import Counter
from typing import Any

from .harness import JOBS, Trial, read_service, run_all, run_trial, save
from .mutate import REACHED_BY, Mutant, choose, mutants
from .oracle import KINDS, REQUESTS, observe


def refer(function: str) -> dict[str, Any]:
    """What the original does, as seen around one function."""
    files = read_service()
    file = f"billing/{function.partition('.')[0]}.py"
    log, _ = observe(files, function, REACHED_BY[function], file)
    return {"function": function, "log": log}


def examine(job: tuple[Mutant, list[tuple[str, str, str]]]) -> dict[str, Any]:
    mutant, reference = job
    files = read_service()
    changed = files | {mutant.file: mutant.source}
    traffic = REACHED_BY[mutant.function]
    _, first = observe(changed, mutant.function, traffic, mutant.file, reference)
    truth = next((kind for kind in KINDS if kind in first), "none")
    result = run_trial(Trial(mutant.name, files, changed, traffic))
    return {
        "function": mutant.function, "operator": mutant.operator, "change": mutant.change,
        "differs": truth, "differs_at_request": first.get(truth), **result,
    }  # fmt: skip


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("names", nargs="*", help="parts of names; all mutants if left out")
    parser.add_argument("--count", type=int, default=1000, help="run at most this many")
    parser.add_argument("--jobs", type=int, default=JOBS)
    args = parser.parse_args()
    every = mutants(read_service())
    chosen = [m for m in every if not args.names or any(n in m.name for n in args.names)]
    chosen = choose(chosen, args.count, 1)
    functions = sorted({m.function for m in chosen})
    logs = {r["function"]: r["log"] for r in run_all(refer, functions, args.jobs)}
    results = run_all(examine, [(m, logs[m.function]) for m in chosen], args.jobs)
    show(results)
    if len(chosen) == len(every):
        print("saved", save("mutants", results, oracle_requests=REQUESTS))


def show(results: list[dict[str, Any]]) -> None:
    for kind in (*KINDS, "none"):
        outcomes = Counter(r["outcome"] for r in results if r["differs"] == kind)
        print(f"{kind:8} {sum(outcomes.values()):4}  {dict(outcomes)}")
    for r in results:
        missed = r["differs"] != "none" and r["outcome"] == "promoted"
        alarm = r["differs"] == "none" and r["outcome"] != "promoted"
        leaked = r.get("extra_charges") or r.get("extra_invoices") or r.get("internal_errors")
        if missed or alarm or leaked:
            label = "MISSED" if missed else "ALARM" if alarm else "LEAK"
            why: Any = [c["summary"] for c in r.get("clusters", [])[:2]]
            why = why or r.get("reasons") or r.get("refused") or r.get("unproven")
            where = f"[{r['differs']} at {r['differs_at_request']}]"
            reason = r.get("rollback_reason") or why
            print(f"{label} {r['name']} {where} {r['change']} => {r['outcome']} {reason}"[:400])


if __name__ == "__main__":
    main()
