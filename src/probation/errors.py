"""Exceptions.

`ShadowAbort` and its subclasses derive from `BaseException` on purpose: they stop
a shadow run, and the code under test must not be able to swallow them with
`except Exception`.
"""

from __future__ import annotations


class ProbationError(Exception):
    """Something `probation` was asked to do is not possible."""


class Unsupported(ProbationError):
    """A changed function can't go on probation; the message says why."""


class StoreUnavailable(ProbationError):
    """The shared state can't be read or written right now."""


class SnapshotError(ProbationError):
    """A value can't be copied faithfully."""


class Incomparable(ProbationError):
    """Two values can't be compared, so nothing can be concluded from them."""


class ShadowAbort(BaseException):
    """Base for exceptions that stop a shadow run."""


class UncontrolledEffect(ShadowAbort):
    """Shadow code tried to do something no adapter controls."""


class EffectMismatch(ShadowAbort):
    """Shadow code made an external call the served version did not make."""


class ShadowTimeout(ShadowAbort):
    """Shadow code ran past its deadline."""
