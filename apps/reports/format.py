"""Display text shared by every report's cells and cards."""

from datetime import datetime
from decimal import ROUND_HALF_UP, Decimal

from django.utils import dateformat, timezone

# Joins the parts of one cell; the first part is its main line.
SEPARATOR = " · "


def split(text: str) -> tuple[str, str]:
    """A cell's first part is its main line; the rest shows muted beneath or beside it."""
    primary, _, rest = (text or "").partition(SEPARATOR)
    return primary, rest


def as_of(now: datetime) -> str:
    """ "2:14 PM EST": when the figures were read, in the business zone."""
    local = timezone.localtime(now)
    return f"{dateformat.format(local, 'g:i A')} {local.tzname()}"


def money(amount, *, cents: bool = False) -> str:
    """`6410` -> `$6,410` (a card's headline, whole dollars); with `cents`,
    `$1,200.00` (a table cell). Negative amounts take a true minus sign."""
    value = Decimal(str(amount or 0))
    if not cents:
        value = value.quantize(Decimal("1"), rounding=ROUND_HALF_UP)
    sign = "−" if value < 0 else ""
    text = f"{abs(value):,.2f}" if cents else f"{abs(value):,}"
    return f"{sign}${text}"
