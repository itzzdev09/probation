"""Real worker processes: uvicorn on real ports, sharing one probation store."""

from __future__ import annotations

import contextlib
import http.client
import json
import os
import socket
import subprocess
import sys
import tempfile
import time
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import urlencode

from .harness import SERVICE, cli, commit_versions, private_schema


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


class Client:
    """One keep-alive connection to one worker."""

    def __init__(self, port: int) -> None:
        self.connection = http.client.HTTPConnection("127.0.0.1", port, timeout=30)

    def ask(self, method: str, path: str, params: Any = None, body: Any = None, user: str = "u"
            ) -> tuple[int, Any]:  # fmt: skip
        query = f"?{urlencode(params, doseq=True)}" if params else ""
        content = None if body is None else json.dumps(body)
        headers = {"x-user": user, "content-type": "application/json"}
        self.connection.request(method, path + query, content, headers)
        response = self.connection.getresponse()
        raw = response.read()
        return response.status, json.loads(raw) if response.status == 200 else None


@dataclass
class Service:
    root: Path
    store: Path
    ports: list[int]
    world: Any


@contextlib.contextmanager
def workers(
    before: dict[str, str], after: dict[str, str], count: int, policy: dict[str, Any],
    probation: tuple[bool, ...] | None = None,
) -> Iterator[Service]:  # fmt: skip
    """Release `after` over `before` on `count` workers. `probation` can switch it off for some."""
    import psycopg

    from .provider import Provider
    from .traffic import seed_database

    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as folder, private_schema() as url:
        root = Path(folder)
        commit_versions(root, before, after)
        cli("build", "--base", "HEAD~1", "--repo", folder, "-o", str(root / "bundle.json"))
        with psycopg.connect(url) as conn:
            conn.execute((SERVICE / "schema.sql").read_text(encoding="utf-8"))
            world = seed_database(conn, 1)
        provider = Provider().start()
        source = str(Path(__file__).parent.parent / "src")
        environment = os.environ | {
            "DATABASE_URL": url,
            "PROVIDER_URL": provider.url,
            "PROBATION_STORE": str(root / "state.db"),
            "PROBATION_POLICY": json.dumps(policy),
            "PYTHONPATH": os.pathsep.join([source, os.environ.get("PYTHONPATH", "")]),
        }
        ports, running = [free_port() for _ in range(count)], []
        try:
            for i, port in enumerate(ports):
                on = probation is None or probation[i]
                extra = {"PROBATION_BUNDLE": str(root / "bundle.json")} if on else {}
                command = [sys.executable, "-m", "uvicorn", "serve:app", "--port", str(port),
                           "--log-level", "error", "--no-access-log"]  # fmt: skip
                running.append(subprocess.Popen(command, cwd=root, env=environment | extra))
            for port in ports:
                _wait_until_up(port)
            yield Service(root, root / "state.db", ports, world)
        finally:
            for one in running:
                one.kill()
            for one in running:
                one.wait()
            provider.shutdown()


def _wait_until_up(port: int) -> None:
    end = time.monotonic() + 60
    while time.monotonic() < end:
        try:
            if Client(port).ask("GET", "/split", {"total": "1.00", "parts": 1})[0] == 200:
                return
        except OSError:
            time.sleep(0.05)
    raise TimeoutError(f"no answer on port {port}")
