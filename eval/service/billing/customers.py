from decimal import Decimal

STANDARD_DISCOUNT = Decimal("5")


def get_customer(conn, customer_id: int) -> dict | None:
    return conn.execute("SELECT * FROM customers WHERE id = %s", (customer_id,)).fetchone()


def discount_percent(customer: dict) -> Decimal:
    """A discount of 0 was agreed on. NULL means nobody asked, so the standard applies."""
    percent = customer["discount_percent"]
    if percent is None:
        return STANDARD_DISCOUNT
    return percent


def summary(conn, customer_ids: list[int]) -> list[dict]:
    """Open balance and invoice count per customer."""
    rows = conn.execute(
        "SELECT c.id, c.name, count(i.id) AS invoices,"
        " coalesce(sum(i.total) FILTER (WHERE i.status = 'open'), 0) AS balance"
        " FROM customers c LEFT JOIN invoices i ON i.customer_id = c.id AND i.status <> 'void'"
        " WHERE c.id = ANY(%s) GROUP BY c.id, c.name ORDER BY c.id",
        (customer_ids,),
    ).fetchall()
    return [
        {"id": r["id"], "name": r["name"], "invoices": r["invoices"], "balance": r["balance"]}
        for r in rows
    ]
