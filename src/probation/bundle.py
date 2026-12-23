"""The file that ships with a release: old source, and hashes of what replaced it."""

from __future__ import annotations

import hashlib
import json
import os
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .errors import ProbationError
from .loader import fingerprint
from .plan import Plan

DEFAULT_BUNDLE = "probation.bundle.json"
FORMAT = 1


@dataclass(frozen=True, slots=True)
class Entry:
    old: str  # fingerprint of the old function
    new: str  # fingerprint of the new function
    source: str  # key of the old source file


@dataclass(slots=True)
class Bundle:
    base: str
    head: str
    groups: dict[str, list[str]]
    functions: dict[str, Entry]
    sources: dict[str, str]
    unsupported: dict[str, list[str]]
    allow: list[str]

    def modules(self) -> list[str]:
        return sorted({fid.partition(":")[0] for fid in self.functions})

    @classmethod
    def from_plan(cls, plan: Plan, allow: Iterable[str] = ()) -> Bundle:
        functions, sources = {}, {}
        for change in plan.on_probation:
            text = change.old_module.source
            key = hashlib.sha256(text.encode()).hexdigest()[:16]
            sources[key] = text
            functions[change.id] = Entry(fingerprint(change.old), fingerprint(change.new), key)
        unsupported = {c.id: c.reasons for c in plan.unsupported}
        return cls(
            plan.base, plan.head, plan.groups, functions, sources, unsupported, sorted(allow)
        )

    def write(self, path: str | os.PathLike[str]) -> None:
        data = {
            "format": FORMAT,
            "base": self.base,
            "head": self.head,
            "groups": self.groups,
            "functions": {
                k: {"old": e.old, "new": e.new, "source": e.source}
                for k, e in self.functions.items()
            },
            "sources": self.sources,
            "unsupported": self.unsupported,
            "allow": self.allow,
        }
        Path(path).write_text(json.dumps(data, indent=1, sort_keys=True) + "\n", encoding="utf-8")

    @classmethod
    def read(cls, path: str | os.PathLike[str]) -> Bundle:
        try:
            data: dict[str, Any] = json.loads(Path(path).read_text(encoding="utf-8"))
        except OSError as exc:
            raise ProbationError(f"can't read bundle {path}: {exc}") from exc
        except ValueError as exc:
            raise ProbationError(f"{path} is not a probation bundle: {exc}") from exc
        if data.get("format") != FORMAT:
            raise ProbationError(
                f"{path} has bundle format {data.get('format')}, expected {FORMAT}"
            )
        return cls(
            data["base"], data["head"], data["groups"],
            {k: Entry(**e) for k, e in data["functions"].items()},
            data["sources"], data["unsupported"], data["allow"],
        )  # fmt: skip

    def unfinished(self, promoted: Iterable[str]) -> dict[str, str]:
        """Old sources of functions this release hasn't promoted yet."""
        done = set(promoted)
        return {
            fid: self.sources[self.functions[fid].source]
            for gid, ids in self.groups.items()
            if gid not in done
            for fid in ids
        }
