# probation

AI tools now rewrite working functions faster than people can review them, and tests
only cover the cases someone thought of. `probation` keeps the old version of every
changed function in service, runs the new one beside it on the same live calls, and
switches over only when there is enough evidence that the two behave the same.

[![CI](https://github.com/itzzdev09/probation/actions/workflows/ci.yml/badge.svg)](https://github.com/itzzdev09/probation/actions/workflows/ci.yml)

## Demo

An AI "cleaned up" four functions of a small checkout. `python demo/demo.py` releases the
change to two worker processes that share a payment provider, and shows what happens. It
takes less than a minute and needs only `httpx`.

<img src="docs/demo.png" width="740" alt="Output of the demo. The AI's version of charge() sends the payment again unless the status is 200. probation status shows subtotal as promoted, with 3,686 calls compared and none different, and charge as still in shadow, with 5,470 of 5,470 calls different. probation diffs shows why: a POST to /charges that only the new version makes. The provider received 12,412 charges for 12,412 orders, so nobody paid twice.">

This is the output of a real run, cut down to one function that was promoted and one that was
stopped. `python demo/picture.py` draws it. What happened to all four:

| What the AI did | What happened |
|---|---|
| `subtotal`: turned a loop into a `sum()` | Promoted after 3,073 matching calls and a canary. |
| `split_bill`: now `[round(total / people)] * people` | Never served. The shares no longer add up to the bill. |
| `charge`: tries again unless the status is 200, but this provider answers 201 | Never served. It would have charged every order twice. The second request was caught and **not sent**. |
| `receipt`: counts items instead of lines | Someone looked at the difference, approved it, and it was promoted. |

## Results

A billing service (FastAPI, Postgres and an HTTP payment provider) got 26 changes written
by hand: 15 mistakes of the kind AI tools make, 8 harmless refactors and 3 intended
changes. The expected outcomes were [written down](eval/expected.json) before the first
run. After that, the 20 functions behind the endpoints were also mutated automatically.

<!-- table:summary -->
|  | Expected | Measured |
| --- | --- | --- |
| Mistakes stopped before any user got the new version | 13 of 15 | **13 of 15** |
| Mistakes stopped before or during the canary | 14 of 15 | **14 of 15** |
| Runs that found the mistake within the calls predicted for it | 36 of 36 | **35 of 36** (median 5 calls, worst 1,009) |
| Refactors promoted without help | 7 of 8 | **7 of 8** |
| Intended changes promoted after approval | 3 of 3 | **2 of 3** |
| Generated mutants that change behaviour, stopped | at least 90% | **98.6%** (136 of 138) |
| Generated mutants that change nothing, reported as different | at most 5% | **0.0%** (0 of 14) |
| Real writes or charges made by shadow runs | 0 | **0** in 289,149 compared calls |
| All 4 workers back on the old version | median 100 ms, worst 250 ms | **median 33 ms, worst 63 ms** |
| Added to a call that isn't sampled, at the median | under 5 µs | **0.5 to 1.1 µs** |
| Added to a call that isn't sampled, at p99 | - | 0.6 to 2.6 µs |
| Changed functions in 5 open-source projects that could go on probation | - | **15%** of 2,147 |
<!-- /table -->

Two results are below what was expected. In one of its three runs, a mistake took 1,009 calls
to show up instead of at most 500. And one approved change is reached by so few requests that
it was still collecting calls when the run ended; with more requests it was promoted.

Details, misses and false alarms: [docs/EVALUATION.md](docs/EVALUATION.md).

## How it works

1. **Plan.** `probation plan` compares two commits and finds functions whose code changed,
   ignoring comments, docstrings and formatting. For each one it says whether it can go on
   probation, and if not, why.
2. **Shadow.** The old version serves. On a sample of calls, its database queries, HTTP
   requests, clock reads and random numbers are recorded. The new version then runs on a
   copy of the same input and gets the recorded answers. It never reaches the real
   services. Results, errors, changes to arguments, and external calls are compared.
3. **Canary.** The new version serves 1% of calls, then 5%, 25% and 50%. One user always
   gets the same version. Now the old version is the one that is replayed.
4. **Promoted or rolled back.** One unexplained difference in the canary, an error that the
   old version doesn't raise, or slower calls send everyone back to the old version, in
   every worker process.

To leave shadow, a function needs all of this:

- **Few enough mismatches.** The mismatch rate must be below 0.1% with 95% confidence,
  using a limit that stays valid although it is checked after every call. That takes 3,073
  matching calls.
- **No unexplained difference.** Differences are grouped, and each group is shown with one
  small example. A person approves it as intended, or it blocks.
- **Every changed line has run** in a matching call, including lines that were removed.
  The others are listed as unproven.

The [design document](docs/DESIGN.md) covers the statistics, side effects, nested calls,
crashes and races, and the options that were rejected.

## Use it

It isn't on PyPI yet. It needs Python 3.12 or later, and the core has no dependencies.

```console
pip install "probation[fastapi,httpx,postgres] @ git+https://github.com/itzzdev09/probation"
```

**On every pull request**, show what will go on probation and what can't:

```yaml
on: pull_request
permissions: { contents: read, pull-requests: write }
jobs:
  plan:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v7
      - uses: itzzdev09/probation@main
```

It looks for packages at the top of the repository and in `src`. If yours are elsewhere, say so
in `pyproject.toml`:

```toml
[tool.probation]
source = ["services/billing/src"]
```

**When you build a release**, package the old versions with it. The base is the commit that
is running now.

```console
probation build --base "$RUNNING_COMMIT"
```

If the running release still has functions on trial, pass its bundle too, and what became of
them. They are then compared with the last proven version, not with the one on trial:

```console
probation status --json > status.json        # where the application runs
probation build --base "$RUNNING_COMMIT" --carry running.bundle.json --promoted status.json
```

**In the application**, after its own imports:

```python
import probation
from probation.integrations.fastapi import ProbationMiddleware

app.add_middleware(ProbationMiddleware)  # one user, one version
probation.install("probation.bundle.json")
```

The workers and the command line share their state in a SQLite file. Set its path for both
with `PROBATION_STORE=/var/lib/shop/probation.db`.

Users are told apart by their `Authorization` header, or else by their address. Behind a
proxy everyone has the same address, so say what identifies a user:
`add_middleware(ProbationMiddleware, key=lambda request: request.cookies.get("user_id"))`.

**While it runs**, on the same machine:

| Command | |
|---|---|
| `probation status` | stage, calls compared, mismatches, unproven lines |
| `probation diffs <function>` | the differences, grouped, with one example of each |
| `probation approve <id>` | this difference is intended; counting starts again |
| `probation rollback <function>` | back to the old version now, for good |

Rare functions need a long time to collect 3,073 calls. `Policy(max_mismatch_rate=0.01)`
asks for 301 instead, and proves ten times less. By default 1 call in 10 is compared and
shadow runs may use 10% of one core. Only redacted differences are stored: types, sizes and
hashes, no values.

## What this can't do

- **Cover most changes, today.** The last row of the results shows how few changed functions
  in five open-source projects could go on probation. The usual reasons are a library
  without an adapter, such as an ORM, and a constant or class that changed along with the
  function. Everything else ships as in any deploy, and the plan lists it.
- **Prove what traffic doesn't contain.** One planted bug treats yen like dollars, no
  customer paid in yen, and it was promoted. Code for month-end is not proven mid-month.
- **Control every library.** It has adapters for `httpx`, `psycopg` 3, FastAPI requests, the
  clock, `random` and `uuid`. A function that reaches anything else with side effects
  (`boto3`, `redis`, `smtplib`, files) is not put on probation, and the plan says so. Its
  new version then serves at once, as in any deploy.
- **Cover everything that can change.** Generators, new functions, changed constants,
  changed decorators, and functions that change global state are listed as not covered.
- **Compare changed external calls beyond the first.** If a change alters a request or a
  query on purpose, there is no recorded answer to continue with. The lines after it stay
  unproven, so put such a function in `skip` in `pyproject.toml`.
- **Tell a harmless change of a query from a harmful one.** A different query is always a
  difference, even if it returns the same rows today.
- **Work across machines.** State is a SQLite file, so each host decides for itself.
- **Fully contain hostile code.** On Linux a kernel filter backs up the Python checks. On
  Windows and macOS there is no such second layer.
- **See through two statements on one line.** `if x: return y` counts as one line, so a run
  that skips the `return` proves it.
- **Compare file uploads, WebSockets and streaming responses.** Those calls are inconclusive.

The [design document](docs/DESIGN.md#8-known-gaps) lists smaller gaps.

## Development

```console
pip install -e .[dev]
sh check.sh                                  # format, lint, types, tests
DATABASE_URL=postgresql://... pytest         # includes the Postgres tests
python -m eval.changes rounding new_helper   # try some of the planted changes
```

Licensed under [Apache 2.0](LICENSE).
