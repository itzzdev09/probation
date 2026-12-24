"""Amounts are Decimals in major units: Decimal("19.99")."""

from decimal import ROUND_HALF_UP, Decimal

CENT = Decimal("0.01")
DIGITS = {"JPY": 0, "KRW": 0, "BHD": 3}


def to_cents(amount: Decimal) -> Decimal:
    """Round to whole cents, halves away from zero."""
    return amount.quantize(CENT, rounding=ROUND_HALF_UP)


def tax_for(amount: Decimal, percent: Decimal) -> Decimal:
    return (amount * percent / 100).quantize(CENT, rounding=ROUND_HALF_UP)


def minor_units(amount: Decimal, currency: str) -> int:
    """The integer that payment providers want: 19.99 EUR is 1999."""
    digits = DIGITS.get(currency, 2)
    return int(amount * 10**digits)


def split_evenly(total: Decimal, parts: int) -> list[Decimal]:
    """Installments that add up to the total. The first ones carry the extra cents."""
    base, extra = divmod(int(total * 100), parts)
    amounts = []
    for i in range(parts):
        amounts.append(Decimal(base + (1 if i < extra else 0)) / 100)
    return amounts
