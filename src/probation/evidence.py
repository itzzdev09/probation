"""How sure are we? A limit on the mismatch rate that is valid at any time.

Checking an ordinary confidence interval after every call and stopping when it looks
good is wrong far more often than the stated 5%. This one may be checked constantly.

For a candidate rate p, compare how well it explains the data with a fixed mixture of
alternatives:

    E(p) = [ 0.9 * P(data | rate 0) + 0.1 * P(data | rate ~ Beta(1, 1000)) ] / P(data | p)

If p is the true rate, E(p) is a non-negative martingale that starts at 1, so by
Ville's inequality it ever reaches 1/alpha with probability at most alpha. The upper
limit is the largest p not yet rejected.
"""

from __future__ import annotations

import functools
from math import exp, inf, lgamma, log, log1p

_POINT_WEIGHT = 0.9
_A, _B = 1.0, 1000.0


def _log_beta(a: float, b: float) -> float:
    return lgamma(a) + lgamma(b) - lgamma(a + b)


def log_evidence(calls: int, mismatches: int, rate: float) -> float:
    """log E(rate): how strongly the data speaks against this mismatch rate."""
    k, n = mismatches, calls
    spread = log(1 - _POINT_WEIGHT) + _log_beta(_A + k, _B + n - k) - _log_beta(_A, _B)
    alternative = spread
    if k == 0:
        point = log(_POINT_WEIGHT)
        alternative = point + log1p(exp(spread - point))
    if rate <= 0:
        return -inf if k == 0 else inf
    if rate >= 1:
        return inf if n > k else -inf
    return alternative - (k * log(rate) + (n - k) * log1p(-rate))


def rate_limit(calls: int, mismatches: int, confidence: float = 0.95) -> float:
    """Upper limit on the true mismatch rate, valid no matter when it is computed."""
    if calls <= 0:
        return 1.0
    threshold = -log(1 - confidence)
    low, high = mismatches / calls, 1.0
    if log_evidence(calls, mismatches, 1 - 1e-12) < threshold:
        return 1.0
    for _ in range(100):  # E(p) increases in p above the observed rate
        middle = (low + high) / 2
        if log_evidence(calls, mismatches, middle) < threshold:
            low = middle
        else:
            high = middle
    return high


@functools.cache
def calls_needed(rate: float, confidence: float = 0.95) -> int:
    """Compared calls needed to get below `rate` if none of them mismatches."""
    low, high = 0, 1
    while rate_limit(high, 0, confidence) > rate:
        low, high = high, high * 2
    while high - low > 1:
        middle = (low + high) // 2
        if rate_limit(middle, 0, confidence) > rate:
            low = middle
        else:
            high = middle
    return high


class RateAlarm:
    """Raises the alarm when an event is credibly more frequent than `allowed`.

    A betting test: each event multiplies the evidence by `win`, each non-event by
    `lose`, chosen so that the product can't grow on average while the true rate is at
    most `allowed`. It fires with probability at most `alpha` if nothing is wrong.
    """

    def __init__(self, allowed: float, suspected: float, alpha: float = 0.01) -> None:
        self.win = log(suspected / allowed)
        self.lose = log((1 - suspected) / (1 - allowed))
        self.threshold = -log(alpha)
        self.log_evidence = 0.0

    def add(self, happened: bool) -> bool:
        self.log_evidence += self.win if happened else self.lose
        return self.log_evidence >= self.threshold
