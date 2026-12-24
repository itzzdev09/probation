"""An AI rewrote four functions of a shop. Watch what happens to each: python demo/demo.py

Everything here is real: a git repository, the command line, two worker processes, and a
payment provider on a local port that counts the charges it receives.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
from collections import Counter
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Thread
from typing import Any

HERE = Path(__file__).resolve().parent
charges: Counter[int] = Counter()


class Provider(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def do_POST(self) -> None:
        order = json.loads(self.rfile.read(int(self.headers["content-length"])))["order"]
        charges[order] += 1
        body = json.dumps({"id": f"ch_{order}"}).encode()
        self.send_response(201)  # Created. The new code takes anything but 200 for a hiccup.
        self.send_header("content-length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args: Any) -> None:
        pass


class Server(ThreadingHTTPServer):
    daemon_threads = True

    def handle_error(self, *args: Any) -> None:
        pass  # a worker was stopped in the middle of a request


class Demo:
    def __init__(self, root: Path) -> None:
        self.root = root
        paths = [str(HERE.parent / "src"), os.environ.get("PYTHONPATH", "")]
        self.env = os.environ | {"PYTHONPATH": os.pathsep.join(paths), "PYTHONIOENCODING": "utf-8"}

    def run(self, *command: str) -> str:
        done = subprocess.run(command, cwd=self.root, env=self.env, capture_output=True,
                              text=True, encoding="utf-8")  # fmt: skip
        if done.returncode:
            sys.exit(done.stdout + done.stderr)
        return done.stdout

    def commit(self, version: str, message: str) -> None:
        shutil.copy(HERE / version / "shop.py", self.root)
        who = ("-c", "user.name=demo", "-c", "user.email=demo@example.com")
        self.run("git", "add", "shop.py")
        self.run("git", *who, "commit", "-q", "-m", message)

    def probation(self, *args: str, show: bool = True) -> str:
        output = self.run(sys.executable, "-m", "probation", *args)
        if show:
            print(f"\n$ probation {' '.join(args)}\n{output.rstrip()}")
        return output

    def wait(self, done: Any) -> dict[str, dict[str, Any]]:
        """Until `done` is true of the status of the functions."""
        while True:
            time.sleep(0.5)
            state = json.loads(self.probation("status", "--json", show=False))
            rows = {r["functions"][0].partition(":")[2]: r for r in state["groups"]}
            if done(rows):
                return rows


def main() -> None:
    started = time.monotonic()
    provider = Server(("127.0.0.1", 0), Provider)
    Thread(target=provider.serve_forever, daemon=True).start()
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as folder:
        demo = Demo(Path(folder))
        shutil.copy(HERE / "worker.py", folder)
        demo.run("git", "init", "-q")
        demo.commit("before", "Checkout")
        demo.commit(
            "after", "Clean up the checkout\n\nCo-Authored-By: Claude <noreply@anthropic.com>"
        )
        print("$ git show")
        print(demo.run("git", "show", "--format=%s", "--unified=0", "HEAD").rstrip())
        demo.probation("plan", "--base", "HEAD~1")
        demo.probation("build", "--base", "HEAD~1", "-o", "bundle.json")

        print("\nTwo workers start. The old versions serve; the new ones run on copies.")
        address = f"http://127.0.0.1:{provider.server_port}"
        workers = [
            subprocess.Popen([sys.executable, "worker.py", address, str(n)], cwd=folder,
                             env=demo.env | {"PROBATION_STORE": "state.db"})
            for n in (1, 2)
        ]  # fmt: skip
        demo.env["PROBATION_STORE"] = "state.db"
        try:
            while not (demo.root / "state.db").exists():
                time.sleep(0.1)
            demo.wait(lambda rows: rows and rows["subtotal"]["status"] == "promoted")
            demo.probation("status")
            demo.probation("diffs")
            print("\nReceipts were meant to count items, not lines. So we approve that one.")
            clusters = json.loads(demo.run(sys.executable, "-c", _FIND))
            demo.probation("approve", clusters["shop:receipt"])
            demo.wait(lambda rows: rows["receipt"]["status"] == "promoted")
            rows = demo.wait(lambda rows: True)
            for name, row in rows.items():
                print(f"  {name:12} {row['status']}")
        finally:
            for worker in workers:
                worker.kill()
            for worker in workers:
                worker.wait()
    twice = sum(1 for n in charges.values() if n > 1)
    print(f"\nThe provider received {charges.total()} charges for {len(charges)} orders. "
          f"{twice or 'None'} of them paid twice.")  # fmt: skip
    print(f"({time.monotonic() - started:.0f} seconds)")


_FIND = """
import json, probation.store as s
print(json.dumps({c.member: c.id for c in s.SQLiteStore("state.db").clusters()}))
"""

if __name__ == "__main__":
    main()
