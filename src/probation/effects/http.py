"""httpx adapter. Every request, sync or async, goes through `Client.send`."""

from __future__ import annotations

import copy
import inspect
import json
import re
from typing import Any
from urllib.parse import parse_qsl

import httpx

from ..compare import register_view
from ..context import Mode, bypass, effect_frame
from ..snapshot import register_snapshot
from . import guard
from .patching import Patcher
from .tape import Entry

_READS = frozenset({"GET", "HEAD", "OPTIONS"})
# Headers that vary per request or per client without changing what is asked for.
_IGNORED = frozenset(
    {
        "accept", "accept-encoding", "connection", "content-length", "date", "host", "user-agent",
        "traceparent", "tracestate", "baggage", "x-request-id", "x-correlation-id",
    }
)  # fmt: skip


def _describe(request: httpx.Request, body: bytes) -> tuple[str, dict[str, Any]]:
    kind = request.headers.get("content-type", "").partition(";")[0]
    content: Any = body
    if kind == "application/json" and body:
        try:
            content = json.loads(body)
        except ValueError:
            pass
    elif kind == "application/x-www-form-urlencoded":
        content = parse_qsl(body.decode("utf-8", "replace"), keep_blank_values=True)
    url = request.url
    path = re.sub(r"/[^/]*\d[^/]*", "/*", url.path)  # ids are data
    detail = {
        "method": request.method,
        "url": str(url.copy_with(path=url.path or "/", query=None, fragment=None)),
        "query": sorted(parse_qsl(url.query.decode("ascii", "replace"), keep_blank_values=True)),
        "body": content,
        "headers": sorted((k, v) for k, v in request.headers.items() if k not in _IGNORED),
    }
    return f"{request.method} {url.scheme}://{url.host}{path}", detail


def _keep(entry: Entry, response: httpx.Response) -> None:
    headers = [
        (k, v)
        for k, v in response.headers.multi_items()
        if k not in ("content-encoding", "transfer-encoding", "content-length")
    ]
    entry.response = (response.status_code, headers, response.content, response.elapsed)
    entry.done = True


def _fail(entry: Entry, exc: BaseException) -> None:
    entry.error = exc
    entry.done = True


def _answer(entry: Entry, request: httpx.Request) -> httpx.Response:
    if entry.error is not None:
        raise copy.copy(entry.error).with_traceback(None)
    status, headers, content, elapsed = entry.response
    response = httpx.Response(status, headers=headers, content=content, request=request)
    response.elapsed = elapsed
    return response


class _Detached(httpx.BaseTransport, httpx.AsyncBaseTransport):
    """Transport of a copied client: it has no way to reach the network."""

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        guard.check("httpx request outside the adapter")
        raise httpx.ConnectError("shadow clients can't connect", request=request)

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        return self.handle_request(request)


def _copy_client(client: Any) -> Any:
    twin = object.__new__(type(client))
    twin.__dict__.update(client.__dict__)
    for name in ("_headers", "_cookies", "_params"):
        if name in twin.__dict__:
            twin.__dict__[name] = copy.copy(twin.__dict__[name])
    twin._transport = _Detached()
    twin._mounts = {}
    return twin


def _patch_life(patcher: Patcher, cls: Any, names: tuple[str, ...]) -> None:
    """A client made during the call may be closed. Closing a shared one hurts live calls."""

    def patch(name: str) -> None:
        real = getattr(cls, name)

        def allowed(client: Any) -> bool:
            frame = effect_frame()
            if frame is None:
                return False
            if not guard.is_private(client, frame) and not isinstance(client._transport, _Detached):
                guard.check(f"httpx client {name} on a shared client")
            return True

        def method(self: Any, *args: Any) -> Any:
            if not allowed(self):
                return real(self, *args)
            with bypass():
                return real(self, *args)

        async def async_method(self: Any, *args: Any) -> Any:
            if not allowed(self):
                return await real(self, *args)
            with bypass():
                return await real(self, *args)

        patcher.set(cls, name, async_method if inspect.iscoroutinefunction(real) else method)

    guard.mark_private(patcher, cls)
    for name in names:
        patch(name)


def install(patcher: Patcher) -> None:
    _patch_life(patcher, httpx.Client, ("__enter__", "__exit__", "close"))
    _patch_life(patcher, httpx.AsyncClient, ("__aenter__", "__aexit__", "aclose"))
    register_snapshot(httpx.Client, _copy_client)
    register_snapshot(httpx.AsyncClient, _copy_client)
    # Real calls change a client's cookies and connection state; replayed ones don't.
    register_view(httpx.Client, lambda c: ("httpx.Client", str(c.base_url)))
    register_view(httpx.AsyncClient, lambda c: ("httpx.AsyncClient", str(c.base_url)))
    register_view(
        httpx.Response, lambda r: (r.status_code, r.content, r.headers.get("content-type"))
    )
    register_view(httpx.Request, lambda r: _describe(r, r.content)[1])
    register_view(httpx.Headers, lambda h: sorted(h.multi_items()))
    register_view(httpx.URL, str)
    real_send, real_async_send = httpx.Client.send, httpx.AsyncClient.send

    def send(
        self: httpx.Client, request: httpx.Request, *, stream: bool = False, **options: Any
    ) -> httpx.Response:
        frame = effect_frame()
        if frame is None:
            return real_send(self, request, stream=stream, **options)
        if stream:
            guard.check("httpx streaming response")
            return real_send(self, request, stream=stream, **options)
        label, detail = _describe(request, request.read())
        write = request.method not in _READS
        if frame.mode is Mode.REPLAY:
            assert frame.replay is not None
            return _answer(frame.replay.take("httpx", label, detail, write=write), request)
        assert frame.tape is not None
        entry = frame.tape.begin("httpx", label, detail, write=write)
        try:
            with bypass():
                response = real_send(self, request, stream=False, **options)
        except BaseException as exc:
            _fail(entry, exc)
            raise
        _keep(entry, response)
        return response

    async def async_send(
        self: httpx.AsyncClient, request: httpx.Request, *, stream: bool = False, **options: Any
    ) -> httpx.Response:
        frame = effect_frame()
        if frame is None:
            return await real_async_send(self, request, stream=stream, **options)
        if stream:
            guard.check("httpx streaming response")
            return await real_async_send(self, request, stream=stream, **options)
        label, detail = _describe(request, await request.aread())
        write = request.method not in _READS
        if frame.mode is Mode.REPLAY:
            assert frame.replay is not None
            return _answer(frame.replay.take("httpx", label, detail, write=write), request)
        assert frame.tape is not None
        entry = frame.tape.begin("httpx", label, detail, write=write)
        try:
            with bypass():
                response = await real_async_send(self, request, stream=False, **options)
        except BaseException as exc:
            _fail(entry, exc)
            raise
        _keep(entry, response)
        return response

    patcher.set(httpx.Client, "send", send)
    patcher.set(httpx.AsyncClient, "send", async_send)
