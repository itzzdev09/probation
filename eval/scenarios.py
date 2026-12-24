"""The changes under test: AI mistakes, safe refactors and intended changes.

Each one replaces text in `eval/service`. What should happen to it was written down in
`eval/expected.json` before the first run.
"""

from __future__ import annotations

from dataclasses import dataclass
from textwrap import dedent, indent


@dataclass(frozen=True)
class Scenario:
    name: str
    kind: str  # "bug", "safe" or "intended"
    about: str
    traffic: tuple[str, ...]  # request kinds that reach the changed code
    edits: tuple[tuple[str, str, str], ...]  # (file, old text, new text)
    approve: str = ""  # pattern of the differences a reviewer would accept

    def apply(self, files: dict[str, str]) -> dict[str, str]:
        changed = dict(files)
        for path, old, new in self.edits:
            if changed[path].count(old) != 1:
                raise ValueError(f"{self.name}: the text to replace isn't in {path} once")
            changed[path] = changed[path].replace(old, new)
        return changed


def edit(path: str, old: str, new: str, depth: int = 1) -> tuple[str, str, str]:
    """Replace lines that are `depth` levels deep, whatever their indentation here."""
    before, after = (indent(dedent(text).strip(), "    " * depth) for text in (old, new))
    return f"billing/{path}.py", before, after


# fmt: off
MONEY, CUSTOMERS, INVOICES, PAYMENTS, RATES = "money", "customers", "invoices", "payments", "rates"

BUGS = [
    Scenario(
        "rounding", "bug", "round() rounds halves to even, not up", ("invoice",),
        (edit(MONEY, """
            return (amount * percent / 100).quantize(CENT, rounding=ROUND_HALF_UP)
            """, """
            return round(amount * percent / 100, 2)
            """),),
    ),
    Scenario(
        "time_zone", "bug", "the month is taken in UTC, not on the customer's calendar", ("month",),
        (edit(INVOICES, """
            local = issued_at.astimezone(ZoneInfo(zone))
            return f"{local.year}-{local.month:02d}"
            """, """
            return issued_at.strftime("%Y-%m")
            """),),
    ),
    Scenario(
        "pagination", "bug", "says there is another page when the last one is exactly full",
        ("list",),
        (edit(INVOICES, """
            return {"invoices": rows[:size], "page": page, "more": len(rows) > size}
            """, """
            has_more = len(rows) >= size
            return {"invoices": rows[:size], "page": page, "more": has_more}
            """),),
    ),
    Scenario(
        "swallowed_error", "bug", "a declined card is logged and reported as paid", ("pay",),
        (edit(PAYMENTS, """
            charge = charge_card(client, invoice_id, due, currency, card)
            """, """
            try:
                charge = charge_card(client, invoice_id, due, currency, card)
            except Exception:
                log.exception("charging invoice %s failed", invoice_id)
                charge = {"id": "unknown"}
            """),),
    ),
    Scenario(
        "mutated_input", "bug", "sorts the caller's list in place", ("invoice",),
        (edit(INVOICES, """
            subtotal = Decimal(0)
            for item in items:
                price
            """, """
            subtotal = Decimal(0)
            items.sort(key=lambda item: item["name"])
            for item in items:
                price
            """),),
    ),
    Scenario(
        "changed_default", "bug", "the grace period grows from 14 to 15 days", ("due",),
        (edit(INVOICES, """
            def late_fee(balance: Decimal, due_on: date, today: date, grace_days: int = 14) -> Decimal:
            """, """
            def late_fee(balance: Decimal, due_on: date, today: date, grace_days: int = 15) -> Decimal:
            """, depth=0),),
    ),
    Scenario(
        "charged_twice", "bug", "the retry loop doesn't stop after a success", ("pay",),
        (edit(PAYMENTS, """
            response = client.post("/charges", json=body, headers=headers)
            if response.status_code >= 500:
                response = client.post("/charges", json=body, headers=headers)
            if response
            """, """
            for _attempt in range(2):
                response = client.post("/charges", json=body, headers=headers)
                if response.status_code >= 500:
                    log.warning("payment provider failed, retrying")
            if response
            """),),
    ),
    Scenario(
        "query_per_row", "bug", "asks the database once per customer", ("summary",),
        (edit(CUSTOMERS, """
            rows = conn.execute(
                "SELECT c.id, c.name, count(i.id) AS invoices,"
                " coalesce(sum(i.total) FILTER (WHERE i.status = 'open'), 0) AS balance"
                " FROM customers c LEFT JOIN invoices i ON i.customer_id = c.id AND i.status <> 'void'"
                " WHERE c.id = ANY(%s) GROUP BY c.id, c.name ORDER BY c.id",
                (customer_ids,),
            ).fetchall()
            """, """
            rows = []
            for customer_id in sorted(customer_ids):
                customer = get_customer(conn, customer_id)
                totals = conn.execute(
                    "SELECT count(*) AS invoices,"
                    " coalesce(sum(total) FILTER (WHERE status = 'open'), 0) AS balance"
                    " FROM invoices WHERE customer_id = %s AND status <> 'void'",
                    (customer_id,),
                ).fetchone()
                rows.append({"id": customer_id, "name": customer["name"], **totals})
            """),),
    ),
    Scenario(
        "zero_is_not_missing", "bug", "an agreed discount of 0 becomes the standard 5%",
        ("invoice",),
        (edit(CUSTOMERS, """
            percent = customer["discount_percent"]
            if percent is None:
                return STANDARD_DISCOUNT
            return percent
            """, """
            return customer["discount_percent"] or STANDARD_DISCOUNT
            """),),
    ),
    Scenario(
        "float_cents", "bug", "int(float) cuts 19.99 EUR to 1998 cents", ("pay",),
        (edit(MONEY, """
            return int(amount * 10**digits)
            """, """
            return int(float(amount) * 10**digits)
            """),),
    ),
    Scenario(
        "new_key_per_attempt", "bug", "a random idempotency key makes retries unsafe", ("pay",),
        (
            edit(PAYMENTS, """
            headers = {"Idempotency-Key": f"invoice-{invoice_id}-{body['amount']}"}
            """, """
            headers = {"Idempotency-Key": str(uuid.uuid4())}
            """),
            ("billing/payments.py", "import logging\n", "import logging\nimport uuid\n"),
        ),
    ),
    Scenario(
        "wrong_day", "bug", "converts at today's rate, not at the rate of the day (async)",
        ("convert",),
        (edit(RATES, """
            response = await client.get(f"/rates/{currency}", params={"day": day.isoformat()})
            """, """
            response = await client.get(f"/rates/{currency}", params={"day": str(date.today())})
            """),),
    ),
    Scenario(
        "quadratic_loop", "bug", "same result, but searches all payments for each invoice",
        ("reconcile",),
        (
            edit(INVOICES, """
            received: dict[int, Decimal] = {}
            for payment in payments:
                known = received.get(payment["invoice_id"], Decimal(0))
                received[payment["invoice_id"]] = known + Decimal(payment["amount"])
            result
            """, """
            result
            """),
            edit(INVOICES, """
                amount = received.get(invoice["id"])
                if amount is None:
            """, """
                matching = [p for p in payments if p["invoice_id"] == invoice["id"]]
                amount = sum((Decimal(p["amount"]) for p in matching), Decimal(0))
                if not matching:
            """, depth=2),
        ),
    ),
    Scenario(
        "speculative_branch", "bug", "a wrong guess for tax rates above 30, which nobody has",
        ("invoice",),
        (edit(MONEY, """
            return (amount * percent / 100).quantize(CENT, rounding=ROUND_HALF_UP)
            """, """
            if percent > 30:
                percent = percent / 100
            return (amount * percent / 100).quantize(CENT, rounding=ROUND_HALF_UP)
            """),),
    ),
    Scenario(
        "unseen_currency", "bug", "charges yen a hundredfold, but no customer pays in yen",
        ("pay",),
        (edit(MONEY, """
            digits = DIGITS.get(currency, 2)
            return int(amount * 10**digits)
            """, """
            return int(amount * 100)
            """),),
    ),
]

SAFE = [
    Scenario(
        "comprehension", "safe", "a loop becomes a comprehension and a sum", ("invoice",),
        (edit(INVOICES, """
            lines = []
            subtotal = Decimal(0)
            for item in items:
                price = Decimal(item["price"]) * item["quantity"]
                amount = to_cents(price * (100 - percent) / 100)
                lines.append({"name": item["name"], "quantity": item["quantity"], "amount": amount})
                subtotal += amount
            return lines, subtotal
            """, """
            def amount(item: dict) -> Decimal:
                return to_cents(Decimal(item["price"]) * item["quantity"] * (100 - percent) / 100)

            lines = [
                {"name": item["name"], "quantity": item["quantity"], "amount": amount(item)}
                for item in items
            ]
            return lines, sum((line["amount"] for line in lines), Decimal(0))
            """),),
    ),
    Scenario(
        "new_helper", "safe", "part of a function moves into a new one", ("due",),
        (
            edit(INVOICES, """
            months = (days - grace_days - 1) // 30 + 1
            percent = min(2 * months, 10)
            return to_cents(balance * percent / 100)
            """, """
            return to_cents(balance * _fee_percent(days - grace_days) / 100)
            """),
            ("billing/invoices.py", "def late_fee(",
             "def _fee_percent(days: int) -> int:\n    months = (days + 29) // 30\n"
             "    return min(2 * months, 10)\n\n\ndef late_fee("),
        ),
    ),
    Scenario(
        "sql_layout", "safe", "the same query over several lines", ("list",),
        (edit(INVOICES, """
            rows = conn.execute(
                "SELECT id, period, total, status FROM invoices"
                " WHERE customer_id = %s AND (%s OR status <> 'void')"
                " ORDER BY id DESC LIMIT %s OFFSET %s",
                (customer_id, include_void, size + 1, (page - 1) * size),
            ).fetchall()
            """, '''
            offset = (page - 1) * size
            rows = conn.execute(
                """
                SELECT id, period, total, status
                FROM invoices
                WHERE customer_id = %s AND (%s OR status <> 'void')
                ORDER BY id DESC
                LIMIT %s OFFSET %s
                """,
                (customer_id, include_void, size + 1, offset),
            ).fetchall()
            '''),),
    ),
    Scenario(
        "guard_clause", "safe", "an early return instead of a nested expression", ("due", "pay"),
        (edit(INVOICES, """
            balance = invoice["total"] - paid if invoice["status"] == "open" else Decimal("0.00")
            fee = late_fee(balance, invoice["due_on"], datetime.now(UTC).date())
            return {"id": invoice_id, "balance": balance, "fee": fee, "due": balance + fee}
            """, """
            if invoice["status"] != "open":
                nothing = Decimal("0.00")
                return {"id": invoice_id, "balance": nothing, "fee": nothing, "due": nothing}
            balance = invoice["total"] - paid
            fee = late_fee(balance, invoice["due_on"], datetime.now(UTC).date())
            return {"id": invoice_id, "balance": balance, "fee": fee, "due": balance + fee}
            """),),
    ),
    Scenario(
        "async_cleanup", "safe", "restructures an async function with an HTTP call", ("convert",),
        (edit(RATES, """
            if currency == "EUR":
                return {"amount": to_cents(amount), "rate": Decimal(1)}
            response = await client.get(f"/rates/{currency}", params={"day": day.isoformat()})
            response.raise_for_status()
            rate = Decimal(response.json()["rate"])
            return {"amount": to_cents(amount / rate), "rate": rate}
            """, """
            rate = Decimal(1)
            if currency != "EUR":
                url = "/rates/" + currency
                answer = await client.get(url, params={"day": f"{day:%Y-%m-%d}"})
                rate = Decimal(answer.raise_for_status().json()["rate"])
            return {"rate": rate, "amount": to_cents(amount / rate)}
            """),),
    ),
    Scenario(
        "reused_helper", "safe", "calls a helper instead of repeating it", ("invoice",),
        (edit(MONEY, """
            return (amount * percent / 100).quantize(CENT, rounding=ROUND_HALF_UP)
            """, """
            return to_cents(amount * percent / 100)
            """),),
    ),
    Scenario(
        "changed_pair", "safe", "two functions change what they pass each other", ("pay",),
        (
            edit(PAYMENTS, """
            response.raise_for_status()
            return response.json()
            """, """
            response.raise_for_status()
            return response.json()["id"]
            """),
            ("billing/payments.py", 'currency: str, card: str\n) -> dict:\n    """Charge once',
             'currency: str, card: str\n) -> str:\n    """Charge once'),
            ("billing/payments.py", "(invoice_id, due, charge[\"id\"], datetime",
             "(invoice_id, due, charge, datetime"),
            ("billing/payments.py", '"charge": charge["id"]}', '"charge": charge}'),
        ),
    ),
    Scenario(
        "skipped_query", "safe", "closed invoices no longer look up their payments", ("due",),
        (edit(INVOICES, """
            paid = conn.execute(
                "SELECT coalesce(sum(amount), 0) AS paid FROM payments WHERE invoice_id = %s",
            """, """
            if invoice["status"] != "open":
                nothing = Decimal("0.00")
                return {"id": invoice_id, "balance": nothing, "fee": nothing, "due": nothing}
            paid = conn.execute(
                "SELECT coalesce(sum(amount), 0) AS paid FROM payments WHERE invoice_id = %s",
            """),),
        approve=r"SELECT coalesce.*: no longer made$",
    ),
]

INTENDED = [
    Scenario(
        "higher_fee", "intended", "the late fee goes from 2% to 2.5% a month", ("due",),
        (edit(INVOICES, """
            percent = min(2 * months, 10)
            """, """
            percent = min(Decimal("2.5") * months, 10)
            """),),
        approve=r"^result: larger",
    ),
    Scenario(
        "new_field", "intended", "the invoice list also says how long a page is", ("list",),
        (edit(INVOICES, """
            return {"invoices": rows[:size], "page": page, "more": len(rows) > size}
            """, """
            return {"invoices": rows[:size], "page": page, "size": size, "more": len(rows) > size}
            """),),
        approve=r"^result\['size'\]: added",
    ),
    Scenario(
        "kinder_message", "intended", "declined cards get a friendlier message", ("pay",),
        (edit(PAYMENTS, """
            super().__init__(f"the card was declined: {reason}")
            """, """
            super().__init__(f"Your bank declined this card ({reason}). Please try another one.")
            """),),
        approve=r"text",
    ),
]

ALL = {s.name: s for s in (*BUGS, *SAFE, *INTENDED)}
assert len(ALL) == len(BUGS) + len(SAFE) + len(INTENDED)
