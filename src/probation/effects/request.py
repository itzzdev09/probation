"""Starlette adapter, for endpoints that take the `Request` itself.

A shadow run gets its own `Request` with a copy of the scope, `request.state` and
`app.state`. Reading the body is an external read: the served version's messages are
recorded, and the shadow run gets the same ones.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable, MutableMapping
from typing import Any

from starlette.applications import Starlette
from starlette.datastructures import State
from starlette.requests import HTTPConnection, Request
from starlette.responses import Response

from ..compare import register_view
from ..context import Mode, bypass, effect_frame
from ..errors import SnapshotError, UncontrolledEffect
from ..live import namespaces
from ..snapshot import register_snapshot, snapshot

type Message = MutableMapping[str, Any]

_LABEL = "request body"
_FRAMEWORK = frozenset({"router", "route", "endpoint", "extensions"})  # shared, never compared


class _Receive:
    """The request's message stream, recorded for one version and replayed to the other."""

    def __init__(self, real: Callable[[], Awaitable[Message]] | None) -> None:
        self.real = real  # None in a shadow run

    async def __call__(self) -> Message:
        frame = effect_frame()
        if frame is not None and frame.replay is not None:
            answer = frame.replay.take("request", _LABEL, None, write=False).response
            return dict(answer)
        if self.real is None:
            raise UncontrolledEffect("a copied request was read outside its shadow run")
        if frame is None or frame.mode is not Mode.RECORD or frame.tape is None:
            return await self.real()
        entry = frame.tape.begin("request", _LABEL, None, write=False)
        with bypass():
            message = await self.real()
        entry.response, entry.done = dict(message), True
        return message


async def _refuse(message: Message) -> None:
    raise UncontrolledEffect("a shadow run tried to send a response")


def _copy_request(request: Request) -> Request:
    if not isinstance(request._receive, _Receive):
        request._receive = _Receive(request._receive)
    twin = object.__new__(type(request))
    for name, value in vars(request).items():
        if name in ("scope", "_receive", "_send"):
            continue
        # What the request has cached so far, such as a body that FastAPI already read.
        twin.__dict__[name] = snapshot(value)
    twin.scope = {
        name: value if name in _FRAMEWORK else snapshot(value)
        for name, value in request.scope.items()
        if not name.startswith("fastapi")  # its bookkeeping for this one request
    }
    if "_state" in vars(request) and "state" in twin.scope:
        twin._state = type(request._state)(twin.scope["state"])  # the two are one object
    twin._receive, twin._send = _Receive(None), _refuse
    return twin


def _copy_connection(connection: HTTPConnection) -> Any:
    raise SnapshotError(f"a {type(connection).__name__} can't be copied")


def _copy_app(app: Starlette) -> Starlette:
    """The same routes, but an `app.state` of its own."""
    twin = object.__new__(type(app))
    twin.__dict__.update(vars(app))
    twin.state = snapshot(app.state)
    return twin


def _view_request(request: HTTPConnection) -> Any:
    return {
        name: value
        for name, value in request.scope.items()
        if name not in _FRAMEWORK and not name.startswith(("fastapi", "starlette"))
    }


def _view_response(response: Response) -> Any:
    seen = {k: v for k, v in vars(response).items() if k not in ("raw_headers", "_headers")}
    return seen | {"headers": sorted(response.raw_headers)}  # their order means nothing


def install() -> None:
    register_snapshot(HTTPConnection, _copy_connection)
    register_snapshot(Request, _copy_request)
    register_snapshot(Starlette, _copy_app)
    register_snapshot(State, lambda s: type(s)(snapshot(s._state)))
    namespaces[State] = lambda s: s._state
    namespaces[Starlette] = lambda a: {"state": a.state}
    register_view(HTTPConnection, _view_request)
    register_view(Starlette, lambda a: ("app", a.state._state))
    register_view(State, lambda s: s._state)
    register_view(Response, _view_response)
