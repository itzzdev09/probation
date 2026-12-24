"""Routing, sampling and judging: what happens on every call to a changed function."""

from __future__ import annotations

import collections
import contextvars
import decimal
import functools
import hashlib
import inspect
import logging
import os
import queue
import random
import threading
import time
import traceback
import types
from asyncio import _get_running_loop
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from time import monotonic, perf_counter
from typing import Any

from . import effects, versions
from .context import ACTIVE, STICKY, Frame, Mode, Version, after_fork, inspecting
from .describe import Describer, Failure, Finding, Outcome, cluster_id, findings, measure
from .effects.ambient import real_time_ns
from .effects.tape import Replay, Tape
from .errors import Incomparable, ShadowAbort, ShadowTimeout, SnapshotError, StoreUnavailable
from .evidence import RateAlarm
from .machine import CANARY, PROMOTED, SHADOW, GroupRow, combine, judge, share
from .policy import Policy
from .shadow import Worker
from .snapshot import snapshot
from .store import ClusterHit, Evidence, Release, StateStore, connected

log = logging.getLogger("probation")

# Bound now, before the clock adapter replaces them.
_perf_counter, _monotonic = perf_counter, monotonic
_generator = random.Random()  # private, so the application's own sequence is untouched
_random = _generator.random

_OLD, _NEW = Version.OLD, Version.NEW
SERVE_OLD, SERVE_BOTH, SERVE_NEW = 0, 1, 2

_UNSET = object()  # value of a context variable that has none
MAX_ABANDONED = 2  # shadow threads a process may lose before it stops comparing
_FORK_PATIENCE = 5.0  # seconds a fork may wait for the state thread; it needs milliseconds
_BASELINE = 512  # served-version durations kept for the slow-canary check


@dataclass(slots=True)
class Member:
    """One changed function with both versions."""

    id: str
    old: versions.Runnable
    new: versions.Runnable
    is_async: bool
    names: tuple[str, ...]  # positional parameter names
    defaults: tuple[str, ...]  # parameters whose default changed
    group: Group = field(repr=False)
    look: Callable[[], str | None] = lambda: None  # finds what shadow runs may not touch

    def runnable(self, version: Version) -> versions.Runnable:
        return self.old if version is _OLD else self.new

    def default_line(self, name: str) -> tuple[str, int, int]:
        """Changed defaults are proven like lines, under negative numbers."""
        return self.id, int(_NEW), -1 - self.defaults.index(name)

    def note_defaults(self, frame: Frame, args: tuple[Any, ...], kwargs: dict[str, Any]) -> None:
        if frame.lines is not None:
            given = self.names[: len(args)]
            for name in self.defaults:
                if name not in kwargs and name not in given:
                    frame.lines.add(self.default_line(name))


class Group:
    """Changed functions that are promoted or rolled back together."""

    def __init__(self, group_id: str) -> None:
        self.id = group_id
        self.family = group_id  # the same for all linked groups, so users are split alike
        self.members: list[Member] = []
        self.lines: set[tuple[str, int, int]] = set()
        # Read on every call, written by the supervisor.
        self.mode = SERVE_OLD
        self.share = 0.0
        self.sample_rate = 0.0
        self.paused = 0  # canary failures being checked; the old version serves meanwhile
        self.frames = (Frame(_OLD, group_id), Frame(_NEW, group_id))
        # State
        self.row: GroupRow | None = None
        self.stage, self.step = SHADOW, 0
        self.rolled_back: str | None = None  # found here, maybe not stored yet
        self.stored_rollback = False
        self.held: str | None = None
        self.lock = threading.Lock()
        self.evidence = Evidence(0, SHADOW, 0)
        self.links: set[str] = set()
        # Canary health
        self.baseline: collections.deque[float] = collections.deque(maxlen=_BASELINE)
        self.timed = 0  # calls added to the baseline so far
        self.slow_limit: float | None = None
        self.alarm = RateAlarm(allowed=0.2, suspected=0.5)
        self.old_failures: set[str] = set()
        self.running: dict[int, float] = {}  # canary calls in progress, by start time


@dataclass(slots=True)
class Job:
    """A sampled call, waiting to be compared."""

    member: Member
    version: Version  # the one that served
    before: Any  # (args, kwargs, context variables), copied before the call
    tape: Tape
    frame: Frame
    outcome: Outcome = field(default_factory=Outcome)
    duration: float = 0.0
    paused: bool = False
    decimals: decimal.Context = field(default_factory=lambda: decimal.getcontext().copy())


class Runtime:
    def __init__(self, store: StateStore, policy: Policy, words: Iterable[str] = ()) -> None:
        self.store = store
        self.policy = policy
        self.words = frozenset(words)
        self.describer = Describer(os.urandom(32), self.words, full=policy.capture == "full")
        self.has_key = False
        self.groups: dict[str, Group] = {}
        self.context_vars: tuple[contextvars.ContextVar[Any], ...] = ()
        self.unsupported: dict[str, str] = {}  # changed functions that run unprotected
        self.release = ""  # the commit, if installed from a bundle
        self.jobs: queue.Queue[Any] = queue.Queue(maxsize=policy.queue_size)
        self.worker: Worker | None = None
        self.abandoned = 0
        self.disabled: str | None = None
        self.can_track_lines = False
        self.store_ok = False
        self.stats: collections.Counter[str] = collections.Counter()
        self.tokens = 1.0  # seconds of shadow work we may still do
        self.refilled = _monotonic()
        self.wake = threading.Event()
        self.messages: collections.deque[str] = collections.deque(maxlen=100)
        self.tick_lock = threading.Lock()  # held while the store is in use
        self.forking = 0  # the thread that is about to fork and has the lock
        self.stopping = False
        self.supervisor: threading.Thread | None = None

    # -- life cycle ----------------------------------------------------------------

    def start(self, packages: set[str]) -> None:
        self.can_track_lines = versions.start_monitoring()
        effects.install(packages)

    def begin(self) -> None:
        """Load the shared state, then start the background threads."""
        self._tick(flush=False)
        self._start_threads()
        if hasattr(os, "register_at_fork"):
            os.register_at_fork(
                before=self._before_fork,
                after_in_parent=self._after_fork_in_parent,
                after_in_child=self._after_fork_in_child,
            )

    def _start_threads(self) -> None:
        self.worker = Worker(self.jobs, self._judge_job)
        self.worker.start()
        self.supervisor = threading.Thread(
            target=self._supervise, name="probation-state", daemon=True
        )
        self.supervisor.start()

    def _before_fork(self) -> None:
        """Finish with the store. SQLite connections must not be carried into another process,
        and if the state thread were inside SQLite now, its locks would stay locked there."""
        if not self.stopping and self.tick_lock.acquire(timeout=_FORK_PATIENCE):
            self.forking = threading.get_ident()
            self.store.close()  # the next use connects again

    def _after_fork_in_parent(self) -> None:
        if self.forking == threading.get_ident():
            self.forking = 0
            self.tick_lock.release()

    def _after_fork_in_child(self) -> None:
        if self.stopping:
            return
        ready = self.forking == threading.get_ident()
        # Only the forking thread lives on. What the others were doing is the parent's
        # business, and the parent also reports what this process has seen until now.
        self.forking = 0
        self.tick_lock, self.wake = threading.Lock(), threading.Event()
        self.jobs = queue.Queue(maxsize=self.policy.queue_size)
        self.abandoned, self.disabled = 0, None
        self.stats.clear()
        self.messages.clear()
        _generator.seed()
        after_fork()
        for group in self.groups.values():
            group.lock = threading.Lock()
            now = group.evidence
            group.evidence = Evidence(now.epoch, now.stage, now.step)
            group.running, group.paused = {}, 0
        if ready:
            self._start_threads()
            return
        # A thread of the parent was using the store, so here it may not even be closed.
        self.stopping = True
        for group in self.groups.values():
            self.roll_back(group, "forked while the state was in use")
        log.warning("probation: forked while the state was in use; serving the old versions")

    def stop(self) -> None:
        if self.stopping:
            return
        self.stopping = True
        self.wake.set()
        if self.supervisor is not None:
            self.supervisor.join(5)
        if self.worker is not None:
            self.worker.abandoned = True
            try:
                self.jobs.put_nowait(None)
            except queue.Full:
                pass
            self.worker.thread.join(2)
        self.store.close()

    def drain(self, timeout: float = 30.0) -> bool:
        """Wait until queued work is judged and stored. For tests and scripts."""
        end = _monotonic() + timeout
        while _monotonic() < end:
            worker = self.worker
            if self.jobs.empty() and (worker is None or worker.current is None):
                time.sleep(0.01)  # a job may be between the queue and the worker
                if self.jobs.empty() and (worker is None or worker.current is None):
                    self._tick(flush=True)
                    return True
            time.sleep(0.005)
        return False

    # -- registration --------------------------------------------------------------

    def add(self, group: Group) -> None:
        self.groups[group.id] = group
        if not self.can_track_lines:
            group.held = "no free sys.monitoring tool id, so lines can't be tracked"

    # -- the call path -------------------------------------------------------------

    def dispatcher(self, member: Member) -> Callable[[tuple[Any, ...], dict[str, Any]], Any]:
        """The function that every call to `member` goes through."""
        group = member.group
        gid = group.id
        active, activate, deactivate = ACTIVE.get, ACTIVE.set, ACTIVE.reset
        old, new = member.old.plain, member.new.plain
        old_frame = group.frames[_OLD]
        rnd = _random
        run_routed = self._routed_async if member.is_async else self._routed_sync
        nested = self._nested

        if member.is_async:

            async def dispatch_async(args: tuple[Any, ...], kwargs: dict[str, Any]) -> Any:
                frame = active()
                if frame is not None and (frame.ended_at is None or not frame.lapsed()):
                    return await nested(member, frame)(*args, **kwargs)
                mode = group.mode
                if mode == SERVE_NEW:
                    return await new(*args, **kwargs)
                if mode == SERVE_BOTH or rnd() < group.sample_rate:
                    return await run_routed(member, args, kwargs)
                token = activate(old_frame)
                try:
                    return await old(*args, **kwargs)
                finally:
                    _reset(token)

            return dispatch_async

        def dispatch(args: tuple[Any, ...], kwargs: dict[str, Any]) -> Any:
            frame = active()
            if frame is not None and (frame.ended_at is None or not frame.lapsed()):
                return (
                    nested(member, frame)
                    if frame.group is not gid or frame.mode or frame.version
                    else old
                )(*args, **kwargs)
            mode = group.mode
            if mode == SERVE_NEW:
                return new(*args, **kwargs)
            if mode == SERVE_BOTH or rnd() < group.sample_rate:
                return run_routed(member, args, kwargs)
            token = activate(old_frame)
            try:
                return old(*args, **kwargs)
            finally:
                deactivate(token)

        return dispatch

    def _nested(self, member: Member, frame: Frame) -> Callable[..., Any]:
        """Follow the version chosen by the outermost changed function."""
        try:
            if frame.group != member.group.id:
                self._link(frame.group, member.group.id)
        except Exception:
            self._internal_error("link")
        function = member.runnable(frame.version).pick(frame.mode, frame.traced)
        if member.defaults and frame.lines is not None:
            return _noting_defaults(member, frame, function)
        return function

    def _link(self, a: str, b: str) -> None:
        group = self.groups.get(a)
        if group is None or b in group.links or b not in self.groups:
            return
        # The static call graph missed this edge. From now on both groups act as one.
        group.links.add(b)
        self.groups[b].links.add(a)
        for one in (group, self.groups[b]):
            if one.mode != SERVE_OLD:
                self._refresh_mode(one)
        self.wake.set()

    def _choose(self, group: Group) -> Version:
        if group.mode != SERVE_BOTH or group.paused:
            return _OLD
        key = STICKY.get()
        if key is None:
            return _NEW if _random() < group.share else _OLD
        return _NEW if bucket(group.family, key) < group.share else _OLD

    def _prepare(self, member: Member, args: Any, kwargs: Any) -> tuple[Version, Job | None]:
        """Route one call and, if it is sampled, copy its input. Never raises."""
        version = _OLD
        group = member.group
        try:
            version = self._choose(group)
            if group.mode == SERVE_BOTH:
                rate = self.policy.canary_sample_rate if version is _NEW else group.sample_rate
                if rate < 1 and _random() >= rate:
                    return version, None
            if not self._has_capacity(group):
                return version, None
            late = functools.partial(self._late, group)
            tape = Tape(real_time_ns(), on_late=late, loop=_get_running_loop())
            frame = Frame(version, group.id, Mode.RECORD, tape=tape, traced=True)
            if group.mode == SERVE_BOTH and version is _OLD:
                # Recorded only to time the old version under the same conditions.
                return version, Job(member, version, None, tape, frame)
            before = snapshot((args, kwargs, self._read_context()), self.policy.max_nodes)
            return version, Job(member, version, before, tape, frame)
        except SnapshotError as exc:
            self._inconclusive(group, f"arguments: {exc}")
        except Exception:
            self._internal_error("prepare")
            return _OLD, None
        return version, None

    def _has_capacity(self, group: Group) -> bool:
        if self.disabled or group.held or group.rolled_back:
            return False
        if self.jobs.full():
            self.stats["dropped: queue full"] += 1
            return False
        now = _monotonic()
        self.tokens = min(
            self.tokens + (now - self.refilled) * self.policy.shadow_budget,
            max(1.0, 2 * self.policy.shadow_budget),
        )
        self.refilled = now
        if self.tokens <= 0:
            self.stats["dropped: over budget"] += 1
            return False
        return True

    def _routed_sync(self, member: Member, args: tuple[Any, ...], kwargs: dict[str, Any]) -> Any:
        version, job = self._prepare(member, args, kwargs)
        frame = job.frame if job else member.group.frames[version]
        run = member.runnable(version)
        function = run.plain if job is None or version is _NEW else run.traced
        if member.defaults:
            member.note_defaults(frame, args, kwargs)
        token = ACTIVE.set(frame)
        start = _perf_counter()
        if version is _NEW:
            member.group.running[id(token)] = start
        try:
            result = function(*args, **kwargs)
        except Exception as exc:
            duration = _perf_counter() - start
            _reset(token)
            self._failed(member, version, job, args, kwargs, exc, duration)
            raise
        except BaseException:
            _reset(token)
            raise
        finally:
            member.group.running.pop(id(token), None)
        duration = _perf_counter() - start
        _reset(token)
        self._returned(member, version, job, args, kwargs, result, duration)
        return result

    async def _routed_async(
        self, member: Member, args: tuple[Any, ...], kwargs: dict[str, Any]
    ) -> Any:
        version, job = self._prepare(member, args, kwargs)
        frame = job.frame if job else member.group.frames[version]
        run = member.runnable(version)
        function = run.plain if job is None or version is _NEW else run.traced
        if member.defaults:
            member.note_defaults(frame, args, kwargs)
        token = ACTIVE.set(frame)
        start = _perf_counter()
        if version is _NEW:
            member.group.running[id(token)] = start
        try:
            result = await function(*args, **kwargs)
        except Exception as exc:
            duration = _perf_counter() - start
            _reset(token)
            self._failed(member, version, job, args, kwargs, exc, duration)
            raise
        except BaseException:  # cancelled: nothing to compare
            _reset(token)
            raise
        finally:
            member.group.running.pop(id(token), None)
        duration = _perf_counter() - start
        _reset(token)
        self._returned(member, version, job, args, kwargs, result, duration)
        return result

    # -- after the call ------------------------------------------------------------

    def _returned(
        self, member: Member, version: Version, job: Job | None, args: Any, kwargs: Any,
        result: Any, duration: float,
    ) -> None:  # fmt: skip
        try:
            self._time(member.group, version, duration, job is not None)
            if job is not None:
                self._submit(job, args, kwargs, result, None, duration)
        except Exception:
            self._internal_error("record result")

    def _failed(
        self, member: Member, version: Version, job: Job | None, args: Any, kwargs: Any,
        exc: Exception, duration: float,
    ) -> None:  # fmt: skip
        group = member.group
        try:
            failure = Failure.of(exc)
            submitted = False
            wrote = job is not None and job.tape.writes > 0
            if version is _OLD:
                group.old_failures.add(failure.kind)
            elif wrote:
                # Never retried: the outside world has already changed. Stop serving the
                # new version until we know whether the old one fails the same way.
                assert job is not None
                with group.lock:
                    group.paused += 1
                job.paused = True
            if job is not None:
                submitted = self._submit(job, args, kwargs, None, failure, duration)
            if (
                version is _NEW
                and not submitted
                and (wrote or failure.kind not in group.old_failures)
            ):
                detail = " after an external change" if wrote else ""
                self.roll_back(group, f"canary call failed{detail}: {failure.kind}")
                self._unpause(job)
        except Exception:
            self._internal_error("record failure")
            if version is _NEW:
                self.roll_back(group, "canary call failed and could not be checked")

    def _submit(
        self, job: Job, args: Any, kwargs: Any, result: Any, failure: Failure | None,
        duration: float,
    ) -> bool:  # fmt: skip
        """Copy the outcome and queue the comparison. False if it can't be compared."""
        group = job.member.group
        job.frame.end()
        unusable = job.tape.close()
        if job.before is None:
            return False
        if unusable is not None:
            if job.tape.uncontrolled:
                self._hold(group, f"uncontrolled effect in the served version: {unusable}")
            self._inconclusive(group, unusable)
            return False
        try:
            limit = self.policy.max_nodes
            details = failure.args if failure is not None else None
            after = snapshot((args, kwargs, result, details, self._read_context()), limit)
        except SnapshotError as exc:
            self._inconclusive(group, f"result: {exc}")
            return False
        args, kwargs, result, details, context = after
        job.duration = duration
        job.outcome = Outcome(
            result=result,
            failure=Failure(failure.kind, details) if failure is not None else None,
            arguments=self._inputs(job.member, args, kwargs, context),
            lines=job.frame.lines or set(),
        )
        try:
            self.jobs.put_nowait(job)
        except queue.Full:
            self.stats["dropped: queue full"] += 1
            return False
        return True

    def _time(self, group: Group, version: Version, duration: float, recorded: bool) -> None:
        """Compare canary durations with the old version's 95th percentile."""
        if not recorded:
            return
        if version is _OLD:
            group.baseline.append(duration)
            group.timed += 1
            if group.timed >= 100 and (group.slow_limit is None or group.timed % 64 == 0):
                ordered = sorted(group.baseline)
                group.slow_limit = ordered[int(len(ordered) * 0.95)] * 1.2 + 0.001
        elif group.slow_limit is not None and group.alarm.add(duration > group.slow_limit):
            self.roll_back(group, "canary calls are slower than the old version's 95th percentile")

    def _late(self, group: Group, what: str) -> None:
        self._hold(group, f"uncontrolled effect: {what}")

    # -- judging, on the shadow thread ---------------------------------------------

    def _judge_job(self, job: Job, worker: Worker) -> None:
        started = _perf_counter()
        try:
            self._judge(job, worker)
        except BaseException:  # the application's own __eq__ may raise anything
            self._internal_error("judge")
            if not worker.abandoned:
                self._inconclusive(job.member.group, "internal error")
                if job.version is _NEW and job.outcome.failure is not None:
                    self.roll_back(job.member.group, "canary failure could not be checked")
        finally:
            self.tokens -= _perf_counter() - started
            self._unpause(job)

    def _judge(self, job: Job, worker: Worker) -> None:
        group = job.member.group
        primary = job.outcome
        problem = job.member.look()
        if problem is not None:
            self._hold(group, problem)
            return self._unjudged(job, problem)
        try:
            other = self._replay(job, job.version.other, worker)
        except SnapshotError as exc:
            return self._unjudged(job, str(exc))
        if worker.abandoned:
            return
        if other.blocked:
            self._hold(group, f"uncontrolled effect in the shadow run: {other.blocked}")
            return self._unjudged(job, f"uncontrolled effect: {other.blocked}")
        try:
            found = self._differences(job, other)
            if found:
                # Before blaming the change, see if the served version agrees with itself.
                again = self._replay(job, job.version, worker)
                if worker.abandoned:
                    return
                if again.blocked or again.timed_out or again.effect or self._unstable(job, again):
                    return self._unjudged(job, "the same version gives different answers")
        except (Incomparable, SnapshotError) as exc:
            return self._unjudged(job, str(exc))
        if not found:
            with group.lock:
                group.evidence.matched += 1
            self._credit(group, primary.lines | other.lines)
            self.stats["matched"] += 1
            return
        self._mismatch(job, found, primary.lines | other.lines)

    def _differences(self, job: Job, other: Outcome) -> list[Finding]:
        old, new = job.outcome, other
        if job.version is _NEW:
            old, new = new, old
        return findings(old, new, self.policy.float_tolerance)

    def _unstable(self, job: Job, again: Outcome) -> bool:
        return bool(findings(job.outcome, again, self.policy.float_tolerance))

    def _unjudged(self, job: Job, reason: str) -> None:
        group = job.member.group
        self._inconclusive(group, reason)
        failure = job.outcome.failure
        if (
            job.version is _NEW
            and failure is not None
            and (job.paused or failure.kind not in group.old_failures)
        ):
            self.roll_back(group, f"canary call failed and could not be checked: {failure.kind}")

    def _mismatch(self, job: Job, found: list[Finding], lines: set[tuple[str, int, int]]) -> None:
        group, member = job.member.group, job.member
        with inspecting(Incomparable):
            signature = self.describer.signature(found)
            cid = cluster_id(group.id, member.id, signature)
            arguments = self._inputs(member, *job.before)
            hit = ClusterHit(
                cid, member.id, "; ".join(signature), self.describer.example(found, arguments),
                measure(arguments),
            )  # fmt: skip
        approved = group.row is not None and cid in group.row.approved
        with group.lock:
            known = group.evidence.clusters.get(cid)
            if known is None:
                group.evidence.clusters[cid] = hit
            else:
                known.count += 1
                if hit.size < known.size:
                    known.example, known.size = hit.example, hit.size
        if approved:
            self._credit(group, lines)
        self.stats["expected" if approved else "mismatched"] += 1
        if job.version is _NEW and not approved:
            self.roll_back(group, f"canary mismatch in {member.id}: {hit.summary}")

    def _credit(self, group: Group, lines: set[tuple[str, int, int]]) -> None:
        """These lines ran in a call that matched, so they are proven."""
        for line in lines - versions.proven:
            # A nested function may belong to a linked group.
            owner = next((g for g in self.groups.values() if line in g.lines), group)
            with owner.lock:
                owner.evidence.lines.add(line)
            versions.proven.add(line)

    def _replay(self, job: Job, version: Version, worker: Worker) -> Outcome:
        """Run one version on a copy of the input, answering its effects from the tape."""
        member = job.member
        args, kwargs, values = snapshot(job.before, self.policy.max_nodes)
        replay = Replay(job.tape)
        policy = self.policy
        limit = min(
            max(job.duration * policy.slowdown_limit, policy.min_time_limit), policy.max_time_limit
        )
        deadline = _perf_counter() + limit
        frame = Frame(
            version, member.group.id, Mode.REPLAY, replay=replay, traced=True, deadline=deadline
        )
        out = Outcome()
        function = member.runnable(version).guarded
        worker.deadline = deadline
        # A fresh context, so that a shadow run sees what its call saw and leaves nothing behind.
        context = contextvars.Context()
        context.run(self._enter, frame, values, job.decimals)
        try:
            if member.is_async:
                out.result = worker.run_async(function(*args, **kwargs), limit, context)
            else:
                out.result = context.run(function, *args, **kwargs)
        except ShadowTimeout:
            out.timed_out = True
        except ShadowAbort:
            pass  # the replay knows why
        except BaseException as exc:
            out.failure = Failure.of(exc)
        finally:
            worker.deadline = None
            frame.end()
        out.blocked = replay.blocked
        if out.blocked is None and not out.timed_out:
            out.effect = replay.finish()
        out.arguments = self._inputs(member, args, kwargs, context.run(self._read_context))
        out.lines = frame.lines or set()
        return out

    def _read_context(self) -> list[Any]:
        return [v.get(_UNSET) for v in self.context_vars]

    def _enter(self, frame: Frame, values: list[Any], decimals: decimal.Context) -> None:
        ACTIVE.set(frame)
        decimal.setcontext(decimals.copy())
        for variable, value in zip(self.context_vars, values, strict=True):
            if value is not _UNSET:
                variable.set(value)

    def _inputs(
        self, member: Member, args: Any, kwargs: dict[str, Any], context: list[Any]
    ) -> dict[str, Any]:
        """Everything a call can change in place, by name."""
        names = member.names
        named: dict[str, Any] = {
            names[i] if i < len(names) else f"args[{i}]": a for i, a in enumerate(args)
        }
        found = zip(self.context_vars, context, strict=True)
        return named | kwargs | {f"context {c.name}": v for c, v in found if v is not _UNSET}

    # -- results -------------------------------------------------------------------

    def _inconclusive(self, group: Group, reason: str) -> None:
        with group.lock:
            counts = group.evidence.inconclusive
            counts[reason] = counts.get(reason, 0) + 1
        self.stats["inconclusive"] += 1

    def _hold(self, group: Group, reason: str) -> None:
        """Stop comparing this group: nothing more can be learned safely."""
        if group.held is None:
            group.held = reason
            with group.lock:
                group.evidence.held = reason
            self._refresh_mode(group)
            if group.stage == CANARY:
                self.roll_back(group, f"calls can no longer be compared: {reason}")
            self._say(f"stopped shadowing {_title(group)}: {reason}")

    def roll_back(self, group: Group, reason: str) -> None:
        """Takes effect in this process at once; the supervisor tells the others."""
        if group.rolled_back is None:
            group.rolled_back = reason
            group.mode, group.share, group.sample_rate = SERVE_OLD, 0.0, 0.0
            self._say(f"rolled back {_title(group)}: {reason}")

    def _unpause(self, job: Job | None) -> None:
        if job is not None and job.paused:
            job.paused = False
            with job.member.group.lock:
                job.member.group.paused -= 1

    def _internal_error(self, where: str) -> None:
        self.stats["internal errors"] += 1
        if self.stats["internal errors"] <= 10:
            details = traceback.format_exc()
            self._say(f"internal error ({where}); the call was not affected\n{details}")

    def _say(self, message: str) -> None:
        """Log from the supervisor: a locked shadow thread can't write to log files."""
        self.messages.append(message)
        self.wake.set()

    # -- shared state, on the supervisor thread ------------------------------------

    def _supervise(self) -> None:
        next_flush = _monotonic() + self.policy.flush_seconds
        while True:
            self.wake.wait(self.policy.poll_seconds)
            urgent = self.wake.is_set()
            self.wake.clear()
            while self.messages:
                log.warning("probation: %s", self.messages.popleft())
            stopping = self.stopping
            flush = urgent or stopping or _monotonic() >= next_flush
            try:
                self._watch_canaries()
                self._watch_worker()
                self._tick(flush=flush)
            except Exception:
                self._internal_error("supervisor")
            if flush:
                next_flush = _monotonic() + self.policy.flush_seconds
            if stopping:
                return

    def _tick(self, *, flush: bool) -> None:
        """Exchange state with the store. If it is unavailable, keep what we know."""
        with self.tick_lock:
            self._exchange(flush=flush)

    def _exchange(self, *, flush: bool) -> None:
        try:
            self._push_rollbacks()
            if not flush and self.store_ok and not self.store.changed():
                return
            if not self.store_ok:
                self._register()
            if flush:
                self._flush()
            rows = self.store.load()
            if any(gid not in rows for gid in self.groups):
                self._register()  # someone replaced the store
                rows = self.store.load()
            self._apply(rows)
            self._push_rollbacks()
            if flush and self._advance(rows):
                self._apply(self.store.load())
            self.store_ok = True
        except StoreUnavailable as exc:
            if self.store_ok:
                self._say(f"state store unavailable, not promoting: {exc}")
            self.store_ok = False
            self.stats["store errors"] += 1

    def _register(self) -> None:
        label = self.release or hashlib.sha256("".join(sorted(self.groups)).encode()).hexdigest()
        self.store.announce(
            Release(label[:12], tuple(self.groups), self.policy, dict(self.unsupported))
        )
        for group in self.groups.values():
            self.store.register(group.id, [m.id for m in group.members], sorted(group.lines))
            if group.held:
                with group.lock:
                    group.evidence.held = group.held
        if not self.has_key:
            full = self.policy.capture == "full"
            self.describer = Describer(self.store.key(), self.words, full=full)
            self.has_key = True

    def _flush(self) -> None:
        for group in self.groups.values():
            for other in tuple(group.links):
                if group.row is None or other not in group.row.links:
                    self.store.link(group.id, other)
            with group.lock:
                evidence = group.evidence
                if not (
                    evidence.matched or evidence.clusters or evidence.inconclusive
                    or evidence.lines or evidence.held
                ):  # fmt: skip
                    continue
                group.evidence = Evidence(evidence.epoch, evidence.stage, evidence.step)
            try:
                self.store.record(group.id, evidence)
            except BaseException:  # whatever it was, a difference must never get lost
                with group.lock:
                    _merge(evidence, group.evidence)
                    group.evidence = evidence
                raise

    def _push_rollbacks(self) -> None:
        for group in self.groups.values():
            if group.rolled_back is not None and not group.stored_rollback:
                self.store.rollback(group.id, group.rolled_back)
                group.stored_rollback = True

    def _apply(self, rows: dict[str, GroupRow]) -> None:
        if any(self._lost_lines(group, rows[group.id]) for group in self.groups.values()):
            versions.forget_proven()  # the store was replaced: look at every line again
        for group in self.groups.values():
            row = rows[group.id]
            component = connected(rows, group.id)
            stage, step, rolled = combine(component)
            group.row = row
            versions.proven.update(group.lines - set(row.unproven))
            group.links.update(r.id for r in component if r.id != group.id)
            if rolled is not None:
                if group.rolled_back is None:
                    group.rolled_back = rolled.reason or "rolled back"
                group.stored_rollback = row.rolled_back_at is not None
            elif group.rolled_back is not None:
                group.stored_rollback = False  # the store lost it: write it again
            held = next((r.held for r in component if r.held), None)
            group.held = group.held or held
            if (stage, step) != (group.stage, group.step):
                group.alarm = RateAlarm(allowed=0.2, suspected=0.5)
            group.stage, group.step = stage, step
            effective = GroupRow(id=group.id, members=(), stage=stage, step=step)
            group.share = share(effective, self.policy)
            with group.lock:
                now = (row.epoch, row.stage, row.step)
                evidence = group.evidence
                if now != (evidence.epoch, evidence.stage, evidence.step):
                    # Differences must never get lost. Matches from another stage may be:
                    # that only delays promotion.
                    evidence.matched = 0
                    evidence.epoch, evidence.stage, evidence.step = now
            self._refresh_mode(group)

    @staticmethod
    def _lost_lines(group: Group, row: GroupRow) -> bool:
        """True if the store doesn't know of a line this process has proven and reported."""
        proven = versions.proven & set(row.unproven)
        with group.lock:
            return bool(proven - group.evidence.lines)

    def _refresh_mode(self, group: Group) -> None:
        stage, links = group.stage, tuple(group.links)  # other threads may add links
        group.family = min((group.id, *links))
        for other in links:
            linked = self.groups.get(other)
            if linked is not None and linked.stage == SHADOW:
                stage = SHADOW
            if linked is not None and linked.rolled_back:
                group.rolled_back = group.rolled_back or linked.rolled_back
        if group.rolled_back is not None or stage == SHADOW:
            group.mode = SERVE_OLD
        elif stage == PROMOTED:
            group.mode = SERVE_NEW
        elif self.disabled is not None:
            group.mode = SERVE_OLD  # nothing here can check the new version any more
        else:
            group.mode = SERVE_BOTH
        comparing = group.rolled_back is None and not group.held and self.disabled is None
        group.sample_rate = self.policy.sample_rate if comparing else 0.0

    def _advance(self, rows: dict[str, GroupRow]) -> bool:
        moved = False
        for gid, group in self.groups.items():
            row = rows[gid]
            if group.rolled_back is None and row.stage != PROMOTED:
                ready = judge(row, self.policy, time.time()).ready
                if ready and self.store.try_advance(gid, self.policy):
                    moved = True
        return moved

    def _watch_canaries(self) -> None:
        """A canary call that hangs never reports anything, so look for it."""
        for group in self.groups.values():
            started = min(list(group.running.values()), default=None)
            if started is None or group.rolled_back:
                continue
            longest = max(list(group.baseline), default=0.0)
            limit = max(self.policy.max_time_limit, longest * self.policy.slowdown_limit)
            if _perf_counter() - started > limit:
                self.roll_back(group, f"a canary call was still running after {limit:.3g} seconds")

    def _watch_worker(self) -> None:
        worker = self.worker
        if worker is None or (worker.thread.is_alive() and not worker.overdue(grace=0.5)):
            return
        # Python can't stop a thread. Leave it behind; its effects stay blocked for good.
        job = worker.current
        worker.abandoned = True
        self.abandoned += 1
        self.stats["abandoned threads"] += 1
        if job is not None:
            self._hold(job.member.group, f"shadow run hung in {worker.where()}")
            self._unjudged(job, "shadow run hung")
            self._unpause(job)
        if self.abandoned >= MAX_ABANDONED:
            self.disabled = "lost too many shadow threads"
            self._say(f"{self.disabled}; this process serves the old versions from now on")
            for group in self.groups.values():
                self._refresh_mode(group)
            self.worker = None
            return
        self.worker = Worker(self.jobs, self._judge_job)
        self.worker.start()


def _noting_defaults(
    member: Member, frame: Frame, function: Callable[..., Any]
) -> Callable[..., Any]:
    def call(*args: Any, **kwargs: Any) -> Any:
        member.note_defaults(frame, args, kwargs)
        return function(*args, **kwargs)

    return call


def _title(group: Group) -> str:
    return ", ".join(m.id for m in group.members) or group.id


def _reset(token: Any) -> None:
    try:
        ACTIVE.reset(token)
    except ValueError:
        # A coroutine was closed from another context; that context never had our frame.
        pass


def _merge(into: Evidence, more: Evidence) -> None:
    if (into.epoch, into.stage, into.step) == (more.epoch, more.stage, more.step):
        into.matched += more.matched
    for reason, count in more.inconclusive.items():
        into.inconclusive[reason] = into.inconclusive.get(reason, 0) + count
    for cid, hit in more.clusters.items():
        known = into.clusters.setdefault(cid, hit)
        if known is not hit:
            known.count += hit.count
    into.lines |= more.lines
    into.held = into.held or more.held


def bucket(group: str, key: str) -> float:
    """A stable number in [0, 1). The same user keeps the same version as the share grows."""
    digest = hashlib.blake2b(f"{group}\0{key}".encode(), digest_size=8).digest()
    return int.from_bytes(digest) / 2**64


def parameter_names(function: types.FunctionType) -> tuple[str, ...]:
    kinds = (inspect.Parameter.POSITIONAL_ONLY, inspect.Parameter.POSITIONAL_OR_KEYWORD)
    return tuple(n for n, p in versions.signature(function).parameters.items() if p.kind in kinds)
