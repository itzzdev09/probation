import logging
from datetime import UTC, datetime
from decimal import Decimal

import httpx

from .invoices import amount_due
from .money import minor_units

log = logging.getLogger(__name__)


class PaymentDeclined(Exception):
    def __init__(self, reason: str) -> None:
        super().__init__(f"the card was declined: {reason}")
        self.reason = reason


def charge_card(
    client: httpx.Client, invoice_id: int, amount: Decimal, currency: str, card: str
) -> dict:
    """Charge once. If the provider has a hiccup, ask again with the same key."""
    body = {"amount": minor_units(amount, currency), "currency": currency, "card": card}
    headers = {"Idempotency-Key": f"invoice-{invoice_id}-{body['amount']}"}
    response = client.post("/charges", json=body, headers=headers)
    if response.status_code >= 500:
        response = client.post("/charges", json=body, headers=headers)
    if response.status_code == 402:
        raise PaymentDeclined(response.json()["reason"])
    response.raise_for_status()
    return response.json()


def pay_invoice(conn, client: httpx.Client, invoice_id: int, currency: str, card: str) -> dict:
    due = amount_due(conn, invoice_id)["due"]
    if due <= 0:
        return {"status": "nothing to pay", "paid": Decimal("0.00")}
    charge = charge_card(client, invoice_id, due, currency, card)
    conn.execute(
        "INSERT INTO payments (invoice_id, amount, provider_id, created_at)"
        " VALUES (%s, %s, %s, %s)",
        (invoice_id, due, charge["id"], datetime.now(UTC)),
    )
    conn.execute("UPDATE invoices SET status = 'paid' WHERE id = %s", (invoice_id,))
    return {"status": "paid", "paid": due, "charge": charge["id"]}
