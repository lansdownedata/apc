"""The client's punctuation changes since the recordings (Tarrick, 2026-11-30): no em dashes
in the generated parts of a message.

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


def restyle(recorded: Any) -> Any:
    """``recorded`` with the changes applied to every string in it."""
    if isinstance(recorded, str):
        for pattern, replacement in _PATTERNS:
            recorded = re.sub(pattern, replacement, recorded)
        return recorded
    if isinstance(recorded, list):
        return [restyle(item) for item in recorded]
    if isinstance(recorded, dict):
        return {key: restyle(value) for key, value in recorded.items()}
    return recorded
