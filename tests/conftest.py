from __future__ import annotations

import json
import sys
import textwrap
import threading
from collections.abc import Callable, Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import pytest

import probation
from probation import Policy

FAST = {
    "sample_rate": 1.0,
    "shadow_budget": 100.0,
    "max_mismatch_rate": 0.05,  # 59 clean calls
    "canary_calls": 20,
    "canary_seconds": 0.0,
}


@pytest.fixture
def start(tmp_path: Path) -> Iterator[Callable[..., Any]]:
    """Start probation with quick settings; stops it after the test."""

    def begin(**settings: Any) -> Any:
        packages = settings.pop("packages", ())
        store = settings.pop("store", tmp_path / "state.db")
        return probation.start(store, Policy(**{**FAST, **settings}), packages=packages)

    yield begin
    probation.stop()


def group(run: Any, name: str) -> Any:
    """The group that contains the function called `name`."""
    return next(g for g in run.groups.values() for m in g.members if m.id.endswith(name))


def summaries(run: Any) -> list[str]:
    return [c.summary for c in run.store.clusters()]


class Handler(BaseHTTPRequestHandler):
    """Remembers every request, so tests can check what really happened."""

    protocol_version = "HTTP/1.1"  # connections stay open between requests

    def _answer(self) -> None:
        length = int(self.headers.get("content-length", 0))
        body = self.rfile.read(length).decode()
        seen: list[tuple[str, str, str]] = self.server.seen  # type: ignore[attr-defined]
        seen.append((self.command, self.path, body))
        reply = json.dumps({"path": self.path, "number": len(seen)}).encode()
        self.send_response(200)
        self.send_header("content-type", "application/json")
        self.send_header("content-length", str(len(reply)))
        self.end_headers()
        self.wfile.write(reply)

    do_GET = do_POST = do_PUT = _answer

    def log_message(self, *args: Any) -> None:
        pass


@pytest.fixture
def server() -> Iterator[Any]:
    one = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    one.seen = []  # type: ignore[attr-defined]
    one.url = f"http://127.0.0.1:{one.server_port}"  # type: ignore[attr-defined]
    threading.Thread(target=one.serve_forever, args=(0.01,), daemon=True).start()
    yield one
    one.shutdown()
    one.server_close()


@pytest.fixture
def client(server: Any) -> Iterator[Any]:
    httpx = pytest.importorskip("httpx")
    with httpx.Client(base_url=server.url, verify=False) as one:
        yield one


class Project:
    """A throwaway git repository with an application in it."""

    def __init__(self, root: Path) -> None:
        self.root = root
        root.mkdir()
        self.git("init", "-q", "-b", "main")

    def git(self, *args: str) -> str:
        import subprocess

        who = [
            "-c",
            "user.name=Dev",
            "-c",
            "user.email=dev@example.com",
            "-c",
            "core.autocrlf=false",
        ]
        return subprocess.run(
            ["git", *who, *args], cwd=self.root, check=True, capture_output=True, text=True
        ).stdout

    def commit(self, message: str = "change", author: str | None = None, **files: str) -> str:
        """Write files (`shop__cart` is shop/cart.py) and commit them."""
        for name, text in files.items():
            path = self.root / (name.replace("__", "/") + ".py")
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(textwrap.dedent(text).lstrip("\n"), encoding="utf-8", newline="\n")
        self.git("add", "-A")
        extra = [f"--author={author}"] if author else []
        self.git("commit", "-q", "--allow-empty", "-m", message, *extra)
        return self.git("rev-parse", "HEAD").strip()

    def plan(self, base: str = "HEAD~1", **options: Any) -> Any:
        from probation.gitio import Repo
        from probation.plan import make_plan

        return make_plan(Repo(self.root), base, **options)


@pytest.fixture
def project(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Project]:
    root = tmp_path / "repo"
    made = Project(root)
    monkeypatch.syspath_prepend(str(root))
    before = set(sys.modules)
    yield made
    for name in set(sys.modules) - before:
        file = getattr(sys.modules[name], "__file__", None) or ""
        if file.startswith(str(root)):
            del sys.modules[name]
