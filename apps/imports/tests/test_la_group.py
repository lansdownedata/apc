"""Grouping imported trips into orders (APC-146, the rule Moe approved)."""

from datetime import date, timedelta

from apps.imports import la_group


def _trip(
    conf, day, *, customer="jordan example", booked="2025-03-01", service="Charter", at="10:00"
):
    return {
        "conf": str(conf),
        "customer_key": customer,
        "date": day.isoformat() if isinstance(day, date) else day,
        "time": at,
        "created": f"{booked}T09:00:00",
        "service": service,
    }


def _confs(orders):
    return [[t["conf"] for t in order] for order in orders]


def test_trips_booked_the_same_day_close_together_share_an_order():
    start = date(2025, 6, 1)
    trips = [_trip(1, start), _trip(2, start + timedelta(days=2)), _trip(3, start)]
    assert _confs(la_group.group(trips)) == [["1", "3", "2"]]


def test_a_gap_over_two_days_starts_a_new_order():
    start = date(2025, 6, 1)
    trips = [_trip(1, start), _trip(2, start + timedelta(days=3))]
    assert _confs(la_group.group(trips)) == [["1"], ["2"]]


def test_a_month_long_chain_is_split_by_the_seven_day_cap():
    start = date(2025, 6, 1)
    trips = [_trip(i, start + timedelta(days=2 * i)) for i in range(8)]
    assert _confs(la_group.group(trips)) == [["0", "1", "2", "3"], ["4", "5", "6", "7"]]


def test_a_44_trip_event_booked_together_is_one_order():
    start = date(2025, 9, 10)
    trips = [_trip(i, start + timedelta(days=i % 3), at=f"{8 + i % 10:02d}:00") for i in range(44)]
    orders = la_group.group(trips)
    assert len(orders) == 1 and len(orders[0]) == 44


def test_different_booking_days_or_customers_never_share():
    day = date(2025, 6, 1)
    trips = [
        _trip(1, day),
        _trip(2, day, booked="2025-03-02"),
        _trip(3, day, customer="riley example"),
    ]
    assert sorted(_confs(la_group.group(trips))) == [["1"], ["2"], ["3"]]


def test_a_wedding_weekend_is_one_order_whatever_the_booking_days():
    friday = date(2025, 10, 3)
    trips = [
        _trip(1, friday, service="Wedding", booked="2025-01-05"),
        _trip(2, friday + timedelta(days=1), service="Wedding", booked="2025-02-11"),
        _trip(3, friday + timedelta(days=2), service="wedding", booked="2025-08-30"),
    ]
    assert _confs(la_group.group(trips)) == [["1", "2", "3"]]


def test_wedding_trips_more_than_seven_days_apart_split():
    day = date(2025, 10, 3)
    trips = [
        _trip(1, day, service="Wedding"),
        _trip(2, day + timedelta(days=8), service="Wedding"),
    ]
    assert _confs(la_group.group(trips)) == [["1"], ["2"]]


def test_wedding_trips_never_join_the_same_customers_other_trips():
    day = date(2025, 10, 3)
    trips = [_trip(1, day, service="Wedding"), _trip(2, day)]
    assert sorted(_confs(la_group.group(trips))) == [["1"], ["2"]]
