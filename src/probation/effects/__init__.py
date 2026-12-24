"""Effect control: record what the served version does, replay it to the other one."""

from __future__ import annotations

import sys
from collections.abc import Callable

from . import ambient, guard
from .patching import Patcher

_patcher: Patcher | None = None
_undo_clock: Callable[[], None] | None = None
installed: set[str] = set()


def install(packages: set[str]) -> set[str]:
    """Install every adapter that applies. Returns the names of those in place.

    Library adapters are installed only for libraries already imported, because the
    application's own imports have run by the time `probation.install` is called.
    """
    global _patcher, _undo_clock
    ambient.app_packages.update(packages)
    if _patcher is None:
        _patcher = Patcher()
        guard.install(_patcher)
        _undo_clock = ambient.install(_patcher)
        installed.update({"time", "random", "uuid"})
        if _undo_clock is not None:
            installed.add("datetime")
        if "httpx" in sys.modules:
            from . import http

            http.install(_patcher)
            installed.add("httpx")
        if "psycopg" in sys.modules:
            from . import postgres

            postgres.install(_patcher)
            installed.add("psycopg")
        if "starlette" in sys.modules:
            from . import request

            request.install()
            installed.add("starlette")
    _patcher.rebind_modules(frozenset(ambient.app_packages))
    return installed


def uninstall() -> None:
    global _patcher, _undo_clock
    if _patcher is None:
        return
    guard.uninstall()
    if _undo_clock is not None:
        _undo_clock()
    _patcher.undo()
    _patcher = _undo_clock = None
    installed.clear()
    ambient.app_packages.clear()
