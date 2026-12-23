"""Reversible monkeypatching, kept in one place so it can all be undone."""

from __future__ import annotations

import sys
from typing import Any


class Patcher:
    def __init__(self) -> None:
        self._undo: list[tuple[Any, str, Any, bool]] = []
        self._renamed: list[tuple[Any, Any]] = []

    def set(self, owner: Any, name: str, value: Any) -> Any:
        """Replace `owner.name` and return the original."""
        own = name in vars(owner)
        original = vars(owner)[name] if own else getattr(owner, name)
        self._undo.append((owner, name, original, own))
        setattr(owner, name, value)
        return original

    def rebind(self, original: Any, replacement: Any) -> None:
        """Remember a function that application modules may have imported by name."""
        self._renamed.append((original, replacement))

    def rebind_modules(self, packages: frozenset[str]) -> None:
        """Point `from time import time` style names in application modules at the patches."""
        for name, module in list(sys.modules.items()):
            if module is None or name.partition(".")[0] not in packages:
                continue
            for key, value in list(vars(module).items()):
                for original, replacement in self._renamed:
                    if value is original or _same_method(value, original):
                        self.set(module, key, replacement)

    def undo(self) -> None:
        for owner, name, original, own in reversed(self._undo):
            if own:
                setattr(owner, name, original)
            else:
                delattr(owner, name)
        self._undo.clear()
        self._renamed.clear()


def _same_method(a: Any, b: Any) -> bool:
    owner = getattr(b, "__self__", None)
    return (
        owner is not None
        and getattr(a, "__self__", None) is owner
        and getattr(a, "__name__", None) == getattr(b, "__name__", "")
        and callable(a)
        and type(a) is type(b)
        and not isinstance(owner, type(sys))
    )
