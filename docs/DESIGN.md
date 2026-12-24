# Design

`probation` keeps the old version of a changed Python function in service while
the new version is tested on the same live calls. The new version takes over
only after enough evidence, and is rolled back automatically if it misbehaves.

This document covers what already exists, how the tool works, what can go wrong,
and what was rejected. Measured results are in [EVALUATION.md](EVALUATION.md).

## 1. What already exists

Checked in December 2026.

| Tool | Level | Live traffic | Stops side effects | Decides by itself |
|---|---|---|---|---|
| [GitHub Scientist](https://github.com/github/scientist) (Ruby) | code block | yes | no: "only safe for wrapping methods that aren't changing data" | no |
| [laboratory](https://github.com/joealcorn/laboratory) (Python port) | function | yes, inline | no | no |
| [Diffy](https://github.com/opendiffy/diffy) | HTTP service | yes, via proxy | no: needs a separate deployment | verdict only |
| [ShadowDiff](https://github.com/vishalrajofficial/ShadowDiff) | HTTP service | yes, via Envoy | rolls back SQL in a savepoint | no |
| [playback](https://github.com/Optibus/playback) | operation | records live, replays offline | yes, for functions you decorate by hand | no |
| [ZeroDiff](https://pypi.org/project/zerodiff/) | function | no: records, then replays in CI | no: "Side effects are not intercepted in v1" | CI exit code |
| [TechGuardCoders/Canary](https://github.com/TechGuardCoders/Canary) | backend | yes | no | fixed error-rate thresholds |
| [shadow-canary-router](https://github.com/Emmimal/shadow-canary-router) | ML model | yes | no | a fixed-sample significance test |

**ZeroDiff is the closest.** It targets the same problem (is this AI rewrite
equivalent?) and is further along on offline migration. It does not run in
production, route users, or control side effects.

**The gap.** None of these does all of the following for ordinary functions in a
normal deploy: finds what changed from git, runs old and new on the same live
call with side effects replayed, keeps versions consistent across nested calls,
and promotes or rolls back using a rule that stays valid under constant checking.

The individual ideas are not new. Two-version comparison is Scientist's, checking
the old version against itself is Diffy's, record and replay is playback's, and
the statistics are standard. The contribution is the combination, and handling
the places where the parts interact.

## 2. Overview

```
 CI                                   Production process
 ──────────────────────────────       ───────────────────────────────────────────
 git base..head                       live call
   │ AST diff, call graph                │
   ▼                                     ▼
 plan  ── PR comment                  trampoline ── nested? ─► version already pinned
   │                                     │ outermost
   ▼                                     ▼
 build ── probation.bundle.json ─►    route by stage ─► run old (or new, in canary)
          old source + hashes            │ sampled: snapshot + record effects
                                         ▼ bounded queue, drops when full
                                      shadow thread: run the other version,
                                         replaying effects, then judge
                                         │ match / mismatch / inconclusive
                                         ▼
                                      SQLite store (shared by workers)
                                         │ evidence, clusters, stage
                                         ▼
                                      SHADOW ─► CANARY 1→5→25→50% ─► PROMOTED
                                         └────────────┴─ any time ──► ROLLED BACK
```

### How changes are found

Both commits are read from git, never checked out or imported. A function has changed
if its *normal form* has: its syntax tree without comments, docstrings and formatting.
The normal form is the same in every Python version, so a bundle built on 3.14 fits an
application on 3.12. Its hash tells the runtime whether the code it finds is the code
the bundle was built for.

The plan also lists everything it can't put on probation: constants and classes, statements
outside functions (`app.main:<module>`), new functions, names that are defined twice, such as
a property with a setter, and files that can't be parsed or that no `import` can name. A
`source` folder without Python files is an error, because an empty plan looks like a safe one.

What a function can reach is worked out from the source: imports, annotations,
constructors, `super()`, `with`. A method call on an object of unknown type is linked to
every method of that name in the application. Too many links only cost coverage; a
missing one is caught at run time. Every refusal shows the chain, and says "may call" if
it rests on such a guess: `may call app.mail:send (through app.orders:confirm), which
uses smtplib, which sends email`.

### How calls are intercepted

At install time the function object's `__code__` is replaced by a small
trampoline. The function object keeps its identity, so references taken earlier
still go through it: `from billing import total`, FastAPI routes, decorator
closures, bound methods. Replacing the module attribute would miss all of those.

The old version is found by compiling the whole old source file (never running
it) and taking the matching code object. That keeps name mangling, `super()`,
`from __future__` flags and line numbers correct. It runs against the live
module's globals.

## 3. The hard problems

### 3.1 Side effects

While the served version runs on a sampled call, adapters record each external
call and its response on a *tape*. The shadow run gets the responses from the
tape and never reaches the real service.

**`sys.addaudithook` is not enough.**
[`experiments/audit_hook_gaps.py`](../experiments/audit_hook_gaps.py) checks this:

| Action | Audit events | Linux thread filter |
|---|---|---|
| `socket.connect` | `socket.connect` | blocked |
| `open(path, "w")` | `open` | blocked |
| `socket.sendto` | `socket.sendto` | blocked |
| `send` / `sendall`, open socket | **none** | blocked |
| `os.write` to an open socket | **none** | blocked |
| write to an open file | **none** | blocked |
| `sqlite3` INSERT, open connection | **none** | blocked |
| `psycopg` INSERT, open connection (C libpq) | **none** | blocked, but the caller hangs |
| asyncio `StreamWriter.write`, open connection | **none** | not tested |

A pooled database connection is the normal case, and it is invisible to audit
hooks. So there are several layers:

1. **Plan.** The functions a changed function can reach are scanned. A reference
   to a library that has no adapter and isn't on the safe list denies shadowing,
   with the reason. Unknown means no.
2. **Live objects.** The same check runs on the real objects behind the names,
   since a global may hold an open file, a raw connection or a lock that live calls
   wait for. Applications also create clients at startup or on first use, so the
   check is repeated before every shadow run. The plan lists what to look at by exact
   name, so a function that reads `service.rate` isn't refused because of
   `service.lock`. Objects are judged by their type, without running their code.
3. **Run time, Python.** Adapters replay `httpx`, `psycopg`, clock, random and
   UUID calls. Everything else that writes is refused: an audit hook, plus patches
   on socket methods, asyncio transports, `os.write`, queues and thread starts.
4. **Run time, kernel (Linux).** Shadow threads install a seccomp filter that
   denies the system calls that send data, open files for writing, write to files
   or start processes. It applies only to that thread and its children and can't
   be undone.

A refused effect raises a `BaseException`, so `except Exception` can't hide it,
and it also marks the run. The run is then inconclusive even if something
swallowed the exception, and the function stops being shadowed.

Layer 4 is a backstop. It protects the outside world, not the connection object:
a libpq call that is refused mid-write can leave that connection unusable. That
is why layers 1–3 refuse first.

**What counts as the same.** Writes must match in order. Reads may be reordered
between two writes, but not across one. A missing, extra or different call is an
effect mismatch. SQL is compared without its layout, but a different query is a
difference even if it returns the same rows: whether it also does so tomorrow is
for a person to judge. The clock is different: an extra clock read returns the last
recorded time, because that is a correct answer; it is not an external change.

**Rows.** `psycopg` turns bytes from the server into Python values with loaders that
need the live connection. A replay has none, so rows are decoded while recording.
The replay hands out copies of the finished values.

**Random numbers.** A generator shared between calls must not be advanced by a shadow
run, so its draws are recorded and replayed. One that is an argument, or is made
during the call, is copied with its state instead.

**Code that runs only because of us.** Copying, comparing and printing values can call
the application: `__deepcopy__`, `__eq__`, `__repr__`. `copy.deepcopy` even rebuilds an
exception by calling its class. Such calls are not traffic. They get the old version,
start no trial of their own, are not counted, and may have no side effects. Exceptions
are copied field by field.

**Clock.** `datetime.now` belongs to a C type and can't be patched normally.
Tools like freezegun swap the class for a subclass, which breaks identity checks
such as pydantic's `tp is datetime`. Instead the entry in the type's dictionary
is replaced and `PyType_Modified` is called, and the result is verified at
install. If it doesn't work, the clock is treated as uncontrolled.

### 3.2 Mixed versions

A `ContextVar` holds the active version. The outermost changed function sets it,
and nested changed functions follow it, so old A always calls old B. `ContextVar`s
follow `await` and `asyncio.create_task`, but not `ThreadPoolExecutor.submit` or
`threading.Thread`, so those two are wrapped to carry the version across.

Changed functions that can reach each other, including through unchanged
functions, form a **group**. A group has one stage and is promoted or rolled back
as a unit. The static call graph can miss dynamic calls, so when a call crosses
groups at run time the two groups are linked in the store and from then on behave
as one: the least advanced stage applies to both, and a rollback hits both.

A change is **unsupported** when the old version can't be run faithfully:

- it uses a name, or `self.method`, that no longer exists
- it reads a module-level value or class body that also changed: old code with a
  new constant is a combination that never ran in production
- it calls a changed function that is itself unsupported
- its parameters changed so that callers at head may pass arguments it rejects
- it is a generator, changed between sync and async, or has changed decorators

Unsupported functions ship like any normal deploy, and the plan says so. The
person merging sees that before the deploy. A problem that only appears at run
time is different, because nobody is looking: the old version keeps serving.

### 3.3 Mutable inputs

Arguments are deep-copied before the served version runs, and arguments and
result are copied together afterwards, so aliasing between them is preserved.
Both versions' final arguments are compared along with the result. If a copy
fails or is too large, the call is inconclusive.

Some inputs are not arguments. The values of the application's context variables are
copied too, and the shadow run gets a fresh context with them and with the caller's
decimal precision. Changes to them are compared like changes to arguments.

A FastAPI `Request` gets its own copy: own scope, own `request.state`, and a body that
is replayed from what the served version read. A WebSocket can't be copied.

### 3.4 Noise

On a mismatch, the version that served the call is replayed against its own tape.
If it doesn't reproduce its own result, the call is inconclusive. Matches aren't
rechecked, since a noisy function rarely matches by luck.

### 3.5 Intended changes

A mismatch is reduced to a signature: where the values differ (list positions
become `[*]`), the types, and how they relate, for example "smaller, within 1%",
"lost its time zone" or "one item longer". Calls with the same signature form a
cluster. Approving a cluster means "this difference is intended".

Direction and size are part of the signature on purpose. Without them, approving
a price increase would also approve a rounding bug on the same field.

### 3.6 Enough evidence

**The rule.** Promotion needs an upper limit on the mismatch rate below 0.1%, at
95% confidence, that is valid *whenever* you look.

A normal confidence interval is valid at one sample size chosen in advance. If you
check after every call and stop when it looks good, the error rate grows well
beyond 5%. So we use a test built for constant checking.

For a candidate rate `p`, define after `n` calls with `k` mismatches

```
E(p) = Σ over alternatives q of  weight(q) · [q^k (1−q)^(n−k)] / [p^k (1−p)^(n−k)]
```

If the true rate is `p`, `E(p)` is a non-negative martingale starting at 1. By
Ville's inequality, the chance that it *ever* reaches 20 is at most 1/20. So
rejecting every `p` with `E(p) ≥ 20` gives a limit that is wrong with probability
at most 5% over the whole run, however often it is checked. The weights are 0.9 on
`q = 0` and 0.1 on a Beta(1, 1000) distribution. The first makes clean runs
efficient; the second keeps the limit meaningful when there are mismatches.

- With no mismatches, a 0.1% limit takes about 3,000 compared calls.
- Any unexplained cluster blocks promotion, whatever the rate.
- Approving a cluster changes what is being counted *after seeing the data*, which
  would break the guarantee. So approval restarts the count.
- Inconclusive calls are not counted as compared. If they exceed 10% of sampled
  calls, promotion is blocked, because a bug may be hiding in them.

**What this doesn't say.** The limit is about traffic like the traffic seen. It
says nothing about inputs that never occurred. That is what the second rule is for.

**Every changed line must have run.** Lines are recorded with `sys.monitoring` on
a private copy of the code, so normal calls pay nothing. A line counts only if the
run that executed it matched. Lines *removed* from the old version count too:
deleting `if amount < 0: raise` leaves no new line to cover, so the plan requires
the old line to have run in a compared call. So do statements that *moved* into another
block, for example from `else` into the `if`: the text of the line is the same, but when it
runs is not. A changed default value is treated like a line that runs when a caller leaves
the argument out. Anything left is listed as unproven and blocks promotion.

### 3.7 Safe failure

- A failed canary call is never retried with the old version. The error is raised.
  Then the old version is replayed on the same input. If it fails the same way, the
  error was normal. If not, the group rolls back. It also rolls back if this can't be
  checked, unless the old version is known to raise this error and nothing was changed.
- If the failed call had already made an external change, the process stops serving
  the new version while it checks, because the next call could do the same damage.
- A canary call that hangs never fails and never returns. A supervisor thread looks
  for calls in progress that take far longer than the old version ever did, and
  rolls back.
- All of `probation`'s own work is wrapped. If it fails before the call, the old
  version serves. If it fails after, the result is returned and the sample dropped.

### 3.8 Many processes

State is in SQLite (WAL mode) behind a `StateStore` protocol.

- A rollback is a separate column, not a stage. Every advance is a conditional
  update that requires it to be empty and rechecks the evidence in the same
  transaction, so no ordering of workers can promote a rolled-back group. A
  trigger rejects any attempt to clear it.
- Workers poll `PRAGMA data_version`, which is cheap, and reload on change.
- If the store can't be reached, workers keep the last known state and never
  advance. A rollback found locally applies at once and is written later.
- A worker that starts without a store serves the old version.
- If the file is deleted or replaced under a running worker, the worker notices that
  its path leads to another file, reconnects, and collects its evidence again.
- Evidence is keyed by a hash of the group's old and new code. Each release records
  its groups and its policy, so the command line shows the rules the workers use.
- Some servers load the application once and then fork their workers. A fork waits until
  the store is not in use and closes the connection, because SQLite's must not be carried
  into another process. The child starts with new threads and without evidence: what the
  parent has not reported yet, the parent will report. Calling `install` in each worker,
  after the fork, also works, and avoids Python's warning about forking with threads.
- Linked groups split users by the same key, so a user gets the new version of all of
  them or of none.

**Repeated deploys.** If a second deploy happens before the first is promoted, its
base already contains unproven code. `probation build --carry` keeps the older
version for functions that haven't been promoted.

### 3.9 Overhead

- Unsampled calls do one context lookup, one stage check and one random draw.
- Sampled calls pay for the copies and recording. The comparison runs elsewhere.
- The queue is bounded. When full, work is dropped and counted.
- Shadow work has a budget (10% of one core by default). Over it, sampling pauses.

**Shadow code that hangs.** Python can't kill a thread. The shadow copy of the code
has a `sys.monitoring` callback on jumps, which raises once the deadline passes, so
endless loops in changed code stop. A hang elsewhere, such as in a C call, can't be
stopped: the thread is abandoned, the group is no longer shadowed, and a new thread
takes over. After two lost threads the process compares nothing any more. From then on it
serves the old version of everything not yet promoted, also in canary, because it would no
longer notice a wrong answer.

### 3.10 Privacy

By default the store holds types, sizes, relations and keyed hashes, never values.
A dictionary key or URL segment is shown only if it is a literal in the source
code; otherwise it may be data, and is shown as `*`. `capture="full"` stores
values, and is opt-in.

## 4. State machine

| From | To | When |
|---|---|---|
| SHADOW | CANARY 1% | evidence limit met, no unexplained cluster, no unproven line, inconclusive ≤ 10% |
| CANARY n | CANARY n+1 | enough clean canary calls at this step, and a minimum time |
| last CANARY | PROMOTED | same |
| any | ROLLED BACK | unexplained mismatch in canary, canary-only failure, slow canary, or `probation rollback` |

In the canary stage the comparison is reversed: the new version serves, and the
old one is replayed on the same input. A mismatch during SHADOW does not roll
back, because no user is affected; it blocks and waits for a person.

**Sticky routing.** `hash(group, key) < share`, so a user who gets the new version
keeps it as the share grows. The key comes from middleware or `probation.sticky()`.
Without a key, calls are assigned at random, which is not sticky.

**Slow canaries.** Each canary call is checked against the old version's 95th
percentile. If the new version matched, about 5% would be slower. The same kind of
continuously valid test rolls back when the share is credibly above 20%.

## 5. Failure modes

| Failure | Result |
|---|---|
| Effect with no adapter | refused; inconclusive; shadowing stops for the group; old serves |
| Old version makes an unrecorded effect | call is inconclusive; shadowing stops for the group |
| Background work writes after the function returns | same |
| Argument can't be copied | inconclusive |
| Shadow hangs | loop interrupted, or thread abandoned |
| Queue full | sample dropped and counted |
| Store unreachable | last known state; no promotion |
| Store file deleted | groups start again at SHADOW |
| Worker killed | unflushed evidence lost, which only delays promotion |
| Process forks | the child reports only its own calls |
| Fork while the store hangs | the child serves the old versions |
| Bundle doesn't match the running code | function reported as unsupported and left alone |
| Bug in `probation` | old version serves |

## 6. Rejected options

- **Run shadows in a separate process.** Stronger isolation, but live objects,
  closures and module state can't be sent there. A seccomp filter on the thread
  gives most of the benefit.
- **Fork for each sample.** Unsafe in a multi-threaded server, and missing on Windows.
- **Roll back a real transaction.** Takes real locks, uses up sequences, and does
  nothing for HTTP calls.
- **Audit hooks only.** See 3.1.
- **Retry a failed canary call with the old version.** Safe only when nothing was
  changed externally, which can't be proven in general.
- **Bayesian or fixed-size tests.** The first needs a prior people will argue about;
  the second isn't valid with constant checking.
- **Judge AI authorship from code style.** Unreliable. Commit markers only.
- **Compare every call.** Costs too much, and evidence stops being the limit quickly.

## 7. Version 1 scope

In: sync and async functions and methods, FastAPI, `httpx`, `psycopg` 3, SQLite
state on one host, a CLI, and a GitHub Action that comments on pull requests.

Out: generators, brand-new functions, functions that change global state,
multi-host state, other languages, a dashboard. These are reported, not skipped.

## 8. Known gaps

Things a reader of the code should know. Only the first could let a shadow run reach a
real service.

- **Where the check of live objects stops.** It looks 4 levels deep, at 50 items of each
  container and at 5,000 objects, and not into the objects of libraries, except FastAPI's
  `app.state`. A client written in C that is hidden from it, and hands its work to a thread
  of its own, isn't noticed. Everything that goes through Python's own sockets, files and
  queues is still refused.
- **Changing a shared object in a way the static rules can't see.** `x = CACHE; x[k] = 1` is
  found. `helper(CACHE)`, where `helper` changes its argument, is not, and then the shadow
  run changes the live object.
- **A cache below the function.** If a shadow run calls an `lru_cache` function that isn't
  itself on trial, its result stays in the live cache. It was computed from replayed
  answers, so it is what a live call would have stored, but it is stored earlier.
- **Lines are proven, not cases.** If `due <= 0` becomes `due < 0`, the line with the
  condition must run, but nobody checks that some call had `due == 0`. The two mistakes that
  slip through in the [evaluation](EVALUATION.md) are of this kind.
- **Order of dictionary keys.** `{"a": 1, "b": 2}` and `{"b": 2, "a": 1}` count as equal. If a
  service signs or hashes its JSON, that difference matters and isn't seen.
- **Approval is coarse.** It covers every later difference of the same kind at the same
  place, for example "`result['total']` got smaller", not only the example that was shown.
- **New `__init__`, old objects.** If a change adds an attribute in `__init__` and reads it in
  a method, the shadow run of the method sees an object made by the old `__init__`. That is
  reported as a difference and blocks, although the release as a whole is fine.
- **The plan is a prediction.** It can't know the type of an argument without annotation.
  If that turns out to be something uncontrolled, the old version keeps serving and
  `status` shows why.
- **Left out of the plan:** tests, docs, examples, `setup.py` and database migrations.
  `exclude` in `pyproject.toml` adds more.
