"""Keep each client of a FastAPI or Starlette application on one version.

    app.add_middleware(ProbationMiddleware, key=lambda r: r.cookies.get("user_id"))

Without this, a canary is a coin toss per call, and one user may see both versions.
"""

from __future__ import annotations

import logging
from collections.abc import Callable

from starlette.requests import HTTPConnection
from starlette.types import ASGIApp, Receive, Scope, Send

from ..context import sticky

log = logging.getLogger("probation")


def client_key(connection: HTTPConnection) -> str | None:
    """The caller's credentials if there are any, else the address it connects from.

    Behind a proxy every caller has the same address, so pass your own `key` there.
    """
    who = connection.headers.get("authorization")
    return who or (connection.client.host if connection.client else None)


class ProbationMiddleware:
    """Routes all calls made for one client the same way."""

    def __init__(
        self, app: ASGIApp, key: Callable[[HTTPConnection], str | None] = client_key
    ) -> None:
        self.app = app
        self.key = key
        self.complained = False

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] in ("http", "websocket"):
            key = self._key(scope)
            if key is not None:
                with sticky(str(key)):
                    await self.app(scope, receive, send)
                return
        await self.app(scope, receive, send)

    def _key(self, scope: Scope) -> str | None:
        try:
            return self.key(HTTPConnection(scope))
        except Exception:
            if not self.complained:
                self.complained = True
                log.exception("probation: the sticky key function failed; routing by chance")
            return None
