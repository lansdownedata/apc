"""The changes since the recordings: the client's punctuation (Tarrick, 2026-11-30), no em
dashes in the generated parts of a message; and the zone on order-level pickup times.

The recordings are never rewritten. Each is read through these exact patterns instead, so a
difference that isn't one of them still fails.
"""

import re
from typing import Any

_PATTERNS: tuple[tuple[str, str], ...] = (
    # The trip and price summary.
    (r" — (?=[^—\n]*? · \d+ passengers — \$)", " · "),
    (r"(\d+ passengers) — (?=\$)", r"\1 · "),
    # The dispatch alert: its subject mark, its list and its text.
    (r"^CRITICAL — ", "CRITICAL: "),
    (r"(\[(?:CRITICAL|WARNING)\] No coverage) — (?=<Q\d>)", r"\1 · "),
    (r"(• #<PK> No coverage) — ", r"\1: "),
    # The unconfirmed-trips list (order, then route) and the overdue-task list.
    (r"(· <Q\d>) — ", r"\1 · "),
    (r"(Final itinerary received|Details finalized) — (?=<Q\d>)", r"\1 · "),
)


# The order-level pickup times (`{quote_breakdown}`'s lines and `{pickup_time}`) carry
# their trip's zone abbreviation, as every trip-level time already did: a bare clock time
# left a customer in another zone guessing. ``zone`` is the abbreviation the scenario's
# trips are in; each pattern names the time's place so a time already zoned never matches.
_ZONED: tuple[str, ...] = (
    # A breakdown line: "Apr 20 · 2:00 PM — Luxury SUV ...".
    r"(?m)^(\w{3} \d{1,2} · \d{1,2}:\d\d [AP]M)(?= — )",
    # The welcome's pick-up line: "... 20500 2:00 PM Apr 20, 2027".
    r"(\d{1,2}:\d\d [AP]M)(?= [A-Z][a-z]{2} \d{1,2}, \d{4})",
    # The follow-ups' question: "... at 2:00 PM?".
    r"(at \d{1,2}:\d\d [AP]M)(?=\?)",
)


def restyle(recorded: Any, *, zone: str = "") -> Any:
    """``recorded`` with the changes applied to every string in it; with ``zone``, the
    order-level pickup times carry it too."""
    if isinstance(recorded, str):
        if zone:
            for pattern in _ZONED:
                recorded = re.sub(pattern, rf"\1 {zone}", recorded)
        for pattern, replacement in _PATTERNS:
            recorded = re.sub(pattern, replacement, recorded)
        return recorded
    if isinstance(recorded, list):
        return [restyle(item, zone=zone) for item in recorded]
    if isinstance(recorded, dict):
        return {key: restyle(value, zone=zone) for key, value in recorded.items()}
    return recorded
