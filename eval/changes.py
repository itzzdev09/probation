"""Runs the 26 planned changes: python -m eval.changes [names...] --seeds 1 2 3

A change that few requests reach needs more of them than the usual limit:
python -m eval.changes kinder_message --seeds 1 --requests 1500000 --save rare
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from statistics import median
from typing import Any

from .harness import JOBS, Trial, read_service, run_all, run_trial, save
from .scenarios import ALL

EXPECTED = json.loads(Path(__file__).with_name("expected.json").read_text(encoding="utf-8"))


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("names", nargs="*", default=list(ALL))
    parser.add_argument("--seeds", type=int, nargs="+", default=[1, 2, 3])
    parser.add_argument("--jobs", type=int, default=JOBS)
    parser.add_argument(
        "--requests", type=int, default=Trial.max_requests, help="at most this many"
    )
    parser.add_argument("--save", help="name of the result file; `changes` if all changes run")
    args = parser.parse_args()
    files = read_service()
    trials = [
        Trial(
            name,
            files,
            ALL[name].apply(files),
            ALL[name].traffic,
            seed,
            ALL[name].approve,
            max_requests=args.requests,
        )
        for name in args.names
        for seed in args.seeds
    ]
    results = run_all(run_trial, trials, args.jobs)
    for name in args.names:
        show(name, [r for r in results if r["name"] == name])
    target = args.save or ("changes" if set(args.names) == set(ALL) else None)
    if target:
        print("saved", save(target, results, seeds=args.seeds, max_requests=args.requests))


def show(name: str, runs: list[dict[str, Any]]) -> None:
    expected = EXPECTED["scenarios"][name]["outcome"]
    outcomes = sorted({r["outcome"] for r in runs})
    mark = "ok" if outcomes == [expected] else f"EXPECTED {expected}"
    first = [r["first_difference_at"] for r in runs if r.get("first_difference_at")]
    where = f"first at {median(first):.0f}" if first else ""
    compared = median(r.get("compared", 0) for r in runs)
    leaks = sum(abs(r.get("extra_charges", 0)) + abs(r.get("extra_invoices", 0)) for r in runs)
    notes = [f"LEAKED {leaks}"] if leaks else []
    notes += [f"internal errors {r['internal_errors']}" for r in runs if r.get("internal_errors")]
    notes += [str(r["refused"]) for r in runs[:1] if r.get("refused")]
    if mark != "ok":
        notes += [str(r.get("rollback_reason") or r.get("reasons") or "") for r in runs[:1]]
        notes += [f"{c['summary']} x{c['count']}" for c in runs[0].get("clusters", [])[:4]]
    seconds = median(r.get("seconds", 0) for r in runs)
    print(f"{name:20} {'/'.join(outcomes):12} {mark:20} compared {compared:<6.0f} {where:14} "
          f"{seconds:.0f}s {'; '.join(notes)[:600]}")  # fmt: skip


if __name__ == "__main__":
    main()
