"""Customers, invoices and requests from a fixed seed.

The shapes are meant to look like production: a few large customers, prices that end
in .99, some declined cards, invoices from the last hundred days in five time zones.
What makes a bug visible is often rare here, as it is in real life. No customer uses
yen, no rate is above 30% and no invoice has a negative amount: see `unseen_currency`
and `speculative_branch` in `scenarios.py`.
"""

from __future__ import annotations

import random
from collections.abc import Iterator
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

ZONES = {"Europe/Berlin": 40, "America/New_York": 25, "Asia/Kolkata": 20,
         "Pacific/Auckland": 10, "UTC": 5}  # fmt: skip
CURRENCIES = {"EUR": 50, "USD": 30, "INR": 20}
TAXES = {"19": 40, "7.5": 20, "18": 20, "15": 10, "0": 10}
DISCOUNTS = {None: 60, "10": 20, "12.5": 15, "0": 5}
CARDS = {"tok_ok": 96, "tok_declined": 3, "tok_flaky": 1}
KINDS = {"list": 30, "invoice": 15, "due": 15, "month": 10, "summary": 10, "pay": 8,
         "convert": 6, "split": 4, "reconcile": 2}  # fmt: skip

HISTORY_DAYS = 100
USERS = 2000


@dataclass
class Customer:
    id: int
    zone: str
    currency: str
    tax: str
    discount: str | None


@dataclass
class World:
    """What the generator knows about the database, so that requests make sense."""

    customers: list[Customer]
    invoices: list[tuple[int, int]]  # (invoice id, customer id)
    counts: dict[int, int]
    unpaid: list[tuple[int, int]] = field(default_factory=list)


@dataclass(frozen=True)
class Call:
    kind: str
    method: str
    path: str
    user: str
    params: dict[str, Any] | None = None
    json: Any = None


def pick(rng: random.Random, weights: dict[Any, int]) -> Any:
    return rng.choices(list(weights), list(weights.values()))[0]


def price(rng: random.Random) -> Decimal:
    whole = int(rng.lognormvariate(3.2, 1))
    cents = rng.choice([99, 95, 50, 0]) if rng.random() < 0.5 else rng.randrange(100)
    return Decimal(whole * 100 + cents) / 100


def seed_database(conn: Any, seed: int, now: datetime | None = None, customers: int = 300) -> World:
    """Fill the empty tables of `eval/service/schema.sql`."""
    rng = random.Random(f"world {seed}")
    now = now or datetime.now(UTC)
    world = World([], [], {})
    with conn.cursor() as cur:
        for i in range(1, customers + 1):
            one = Customer(i, pick(rng, ZONES), pick(rng, CURRENCIES), pick(rng, TAXES),
                           pick(rng, DISCOUNTS))  # fmt: skip
            world.customers.append(one)
            world.counts[i] = min(int(rng.paretovariate(1.2) * 4), 90)
        with cur.copy(
            "COPY customers (name, zone, currency, tax_percent, discount_percent) FROM STDIN"
        ) as copy:
            for c in world.customers:
                copy.write_row((f"Customer {c.id}", c.zone, c.currency, c.tax, c.discount))
        rows = []
        for c in world.customers:
            for _ in range(world.counts[c.id]):
                issued = now - timedelta(seconds=rng.randrange(HISTORY_DAYS * 86400))
                subtotal = price(rng)
                tax = (subtotal * Decimal(c.tax) / 100).quantize(Decimal("0.01"))
                status = pick(rng, {"paid": 55, "open": 40, "void": 5})
                rows.append((c.id, issued.strftime("%Y-%m"), issued,
                             (issued + timedelta(days=30)).date(), "[]", subtotal, tax,
                             subtotal + tax, status))  # fmt: skip
        rng.shuffle(rows)
        with cur.copy(
            "COPY invoices (customer_id, period, issued_at, due_on, lines, subtotal, tax, total,"
            " status) FROM STDIN"
        ) as copy:
            for number, row in enumerate(rows, 1):
                copy.write_row(row)
                world.invoices.append((number, row[0]))
    conn.commit()
    return world


def calls(
    world: World, seed: int, focus: tuple[str, ...] = (), extreme: bool = False,
    now: datetime | None = None,
) -> Iterator[Call]:  # fmt: skip
    """Requests forever. With `focus`, nine in ten are of those kinds.

    `extreme` adds values that production rarely sees: zero, huge and odd amounts,
    single-page sizes, empty lists. Only the mutation oracle uses it.
    """
    rng = random.Random(f"calls {seed} {extreme}")
    maker = _Maker(world, rng, extreme, now or datetime.now(UTC))
    while True:
        focused = focus and rng.random() < 0.9
        kind = rng.choice(focus) if focused else pick(rng, KINDS)
        yield getattr(maker, kind)(f"user-{rng.randrange(USERS)}")


class _Maker:
    def __init__(self, world: World, rng: random.Random, extreme: bool, now: datetime) -> None:
        self.world, self.rng, self.extreme, self.now = world, rng, extreme, now

    def odd(self, chance: float = 0.15) -> bool:
        return self.extreme and self.rng.random() < chance

    def customer(self) -> Customer:
        return self.rng.choice(self.world.customers)

    def items(self) -> list[dict[str, Any]]:
        if self.odd(0.05):
            return []
        names = ["seat", "storage", "support", "setup", "traffic", "backup"]
        return [
            {
                "name": self.rng.choice(names),
                "price": "0.01" if self.odd() else str(price(self.rng)),
                "quantity": 0 if self.odd(0.05) else self.rng.randint(1, 5),
            }
            for _ in range(self.rng.randint(1, 6))
        ]

    def invoice(self, user: str) -> Call:
        customer = self.customer()
        number = len(self.world.invoices) + 1
        self.world.invoices.append((number, customer.id))
        self.world.unpaid.append((number, customer.id))
        return Call("invoice", "POST", f"/customers/{customer.id}/invoices", user,
                    json=self.items())  # fmt: skip

    def list(self, user: str) -> Call:
        customer = self.customer()
        size = self.rng.choice([1, 2, 5]) if self.odd() else pick(self.rng, {20: 80, 10: 15, 50: 5})
        params = {"page": pick(self.rng, {1: 70, 2: 20, 3: 10}), "size": size}
        if params["page"] == 1 and self.rng.random() < 0.5:
            params = {}
        return Call("list", "GET", f"/customers/{customer.id}/invoices", user, params)

    def month(self, user: str) -> Call:
        customer = self.customer()
        then = self.now - timedelta(days=self.rng.randrange(HISTORY_DAYS))
        return Call("month", "GET", f"/customers/{customer.id}/months/{then:%Y-%m}", user)

    def due(self, user: str) -> Call:
        number = self.rng.choice(self.world.invoices)[0]
        if self.odd(0.03):
            number = 10**8
        return Call("due", "GET", f"/invoices/{number}/due", user)

    def pay(self, user: str) -> Call:
        if not self.world.unpaid or self.rng.random() < 0.5:
            return self.invoice(user)
        number, customer = self.world.unpaid.pop(self.rng.randrange(len(self.world.unpaid)))
        return Call("pay", "POST", f"/customers/{customer}/invoices/{number}/pay", user,
                    json={"card": pick(self.rng, CARDS)})  # fmt: skip

    def summary(self, user: str) -> Call:
        chosen = self.rng.sample(self.world.customers, self.rng.randint(1, 8))
        return Call("summary", "GET", "/summary", user, {"customer": [c.id for c in chosen]})

    def split(self, user: str) -> Call:
        total = price(self.rng) * self.rng.randint(1, 40)
        if self.odd():
            total = self.rng.choice([Decimal("0.00"), Decimal("0.01"), Decimal("99999.99")])
        params = {
            "total": str(total),
            "parts": pick(self.rng, {3: 30, 6: 20, 12: 30, 2: 10, 1: 10}),
        }
        return Call("split", "GET", "/split", user, params)

    def reconcile(self, user: str) -> Call:
        numbers = self.rng.sample(range(10**6), self.rng.randint(0 if self.extreme else 50, 300))
        invoices, payments = [], []
        for number in numbers:
            total = price(self.rng)
            invoices.append({"id": number, "total": str(total)})
            kind = pick(self.rng, {"full": 70, "short": 10, "twice": 5, "none": 15})
            half = (total / 2).quantize(Decimal("0.01"))
            paid = {"full": [total], "short": [half], "twice": [half, total - half], "none": []}
            payments += [{"invoice_id": number, "amount": str(a)} for a in paid[kind]]
        self.rng.shuffle(payments)
        return Call("reconcile", "POST", "/reconcile", user,
                    json={"invoices": invoices, "payments": payments})  # fmt: skip

    def convert(self, user: str) -> Call:
        day = self.now.date() - timedelta(days=self.rng.randrange(90))
        params = {
            "amount": str(price(self.rng)),
            "day": day.isoformat(),
            "currency": pick(self.rng, {"USD": 40, "EUR": 30, "INR": 20, "GBP": 10}),
        }
        return Call("convert", "GET", "/convert", user, params)
