"""The few git commands we need."""

from __future__ import annotations

import re
import subprocess
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path

from .errors import ProbationError

# Commit trailers and author names used by coding agents. Markers only: the style of
# the code says nothing reliable about who wrote it.
_AI_NAMES = (
    r"claude|copilot|cursor|codex|devin|gemini|aider|windsurf|amazon q|jules|openai|anthropic"
)
_AI_TRAILER = re.compile(
    rf"^(co-authored-by|generated-by|assisted-by|made-with):.*\b({_AI_NAMES})\b",
    re.IGNORECASE | re.MULTILINE,
)
_AI_AUTHOR = re.compile(rf"\b({_AI_NAMES})\b|\[bot\]", re.IGNORECASE)


@dataclass(frozen=True, slots=True)
class Commit:
    sha: str
    author: str
    message: str

    @property
    def by_ai(self) -> bool:
        return bool(_AI_AUTHOR.search(self.author) or _AI_TRAILER.search(self.message))


class Repo:
    def __init__(self, path: str | Path = ".") -> None:
        self.path = Path(path)
        self.root = Path(self._git("rev-parse", "--show-toplevel").strip())

    def _git(self, *args: str, data: bytes | None = None) -> str:
        return self._raw(*args, data=data).decode("utf-8", "replace")

    def _raw(self, *args: str, data: bytes | None = None) -> bytes:
        where = getattr(self, "root", self.path)
        try:
            done = subprocess.run(["git", *args], cwd=where, input=data, capture_output=True)
        except FileNotFoundError:
            raise ProbationError("git is not installed") from None
        if done.returncode:
            message = done.stderr.decode("utf-8", "replace").strip()
            raise ProbationError(f"git {args[0]} failed: {message}")
        return done.stdout

    def commit(self, name: str) -> str:
        try:
            return self._git("rev-parse", "--verify", f"{name}^{{commit}}").strip()
        except ProbationError:
            raise ProbationError(f"there is no commit {name} in this repository") from None

    def merge_base(self, base: str, head: str) -> str:
        ours = self.commit(base)
        try:
            return self._git("merge-base", ours, head).strip()
        except ProbationError:
            raise ProbationError(
                f"{base} and {head} have no commit in common; "
                "if this clone is shallow, fetch the whole history"
            ) from None

    def python_files(self, commit: str) -> list[str]:
        listing = self._git("ls-tree", "-r", "-z", "--name-only", commit)
        return [name for name in listing.split("\0") if name.endswith(".py")]

    def read(self, commit: str, paths: Iterable[str]) -> dict[str, bytes]:
        """File contents at a commit, fetched in one process."""
        paths = list(paths)
        request = "".join(f"{commit}:{p}\n" for p in paths).encode()
        out = self._raw("cat-file", "--batch", data=request)
        contents: dict[str, bytes] = {}
        position = 0
        for path in paths:
            end = out.index(b"\n", position)
            header = out[position:end].split()
            position = end + 1
            if len(header) == 3 and header[1] == b"blob":
                size = int(header[2])
                contents[path] = out[position : position + size]
                position += size + 1
        return contents

    def commits(self, base: str, head: str, path: str) -> list[Commit]:
        """Commits after `base` that touched `path`."""
        log = self._git("log", "--format=%H%x00%an <%ae>%x00%B%x01", f"{base}..{head}", "--", path)
        found = []
        for record in log.split("\x01"):
            fields = record.strip("\n").split("\0")
            if len(fields) == 3:
                found.append(Commit(*fields))
        return found

    def last_commits(self, base: str, head: str, path: str, first: int, last: int) -> set[str]:
        """Commits after `base` that last touched these lines of `path`."""
        blame = self._git(
            "blame", "--porcelain", f"-L{first},{last}", f"{base}..{head}", "--", path
        )
        lines = re.findall(r"^([0-9a-f]{40}) \d+ \d+", blame, re.MULTILINE)
        old = set(
            re.findall(r"^([0-9a-f]{40}) .*\n(?:(?!\t).*\n)*?boundary\n", blame, re.MULTILINE)
        )
        return set(lines) - old
