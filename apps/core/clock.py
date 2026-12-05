"""The staff clock (owner feedback, 2026-12-04): every staff screen shows and picks times
on a 24-hour clock, `17:35`. Customer, passenger, affiliate and driver output keeps
`5:35 PM` and never reads from here.

Both helpers format the moment as given, with no zone conversion: pass a `time`, or a
datetime already in the zone it should read in (the trip's pickup zone, an airport's). The
template filters of the same names (`time_filters`) convert to the current zone first, as
Django's `|time` and `|date` do. The JS twin is `staffClock` in `static/js/app.js`.
"""

from datetime import datetime, time

from django.utils import dateformat

STAFF_CLOCK = "H:i"


def staff_clock(moment: datetime | time | None) -> str:
    """`17:35`, `00:15`: zero-padded hours and minutes, no AM/PM."""
    return dateformat.format(moment, STAFF_CLOCK) if moment else ""


def staff_datetime(moment: datetime | None, date_part: str = "M j,") -> str:
    """`Sep 4, 17:35`: `date_part` (a `|date` format, separator included) then the staff
    clock, one space apart. `"M j, Y"` gives `Sep 4, 2026 17:35`, `"D M j ·"` gives
    `Fri Sep 4 · 17:35`."""
    return dateformat.format(moment, f"{date_part} {STAFF_CLOCK}") if moment else ""
