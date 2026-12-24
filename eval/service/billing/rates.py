from datetime import date
from decimal import Decimal

import httpx

from .money import to_cents


async def convert(client: httpx.AsyncClient, amount: Decimal, currency: str, day: date) -> dict:
    """The value of an amount in euros, at that day's rate."""
    if currency == "EUR":
        return {"amount": to_cents(amount), "rate": Decimal(1)}
    response = await client.get(f"/rates/{currency}", params={"day": day.isoformat()})
    response.raise_for_status()
    rate = Decimal(response.json()["rate"])
    return {"amount": to_cents(amount / rate), "rate": rate}
