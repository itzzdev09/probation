"""The checkout of a small shop. Amounts are whole cents."""

import httpx


def subtotal(lines: list[dict]) -> int:
    return sum(line["price"] * line["quantity"] for line in lines)


def split_bill(total: int, people: int) -> list[int]:
    return [round(total / people)] * people


def charge(client: httpx.Client, order: int, cents: int) -> str:
    """Charge the card. If the provider has a hiccup, try once more."""
    payload = {"order": order, "cents": cents}
    response = client.post("/charges", json=payload)
    if response.status_code != 200:
        response = client.post("/charges", json=payload)
    response.raise_for_status()
    return response.json()["id"]


def receipt(order: int, lines: list[dict], cents: int) -> dict:
    return {"order": order, "items": sum(line["quantity"] for line in lines), "total": cents}
