"""A payment and exchange-rate provider that remembers every request it receives.

It is a real HTTP server on its own port, so a request that reaches it has really left
the application. Answers depend only on the request, never on the time.
"""

from __future__ import annotations

import hashlib
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from urllib.parse import parse_qs, urlsplit


def _digest(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


class Provider(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, port: int = 0) -> None:
        super().__init__(("127.0.0.1", port), _Handler)
        self.url = f"http://127.0.0.1:{self.server_port}"
        self.log: list[dict[str, Any]] = []
        self.hiccups: set[str] = set()

    def start(self) -> Provider:
        threading.Thread(target=self.serve_forever, args=(0.05,), daemon=True).start()
        return self

    def charges(self) -> list[dict[str, Any]]:
        """Charges that went through."""
        return [r for r in self.log if r["path"] == "/charges" and r["status"] == 200]


class _Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    disable_nagle_algorithm = True
    server: Provider

    def do_POST(self) -> None:
        length = int(self.headers.get("content-length", 0))
        body = json.loads(self.rfile.read(length) or b"{}")
        key = self.headers.get("idempotency-key", "")
        if body.get("card") == "tok_declined":
            status, answer = 402, {"reason": "insufficient funds"}
        elif body.get("card") == "tok_flaky" and key not in self.server.hiccups:
            self.server.hiccups.add(key)
            status, answer = 503, {"reason": "try again"}
        else:
            answer = {"id": "ch_" + _digest(key + str(body.get("amount")))[:12]}
            status = 200
        self._answer(status, answer, key=key, body=body)

    def do_GET(self) -> None:
        parts = urlsplit(self.path)
        day = parse_qs(parts.query).get("day", [""])[0]
        number = int(_digest(parts.path + day)[:8], 16)
        self._answer(200, {"rate": f"{0.5 + number % 1_000_000 / 10_000:.4f}"}, day=day)

    def _answer(self, status: int, answer: dict[str, Any], **details: Any) -> None:
        path = urlsplit(self.path).path
        self.server.log.append({"method": self.command, "path": path, "status": status, **details})
        reply = json.dumps(answer).encode()
        self.send_response(status)
        self.send_header("content-type", "application/json")
        self.send_header("content-length", str(len(reply)))
        self.end_headers()
        self.wfile.write(reply)

    def log_message(self, *args: Any) -> None:
        pass
