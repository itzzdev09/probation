from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from zoneinfo import ZoneInfo

from psycopg.types.json import Jsonb

from .customers import discount_percent
from .money import tax_for, to_cents

PAYMENT_DAYS = 30


class UnknownInvoice(Exception):
    pass


def billing_period(issued_at: datetime, zone: str) -> str:
    """The month an invoice belongs to, on the customer's calendar."""
    local = issued_at.astimezone(ZoneInfo(zone))
    return f"{local.year}-{local.month:02d}"


def month_total(conn, customer: dict, period: str) -> dict:
    """What a customer was billed in one calendar month."""
    rows = conn.execute(
        "SELECT issued_at, total FROM invoices WHERE customer_id = %s AND status <> 'void'",
        (customer["id"],),
    ).fetchall()
    totals = [
        r["total"] for r in rows if billing_period(r["issued_at"], customer["zone"]) == period
    ]
    return {"period": period, "invoices": len(totals), "total": sum(totals, Decimal("0.00"))}


def price_lines(items: list[dict], percent: Decimal) -> tuple[list[dict], Decimal]:
    """Price each item after the discount. Returns the lines and their sum."""
    lines = []
    subtotal = Decimal(0)
    for item in items:
        price = Decimal(item["price"]) * item["quantity"]
        amount = to_cents(price * (100 - percent) / 100)
        lines.append({"name": item["name"], "quantity": item["quantity"], "amount": amount})
        subtotal += amount
    return lines, subtotal


def create_invoice(conn, customer: dict, items: list[dict]) -> dict:
    now = datetime.now(UTC)
    lines, subtotal = price_lines(items, discount_percent(customer))
    tax = tax_for(subtotal, customer["tax_percent"])
    row = conn.execute(
        "INSERT INTO invoices (customer_id, period, issued_at, due_on, lines, subtotal, tax, total)"
        " VALUES (%s, %s, %s, %s, %s, %s, %s, %s) RETURNING id",
        (
            customer["id"], billing_period(now, customer["zone"]), now,
            now.date() + timedelta(days=PAYMENT_DAYS),
            Jsonb([{**line, "amount": str(line["amount"])} for line in lines]),
            subtotal, tax, subtotal + tax,
        ),
    ).fetchone()
    return {"id": row["id"], "items": items, "subtotal": subtotal, "tax": tax,
            "total": subtotal + tax}


def get_invoice(conn, invoice_id: int) -> dict:
    row = conn.execute("SELECT * FROM invoices WHERE id = %s", (invoice_id,)).fetchone()
    if row is None:
        raise UnknownInvoice(invoice_id)
    return row


def list_invoices(
    conn, customer_id: int, page: int = 1, size: int = 20, include_void: bool = False
) -> dict:
    """One page of invoices, newest first."""
    rows = conn.execute(
        "SELECT id, period, total, status FROM invoices"
        " WHERE customer_id = %s AND (%s OR status <> 'void')"
        " ORDER BY id DESC LIMIT %s OFFSET %s",
        (customer_id, include_void, size + 1, (page - 1) * size),
    ).fetchall()
    return {"invoices": rows[:size], "page": page, "more": len(rows) > size}


def late_fee(balance: Decimal, due_on: date, today: date, grace_days: int = 14) -> Decimal:
    """2% of the balance for each month started after the grace period, at most 10%."""
    days = (today - due_on).days
    if days <= grace_days or balance <= 0:
        return Decimal("0.00")
    months = (days - grace_days - 1) // 30 + 1
    percent = min(2 * months, 10)
    return to_cents(balance * percent / 100)


def amount_due(conn, invoice_id: int) -> dict:
    """What the customer has to pay today, including any late fee."""
    invoice = get_invoice(conn, invoice_id)
    paid = conn.execute(
        "SELECT coalesce(sum(amount), 0) AS paid FROM payments WHERE invoice_id = %s",
        (invoice_id,),
    ).fetchone()["paid"]
    balance = invoice["total"] - paid if invoice["status"] == "open" else Decimal("0.00")
    fee = late_fee(balance, invoice["due_on"], datetime.now(UTC).date())
    return {"id": invoice_id, "balance": balance, "fee": fee, "due": balance + fee}


def reconcile(invoices: list[dict], payments: list[dict]) -> dict[str, list[int]]:
    """Sort a bank statement into invoices that are paid, short or untouched."""
    received: dict[int, Decimal] = {}
    for payment in payments:
        known = received.get(payment["invoice_id"], Decimal(0))
        received[payment["invoice_id"]] = known + Decimal(payment["amount"])
    result: dict[str, list[int]] = {"paid": [], "short": [], "open": []}
    for invoice in invoices:
        amount = received.get(invoice["id"])
        if amount is None:
            result["open"].append(invoice["id"])
        elif amount < Decimal(invoice["total"]):
            result["short"].append(invoice["id"])
        else:
            result["paid"].append(invoice["id"])
    return result
