"""What goes wrong if an ordinary confidence limit is checked after every call?

Each simulated service has a true mismatch rate of 1%. After every compared call it asks
for a 95% upper limit on that rate. A limit below 1% is wrong, and promotion would follow
the first time that happens. The ordinary limit is the exact binomial one, which is right
95% of the time if you look once.
"""

from __future__ import annotations

import random
from concurrent.futures import ProcessPoolExecutor
from math import exp, lgamma, log, log1p

from probation.evidence import log_evidence

RATE, HORIZONS = 0.01, (300, 1000, 3000, 10_000)
PARTS, RUNS = 10, 2000  # simulated services per part; parts run in parallel


def binomial_cdf(k: int, n: int, p: float) -> float:
    total, choose = 0.0, lgamma(n + 1)
    for i in range(k, -1, -1):
        term = exp(choose - lgamma(i + 1) - lgamma(n - i + 1) + i * log(p) + (n - i) * log1p(-p))
        total += term
        if term < total * 1e-9:
            break
    return total


def first_wrong(rng: random.Random, calls: int) -> tuple[int | None, int | None]:
    """The call at which each limit first drops below the true rate."""
    n = k = 0
    ordinary = anytime = None
    while n < calls:
        gap = int(log(1 - rng.random()) / log1p(-RATE))
        end = min(n + gap, calls)  # each limit is lowest right before a mismatch
        if ordinary is None and binomial_cdf(k, end, RATE) <= 0.05:
            ordinary = end
        if anytime is None and log_evidence(end, k, RATE) >= -log(0.05):
            anytime = end
        n, k = n + gap + 1, k + 1
    return ordinary, anytime


def part(seed: int) -> list[tuple[int | None, int | None]]:
    rng = random.Random(seed)
    return [first_wrong(rng, HORIZONS[-1]) for _ in range(RUNS)]


def main() -> None:
    with ProcessPoolExecutor() as pool:
        found = [one for chunk in pool.map(part, range(PARTS)) for one in chunk]
    print(f"Services whose limit was ever wrong, out of {len(found):,} (true rate {RATE:.0%})\n")
    print("| calls | ordinary 95% limit | probation's limit |")
    print("|---|---|---|")
    for calls in HORIZONS:
        a, b = (sum(f[i] is not None and f[i] <= calls for f in found) / len(found) for i in (0, 1))
        print(f"| {calls:,} | {a:.1%} | {b:.1%} |")


if __name__ == "__main__":
    main()
