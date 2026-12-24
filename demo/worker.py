"""One worker of the shop. It handles made-up orders until it is stopped."""

import random
import sys

import httpx
import shop

import probation

# By default, 1 call in 10 is compared, and the canary takes four steps of at least a minute.
# A demo can't wait that long. The evidence it takes to leave shadow is the default.
policy = probation.Policy(
    sample_rate=1.0,
    shadow_budget=1.0,
    canary_steps=(0.1, 0.5),
    canary_calls=100,
    canary_seconds=1.0,
)
probation.install("bundle.json", policy=policy)

provider, worker = sys.argv[1], int(sys.argv[2])
rng = random.Random(worker)
order = worker * 1_000_000
with httpx.Client(base_url=provider) as client:
    while True:
        order += 1
        lines = [
            {"price": rng.randrange(50, 9000), "quantity": rng.choice([1, 1, 1, 2, 3])}
            for _ in range(rng.randint(1, 5))
        ]
        total = shop.subtotal(lines)
        shop.split_bill(total, rng.randint(1, 4))
        shop.charge(client, order, total)
        shop.receipt(order, lines, total)
