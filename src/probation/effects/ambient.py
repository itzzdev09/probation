"""Clock, random and UUID adapters.

These read values from the environment rather than changing anything outside. The
shadow run gets the recorded values. An extra clock read is answered with the last
recorded time, since that is a correct answer; an extra random draw has no recorded
answer and is a mismatch.
"""

from __future__ import annotations

import asyncio
import copy
import ctypes
import datetime as dt
import gc
import os
import random
import sys
import time
import uuid
from collections.abc import Callable
from typing import Any

from ..compare import register_view
from ..context import Frame, Mode, bypass, effect_frame
from ..errors import EffectMismatch
from ..snapshot import register_snapshot
from .guard import check, guard_methods, is_private, mark_private
from .patching import Patcher
from .tape import EffectDiff

real_time_ns = time.time_ns
_real_sleep = time.sleep
_real_async_sleep = asyncio.sleep
_EPOCH = dt.datetime(1970, 1, 1, tzinfo=dt.UTC)

APP = "app"
app_packages: set[str] = set()


def _origin(depth: int = 2) -> str:
    """Who is reading: application code, or which library."""
    name = str(sys._getframe(depth).f_globals.get("__name__", "")).partition(".")[0]
    return APP if name in app_packages else name


# -- clock -------------------------------------------------------------------------


def _wall_ns(frame: Frame, origin: str) -> int:
    if frame.mode is Mode.RECORD:
        assert frame.tape is not None
        now = real_time_ns()
        frame.tape.keep("clock", origin, "time", None, now)
        return now
    replay = frame.replay
    assert replay is not None
    entry = replay.next_ambient("clock", origin) or replay.last_ambient("clock", origin)
    base = entry.value if entry is not None else replay.tape.started_ns
    return int(base) + replay.clock_offset_ns


def _wrap_clock(real: Callable[..., Any], convert: Callable[[int], Any]) -> Callable[..., Any]:
    def clock() -> Any:
        frame = effect_frame()
        if frame is None:
            return real()
        return convert(_wall_ns(frame, _origin()))

    clock.__name__ = getattr(real, "__name__", "clock")
    return clock


def _wrap_struct(real: Callable[..., Any]) -> Callable[..., Any]:
    """`time.localtime` and friends read the clock only without an argument."""

    def convert(secs: float | None = None) -> Any:
        frame = effect_frame() if secs is None else None
        return real(secs) if frame is None else real(_wall_ns(frame, _origin()) / 1e9)

    convert.__name__ = real.__name__
    return convert


def _wrap_strftime(real: Callable[..., str]) -> Callable[..., str]:
    def strftime(fmt: str, *t: Any) -> str:
        frame = effect_frame() if not t else None
        if frame is None:
            return real(fmt, *t)
        return real(fmt, time.localtime(_wall_ns(frame, _origin()) / 1e9))

    return strftime


def _wrap_monotonic(real: Callable[[], Any], name: str) -> Callable[[], Any]:
    per_second = 1 if name.endswith("_ns") else 1e9

    def clock() -> Any:
        frame = effect_frame()
        # Event loops and pools time themselves with this clock: only replay it for the app.
        if frame is None or _origin() != APP:
            return real()
        if frame.mode is Mode.RECORD:
            assert frame.tape is not None
            value = real()
            frame.tape.keep(name, APP, name, None, value)
            return value
        replay = frame.replay
        assert replay is not None
        entry = replay.next_ambient(name, APP) or replay.last_ambient(name, APP)
        if entry is None:
            return real()
        offset = replay.clock_offset_ns
        return entry.value + (offset if per_second == 1 else offset / per_second)

    clock.__name__ = name
    return clock


def _build(cls: type[dt.datetime], ns: int, tz: dt.tzinfo | None, *, utc: bool) -> dt.datetime:
    moment = _EPOCH + dt.timedelta(microseconds=ns // 1000)
    if not utc:
        moment = moment.astimezone(tz)
    keep = None if tz is None else moment.tzinfo
    if cls is dt.datetime:
        return moment.replace(tzinfo=keep)
    return cls(
        moment.year, moment.month, moment.day, moment.hour, moment.minute, moment.second,
        moment.microsecond, keep, fold=moment.fold,
    )  # fmt: skip


def _patch_datetime() -> Callable[[], None] | None:
    """Replace `datetime.now` and `datetime.utcnow`. Returns the undo, or None if it failed.

    `datetime` is a C type, so its attributes can't be set. Its method table is a normal
    dictionary, and `PyType_Modified` is the documented call to make after changing one.
    """
    table = next((d for d in gc.get_referents(dt.datetime.__dict__) if isinstance(d, dict)), None)
    if table is None or "now" not in table or "utcnow" not in table:
        return None
    originals = {name: table[name] for name in ("now", "utcnow")}
    real_now, real_utcnow = dt.datetime.now, dt.datetime.utcnow

    def now(cls: type[dt.datetime], tz: dt.tzinfo | None = None) -> dt.datetime:
        frame = effect_frame()
        if frame is None:
            real = real_now(tz)
            return real if cls is dt.datetime else cls.fromtimestamp(real.timestamp(), tz)
        return _build(cls, _wall_ns(frame, _origin()), tz, utc=False)

    def utcnow(cls: type[dt.datetime]) -> dt.datetime:
        frame = effect_frame()
        if frame is None and cls is dt.datetime:
            return real_utcnow()
        ns = real_time_ns() if frame is None else _wall_ns(frame, _origin())
        return _build(cls, ns, None, utc=True)

    def write(entries: dict[str, Any]) -> None:
        table.update(entries)
        ctypes.pythonapi.PyType_Modified(ctypes.py_object(dt.datetime))

    write({"now": classmethod(now), "utcnow": classmethod(utcnow)})
    if getattr(dt.datetime.now, "__func__", None) is not now:
        write(originals)
        return None
    return lambda: write(originals)


def _sleep(seconds: float) -> None:
    frame = effect_frame()
    if frame is None or frame.mode is Mode.RECORD:
        _real_sleep(seconds)
    else:
        assert frame.replay is not None
        frame.replay.clock_offset_ns += int(seconds * 1e9)


async def _async_sleep(delay: float, result: Any = None) -> Any:
    frame = effect_frame()
    if frame is None or frame.mode is Mode.RECORD:
        return await _real_async_sleep(delay, result)
    assert frame.replay is not None
    frame.replay.clock_offset_ns += int(max(delay, 0) * 1e9)
    return await _real_async_sleep(0, result)


# -- random and uuid ---------------------------------------------------------------


def draw(
    name: str, args: Any, produce: Callable[[], Any], depth: int = 3, family: str = "random"
) -> Any:
    """Record or replay one random draw made with `args`."""
    frame = effect_frame()
    if frame is None:
        return produce()
    origin = _origin(depth)
    if frame.mode is Mode.RECORD:
        assert frame.tape is not None
        with bypass():  # one draw may make others
            value = produce()
        frame.tape.keep(family, origin, name, args, value)
        return value
    replay = frame.replay
    assert replay is not None
    entry = replay.next_ambient(family, origin)
    if entry is None or entry.name != name or entry.args != args:
        kind = "extra" if entry is None else "different"
        expected = f"random draw {entry.name}" if entry is not None else None
        replay.fail(EffectDiff(kind, f"random draw {name}", expected))
        raise EffectMismatch(name)
    return entry.value


_PLAIN_DRAWS = (
    "random", "uniform", "randint", "randrange", "getrandbits", "randbytes", "triangular",
    "betavariate", "expovariate", "gammavariate", "gauss", "lognormvariate", "normalvariate",
    "vonmisesvariate", "paretovariate", "weibullvariate", "binomialvariate",
)  # fmt: skip


def _patch_random(patcher: Patcher) -> None:
    def plain(name: str, real: Callable[..., Any]) -> Callable[..., Any]:
        def wrapper(*args: Any, **kwargs: Any) -> Any:
            if effect_frame() is None:
                return real(*args, **kwargs)
            key = (args, tuple(sorted(kwargs.items())))
            return draw(name, key, lambda: real(*args, **kwargs))

        wrapper.__name__ = name
        return wrapper

    for name in _PLAIN_DRAWS:
        real = getattr(random, name)
        wrapper = plain(name, real)
        patcher.set(random, name, wrapper)
        patcher.rebind(real, wrapper)

    # These return elements of their argument, so the tape holds positions instead:
    # the shadow run must get elements of its own copy.
    choice, choices = random.choice, random.choices
    sample, shuffle = random.sample, random.shuffle

    def choice_(seq: Any) -> Any:
        if effect_frame() is None:
            return choice(seq)
        return seq[draw("choice", len(seq), lambda: choice(range(len(seq))))]

    def choices_(
        population: Any, weights: Any = None, *, cum_weights: Any = None, k: int = 1
    ) -> Any:
        if effect_frame() is None:
            return choices(population, weights, cum_weights=cum_weights, k=k)
        key = (len(population), tuple(weights or ()), tuple(cum_weights or ()), k)
        positions = range(len(population))
        picked = draw(
            "choices", key, lambda: choices(positions, weights, cum_weights=cum_weights, k=k)
        )
        return [population[i] for i in picked]

    def sample_(population: Any, k: int, *, counts: Any = None) -> Any:
        if effect_frame() is None or counts is not None:
            return sample(population, k, counts=counts)
        picked = draw("sample", (len(population), k), lambda: sample(range(len(population)), k))
        return [population[i] for i in picked]

    def shuffle_(x: Any) -> None:
        if effect_frame() is None:
            return shuffle(x)

        def permute() -> list[int]:
            order = list(range(len(x)))
            shuffle(order)
            return order

        x[:] = [x[i] for i in draw("shuffle", len(x), permute)]
        return None

    def denied(name: str) -> Callable[..., Any]:
        real = getattr(random, name)

        def wrapper(*args: Any, **kwargs: Any) -> Any:
            check(f"random.{name}")
            return real(*args, **kwargs)

        return wrapper

    for name, wrapper in (
        ("choice", choice_), ("choices", choices_), ("sample", sample_),
        ("shuffle", shuffle_), ("seed", denied("seed")), ("setstate", denied("setstate")),
    ):  # fmt: skip
        patcher.rebind(getattr(random, name), wrapper)
        patcher.set(random, name, wrapper)

    # uuid4, secrets and SystemRandom all end up here.
    urandom = os.urandom

    def urandom_(size: int, /) -> bytes:
        if effect_frame() is None:
            return urandom(size)
        value: bytes = draw("urandom", size, lambda: urandom(size))
        return value

    patcher.set(os, "urandom", urandom_)
    patcher.rebind(urandom, urandom_)
    if hasattr(random, "_urandom"):
        patcher.set(random, "_urandom", urandom_)

    uuid1 = uuid.uuid1

    def uuid1_(node: int | None = None, clock_seq: int | None = None) -> uuid.UUID:
        if effect_frame() is None:
            return uuid1(node, clock_seq)
        value: uuid.UUID = draw("uuid1", (node, clock_seq), lambda: uuid1(node, clock_seq))
        return value

    patcher.set(uuid, "uuid1", uuid1_)
    patcher.rebind(uuid1, uuid1_)


_COPY = "_probation_copy"


def _copy_generator(generator: random.Random) -> random.Random:
    if isinstance(generator, random.SystemRandom):
        return generator  # has no state; its draws come from os.urandom
    twin = copy.copy(generator)
    twin.__dict__[_COPY] = True
    return twin


def _patch_generators(patcher: Patcher) -> None:
    """`random.Random` objects shared between calls. A shadow run must not advance them.

    The other methods of a generator are built on these two. One made during the call, or
    copied for the shadow run, is used directly: it gives both versions the same numbers.
    """
    mark_private(patcher, random.Random)
    register_snapshot(random.Random, _copy_generator)
    register_view(
        random.Random,
        lambda r: "SystemRandom" if isinstance(r, random.SystemRandom) else r.getstate(),
    )

    def shared(name: str) -> None:
        real = getattr(random.Random, name)

        def method(self: random.Random, *args: Any) -> Any:
            frame = effect_frame()
            if frame is None or is_private(self, frame) or _COPY in self.__dict__:
                return real(self, *args)
            family = f"random generator {id(self)}"
            return draw(name, args, lambda: real(self, *args), family=family)

        method.__name__ = name
        patcher.set(random.Random, name, method)

    shared("random")
    shared("getrandbits")
    for name in ("seed", "setstate", "gauss"):  # these change its state
        real = getattr(random.Random, name)

        def method(
            self: random.Random, *args: Any, _real: Any = real, _name: str = name, **kwargs: Any
        ) -> Any:
            frame = effect_frame()
            if (
                frame is not None
                and frame.mode is Mode.REPLAY
                and not is_private(self, frame)
                and _COPY not in self.__dict__
            ):
                check(f"{_name} on a shared random generator")
            return _real(self, *args, **kwargs)

        patcher.set(random.Random, name, method)


def install(patcher: Patcher) -> Callable[[], None] | None:
    """Patch clocks, sleep and random. Returns the undo for `datetime`, None if unsupported."""
    undo = _patch_datetime()
    wrappers: list[tuple[str, Callable[..., Any]]] = [
        ("time", _wrap_clock(time.time, lambda ns: ns / 1e9)),
        ("time_ns", _wrap_clock(time.time_ns, lambda ns: ns)),
        ("localtime", _wrap_struct(time.localtime)),
        ("gmtime", _wrap_struct(time.gmtime)),
        ("ctime", _wrap_struct(time.ctime)),
        ("strftime", _wrap_strftime(time.strftime)),
        ("sleep", _sleep),
    ]
    for name in ("monotonic", "monotonic_ns", "perf_counter", "perf_counter_ns"):
        wrappers.append((name, _wrap_monotonic(getattr(time, name), name)))
    for name, wrapper in wrappers:
        patcher.rebind(getattr(time, name), wrapper)
        patcher.set(time, name, wrapper)
    patcher.rebind(asyncio.sleep, _async_sleep)
    patcher.set(asyncio, "sleep", _async_sleep)
    _patch_random(patcher)
    _patch_generators(patcher)
    if hasattr(time, "tzset"):
        guard_methods(patcher, time, "time", ("tzset",))
    return undo
