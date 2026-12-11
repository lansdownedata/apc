"""Display labels for a saved card's brand.

The brand badge beside a card is a fixed 40px box, so Stripe's brand names (`mastercard`,
`unionpay`, `cartes_bancaires`) are shown as the short marks people already read on a
receipt. Hover the badge for the full name.
"""

from django import template

register = template.Library()

_SHORT = {
    "visa": "VISA",
    "mastercard": "MC",
    "amex": "AMEX",
    "american_express": "AMEX",
    "discover": "DISC",
    "diners": "DC",
    "jcb": "JCB",
    "unionpay": "UPAY",
    "eftpos_au": "EFT",
    "cartes_bancaires": "CB",
    "interac": "INT",
}


@register.filter
def card_badge(brand: str | None) -> str:
    """At most four letters for the brand badge; "CARD" when Stripe didn't say."""
    key = (brand or "").strip().lower()
    if not key or key == "unknown":
        return "CARD"
    return _SHORT.get(key, key.replace("_", "")[:4].upper())
