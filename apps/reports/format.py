"""Display text shared by every report's cells and cards."""

from decimal import ROUND_HALF_UP, Decimal


def money(amount, *, cents: bool = False) -> str:
    """`6410` -> `$6,410` (a card's headline, whole dollars); with `cents`,
    `$1,200.00` (a table cell). Negative amounts take a true minus sign."""
    value = Decimal(str(amount or 0))
    if not cents:
        value = value.quantize(Decimal("1"), rounding=ROUND_HALF_UP)
    sign = "−" if value < 0 else ""
    text = f"{abs(value):,.2f}" if cents else f"{abs(value):,}"
    return f"{sign}${text}"
