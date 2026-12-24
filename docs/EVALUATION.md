# Evaluation

Does `probation` stop bad changes, let good ones through, and stay out of the way? This
page has the method, every result, and what the results don't show.

The expected outcome of each planned change, and the targets, were written to
[`eval/expected.json`](../eval/expected.json) before the first run and never edited after
it. All tables are filled from [`eval/results/`](../eval/results) by `python -m eval.report`,
and CI fails if they don't match.

## Setup

The [test service](../eval/service) is a small billing application: FastAPI, Postgres
through `psycopg`, and an HTTP payment provider. A [generator](../eval/traffic.py) with a
fixed seed sends it requests from 300 customers in five time zones. What makes a bug
visible is often rare, as in real life: 3% of cards are declined, 5% of customers have a
discount of 0, and fewer than one list in a hundred ends with a page that is exactly full.

Each change goes through the whole tool: it is committed to a git repository, planned and
built on the command line, installed into the running application, and driven with requests
until there is a decision, or 15,000 requests have been sent.

To finish in minutes instead of a day, each run is compressed:

- Nine in ten requests are of the kinds that reach the changed code.
- Every call is compared instead of one in ten, and shadow runs may use as much of the
  machine as they need.
- The canary goes to 5%, 25% and 50% of the users, with 100 calls and no minimum time for
  each step. By default it starts at 1%, and each step takes 200 calls and a minute.

**The evidence needed to leave shadow is the default**: 3,073 matching calls, which show a
mismatch rate below 0.1% with 95% confidence.

Two counts don't trust `probation` at all. The payment provider logs every charge that
reaches it, and the database shows every row. Both are compared with what the users asked
for, so a write made by a shadow run would show.

## Planned changes

15 mistakes, 8 harmless refactors and 3 intended changes, three seeds each. "First different
at call" is how many compared calls it took to see a difference, once per seed. "Calls
compared" is the median; a blocked change still got 500 requests more, to see how often it
goes wrong. Results in bold are not what was expected.

<!-- table:changes -->
| Change | Kind | Expected | Measured | Expected at call | First different at call | Calls compared |
| --- | --- | --- | --- | --- | --- | --- |
| `rounding`: round() rounds halves to even, not up | bug | blocked | blocked | within 500 | 122, 21, 375 | 542 |
| `time_zone`: the month is taken in UTC, not on the customer's calendar | bug | blocked | blocked | within 1,000 | 188, 7, 168 | 5,095 |
| `pagination`: says there is another page when the last one is exactly full | bug | blocked | blocked | within 500 | 3, 56, **1,009** | 518 |
| `swallowed_error`: a declined card is logged and reported as paid | bug | blocked | blocked | within 200 | 19, 128, 2 | 223 |
| `mutated_input`: sorts the caller's list in place | bug | blocked | blocked | within 10 | 2, 1, 1 | 459 |
| `changed_default`: the grace period grows from 14 to 15 days | bug | blocked | blocked | within 600 | 124, 29, 191 | 563 |
| `charged_twice`: the retry loop doesn't stop after a success | bug | blocked | blocked | within 5 | 1, 1, 1 | 217 |
| `query_per_row`: asks the database once per customer | bug | blocked | blocked | within 5 | 1, 1, 1 | 445 |
| `zero_is_not_missing`: an agreed discount of 0 becomes the standard 5% | bug | blocked | blocked | within 100 | 43, 44, 8 | 459 |
| `float_cents`: int(float) cuts 19.99 EUR to 1998 cents | bug | blocked | blocked | within 100 | 11, 2, 44 | 223 |
| `new_key_per_attempt`: a random idempotency key makes retries unsafe | bug | blocked | blocked | within 5 | 1, 1, 1 | 217 |
| `wrong_day`: converts at today's rate, not at the rate of the day (async) | bug | blocked | blocked | within 10 | 1, 1, 1 | 452 |
| `quadratic_loop`: same result, but searches all payments for each invoice | bug | rolled back | rolled back | - | - | 3,125 |
| `speculative_branch`: a wrong guess for tax rates above 30, which nobody has | bug | unproven | unproven | - | - | 4,422 |
| `unseen_currency`: charges yen a hundredfold, but no customer pays in yen | bug | promoted | promoted | - | - | 3,378 |
| `comprehension`: a loop becomes a comprehension and a sum | safe | promoted | promoted | - | - | 3,404 |
| `new_helper`: part of a function moves into a new one | safe | promoted | promoted | - | - | 3,422 |
| `sql_layout`: the same query over several lines | safe | promoted | promoted | - | - | 3,418 |
| `guard_clause`: an early return instead of a nested expression | safe | promoted | promoted | - | - | 3,397 |
| `async_cleanup`: restructures an async function with an HTTP call | safe | promoted | promoted | - | - | 3,393 |
| `reused_helper`: calls a helper instead of repeating it | safe | promoted | promoted | - | - | 3,406 |
| `changed_pair`: two functions change what they pass each other | safe | promoted | promoted | - | - | 3,382 |
| `skipped_query`: closed invoices no longer look up their payments | safe | approved | approved | - | 2, 1, 1 | 3,474 |
| `higher_fee`: the late fee goes from 2% to 2.5% a month | intended | approved | approved | - | 1, 2, 3 | 3,456 |
| `new_field`: the invoice list also says how long a page is | intended | approved | approved | - | 1, 1, 1 | 3,437 |
| `kinder_message`: declined cards get a friendlier message | intended | approved | **still in shadow** | - | 1, 1, 1 | 197 |
<!-- /table -->

- **Blocked**: a difference was found while the old version still served everyone.
- **Unproven**: a changed line never ran, so the change stays in shadow.
- **Rolled back**: the canary showed the problem.
- **Approved**: a person accepted the difference, and then the new version was promoted.

Notes:

- `unseen_currency` is a miss, and it was expected to be one. The new code charges yen a
  hundredfold. Every line of it ran and matched, because no customer pays in yen.
- `skipped_query` is a false alarm, and it was expected to be one. The new version leaves out
  a query whose result it doesn't need. A query that is no longer made counts as a
  difference until someone says it's fine.
- `pagination` took longer than expected with one seed. It needs a customer whose number of
  invoices fills the last page exactly, and then a request for that page.
- `quadratic_loop` returns the right answers slowly. Time is judged in the canary, unless
  the new version is so slow that it runs into the time limit for shadow runs first.
- `kinder_message` changes what a declined card returns. It can only be compared when a card
  is declined, on about 1.3% of requests, and approval starts the count again. 15,000
  requests are far too few for that, so it was still in shadow at the end. With more
  requests it goes through:

<!-- table:rare -->
| Change | Requests | Calls compared | Measured |
| --- | --- | --- | --- |
| `kinder_message` | 427,700 | 3,375 | approved |
<!-- /table -->

## Generated mutants

Planned mistakes are chosen by the author, so they may be the ones the tool is good at. To
check, [`eval/mutate.py`](../eval/mutate.py) makes every small change it knows (a flipped
comparison, another constant, a removed statement, a changed query and so on) in each of
the 20 functions behind the endpoints.

Not every mutant matters. To know which do, an [oracle](../eval/oracle.py) that shares no
code with `probation` serves 3,000 requests with the original and with the mutant under a
stopped clock, and compares the responses, the requests to the provider, the database, what
the function returned, and its queries. Its requests include odd values that production
rarely sees, so it can find a difference that the traffic on probation never shows.

<!-- table:mutants -->
| What the mutant changes | Mutants | Blocked | Unproven | Undecided | Rolled back | Promoted |
| --- | --- | --- | --- | --- | --- | --- |
| A response, a request to the provider, or the database | 135 | 131 | 2 | 0 | 0 | 2 |
| Only what the function returns or raises | 0 | 0 | 0 | 0 | 0 | 0 |
| Only the queries it makes | 3 | 3 | 0 | 0 | 0 | 0 |
| Nothing | 14 | 0 | 3 | 0 | 0 | 11 |
<!-- /table -->

**Missed.** These behave differently and were promoted:

<!-- table:missed -->
| Function | Mutation | Change | Outcome | Detail |
| --- | --- | --- | --- | --- |
| `payments.pay_invoice` | comparison | `due <= 0 -> due < 0` | promoted | first different at request 18 of the longer test |
| `payments.pay_invoice` | constant | `0 -> 1` | promoted | first different at request 187 of the longer test |
<!-- /table -->

The first matters when someone pays an invoice with nothing due, the second when an
invoice comes to 1.00 or less. In the traffic on probation neither happens. It is the same
limit as with yen: traffic can't prove what it doesn't contain.

**Stopped although nothing changed.** These behave the same and were not promoted:

<!-- table:alarms -->
| Function | Mutation | Change | Outcome | Detail |
| --- | --- | --- | --- | --- |
| `invoices.list_invoices` | constant | `1 -> 2` | unproven | the changed default is never used |
| `invoices.list_invoices` | constant | `20 -> 21` | unproven | the changed default is never used |
| `invoices.list_invoices` | constant | `20 -> 19` | unproven | the changed default is never used |
<!-- /table -->

They change the default of a parameter that every caller passes. The tool can't say that the
new default is right, because nothing used it. It says "unproven" and doesn't report a
difference, so these don't count as false alarms, but they do need a person.

## Rollback

Four `uvicorn` workers serve a canary to half of the users, and one client per worker keeps
asking as such a user. Then a person rolls back, or one worker gives a single wrong answer.
The time runs until a worker has answered with the old version for good. Workers look for
changes every 50 ms.

<!-- table:rollback -->
| Started by | Rounds | Median | p90 | Worst | Answers by the new version meanwhile |
| --- | --- | --- | --- | --- | --- |
| A person | 10 | 37 ms | 58 ms | 61 ms | 26 |
| One wrong answer in one worker | 10 | 27 ms | 54 ms | 63 ms | 23 |
<!-- /table -->

## Added latency

Single calls of a function that does almost nothing, timed one by one, against the same
function without `probation`. This is what the caller pays. The shadow run comes later, on
another thread.

<!-- table:latency -->
| The call is | Kind | Without, µs | Added at p50, µs | Added at p99, µs |
| --- | --- | --- | --- | --- |
| not sampled | function | 0.21 | +0.54 | +0.61 |
| not sampled | function in a function | 0.23 | +1.12 | +2.63 |
| not sampled | async function | 0.30 | +0.84 | +1.00 |
| sampled | function | 0.21 | +57.72 | +111.60 |
| sampled | function in a function | 0.23 | +60.82 | +120.38 |
| sampled | async function | 0.30 | +58.72 | +115.53 |
| canary, not sampled | function | 0.21 | +0.54 | +2.36 |
| canary, not sampled | function in a function | 0.23 | +1.10 | +1.31 |
| canary, not sampled | async function | 0.30 | +0.83 | +1.09 |
| promoted | function | 0.21 | +0.54 | +0.61 |
| promoted | function in a function | 0.23 | +1.10 | +1.32 |
| promoted | async function | 0.30 | +0.83 | +0.98 |
<!-- /table -->

A sampled call copies its arguments and its result, so its cost grows with their size. Here
they are an order with five lines. By default one call in ten is sampled.

GitHub's machines differ in speed. An [earlier run](https://github.com/itzzdev09/probation/actions/runs/51540625411)
got a faster one, and all these times were about half as long.

Whole requests, to two workers with the same release, one of them with `probation` at its
default settings. This includes the shadow thread, which competes for the same interpreter.

<!-- table:requests -->
| Probation | p50 | p90 | p99 |
| --- | --- | --- | --- |
| off | 1.64 ms | 2.20 ms | 2.65 ms |
| on | 1.73 ms | 2.32 ms | 2.83 ms |
<!-- /table -->

## Real projects

The billing service was written for this test, so it says nothing about how much of a real
code base the tool can handle. For that, `python -m eval.coverage` takes the last 100
commits that touch Python files in each of five open-source projects and plans every commit
as if it were a release. The projects were chosen before the first run. There was no
expectation written down for this part.

<!-- table:coverage -->
| Project | Uses | Commits | Changed functions | Accepted | Share |
| --- | --- | --- | --- | --- | --- |
| [fastapi/full-stack-fastapi-template](https://github.com/fastapi/full-stack-fastapi-template/commits/7578e890e346fad139e34ce8900fd6b72ef7ccb1) | FastAPI, SQLModel | 100 | 109 | 22 | 20% |
| [mealie-recipes/mealie](https://github.com/mealie-recipes/mealie/commits/e5d804e4c64d06436fc95ff38436a9ba76a2ee31) | FastAPI, SQLAlchemy | 100 | 635 | 49 | 8% |
| [Netflix/dispatch](https://github.com/Netflix/dispatch/commits/dd2837e82a0bf5565b1b4b4b91ea30b7262d4061) | FastAPI, SQLAlchemy | 100 | 786 | 116 | 15% |
| [pypi/warehouse](https://github.com/pypi/warehouse/commits/7dc151045aed016c70239bed93aee5b565e17406) | Pyramid, SQLAlchemy | 100 | 204 | 17 | 8% |
| [encode/httpx](https://github.com/encode/httpx/commits/e347fb5e93b91f7cf63a575f595f33db8d90fe20) | a library | 100 | 413 | 128 | 31% |
| All |  | 500 | 2,147 | 332 | 15% |
<!-- /table -->

<!-- table:causes -->
| Why not | Functions | Share of all |
| --- | --- | --- |
| uses another library, or files or processes | 414 | 19% |
| uses SQLAlchemy, which has no adapter | 393 | 18% |
| reads a constant or class that changed too | 302 | 14% |
| needs a name that is gone, often an import | 250 | 12% |
| has other decorators than before | 205 | 10% |
| takes other parameters than before | 115 | 5% |
| something else | 61 | 3% |
| is a generator | 37 | 2% |
| uses a cache | 28 | 1% |
| is defined twice, like a property with a setter | 10 | 0% |
<!-- /table -->

Only the first reason of each function is counted. The code is read and never run, so the
shares are upper bounds: some accepted functions take an argument without a type annotation
that turns out to be a database session. The runtime would then keep the old version and
say so in `status`.

## What this doesn't show

- **It is one service.** It was written together with the tool, in the style that the
  adapters support: `psycopg` and `httpx`, no ORM.
- **The traffic is made up.** Real traffic has more variety, which finds more bugs, and more
  noise, which makes more calls inconclusive.
- **The mistakes are single and small.** An AI rewrite often changes many things at once.
  That is easier to notice, but a second difference can hide behind the first until that one
  is approved.
- **No long runs.** Nothing ran for days, so slow memory growth would not have been seen.

## Run it

```console
docker run -d -p 5432:5432 -e POSTGRES_HOST_AUTH_METHOD=trust -e POSTGRES_DB=probation postgres:16
pip install -e .[dev]
python -m eval.changes rounding new_helper   # a few changes, under a minute
python -m eval.changes                       # all of them
python -m eval.mutants
python -m eval.rollback
python -m eval.latency
python -m eval.coverage                      # needs Python 3.14 and no database
python -m eval.report                        # fill in the tables
```

The numbers above come from [this run](https://github.com/itzzdev09/probation/actions/runs/51599369426)
of the [evaluation workflow](../.github/workflows/evaluation.yml), which measures each part
on a GitHub machine of its own:

<!-- table:environments -->
| Part | System | Python | Commit |
| --- | --- | --- | --- |
| changes | Linux x86_64 | 3.12.16 | `aeb287e` |
| rare | Linux x86_64 | 3.12.16 | `aeb287e` |
| mutants | Linux x86_64 | 3.12.16 | `aeb287e` |
| rollback | Linux x86_64 | 3.12.16 | `aeb287e` |
| latency | Linux x86_64 | 3.12.16 | `aeb287e` |
| coverage | Linux x86_64 | 3.14.11 | `aeb287e` |
<!-- /table -->
