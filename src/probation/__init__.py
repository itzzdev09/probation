"""A trial period for AI-written code changes."""

from .api import current, install, start, stop, trial
from .context import sticky
from .errors import ProbationError, Unsupported
from .policy import Policy
from .store import SQLiteStore, StateStore

__version__ = "0.1.0"

__all__ = [
    "Policy",
    "ProbationError",
    "SQLiteStore",
    "StateStore",
    "Unsupported",
    "current",
    "install",
    "start",
    "sticky",
    "stop",
    "trial",
]
