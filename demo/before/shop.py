"""The checkout of a small shop. Amounts are whole cents."""

import httpx


def subtotal(lines: list[dict]) -> int:
    total = 0
    for line in lines:
        total += line["price"] * line["quantity"]
    return total


def split_bill(total: int, people: int) -> list[int]:
    share, left = divmod(total, people)
    return [share + 1] * left + [share] * (people - left)


def charge(client: httpx.Client, order: int, cents: int) -> str:
    response = client.post("/charges", json={"order": order, "cents": cents})
    response.raise_for_status()
    return response.json()["id"]


def receipt(order: int, lines: list[dict], cents: int) -> dict:
    return {"order": order, "items": len(lines), "total": cents}
