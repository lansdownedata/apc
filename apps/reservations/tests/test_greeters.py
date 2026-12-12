"""The Greeter add-on's model and what it does to a trip's total."""

from datetime import UTC, date, datetime, time
from decimal import Decimal

import pytest
from django.core.exceptions import ValidationError
from django.db import IntegrityError, transaction

from apps.audit.models import AuditEntry
from apps.leads.factories import LeadFactory
from apps.reservations.factories import GreeterFactory, ReservationFactory, TripExtraFactory
from apps.reservations.models import Greeter, Reservation

pytestmark = pytest.mark.django_db


def test_fixed_total():
    assert GreeterFactory.build(pricing="fixed", amount=Decimal("357.00")).total == Decimal(
        "357.00"
    )


def test_hourly_total_rounds_half_up_to_cents():
    g = GreeterFactory.build(pricing="hourly", rate=Decimal("47.33"), hours=Decimal("2.75"))
    assert g.total == Decimal("130.16")  # 130.1575


def test_hourly_total_rounds_a_half_cent_up():
    g = GreeterFactory.build(pricing="hourly", rate=Decimal("10.01"), hours=Decimal("0.50"))
    assert g.total == Decimal("5.01")  # 5.005


def test_trip_level_greeter_rides_the_trip_total():
    trip = ReservationFactory(rate=Decimal("100"), hours=2, min_hours=2)
    before = trip.line_total
    GreeterFactory(reservation=trip, lead=trip.lead, pricing="fixed", amount=Decimal("50"))
    trip.refresh_from_db()
    assert trip.greeter_total == Decimal("50.00")
    assert trip.line_total == before + Decimal("50.00")


def test_each_greeter_on_a_trip_adds_to_it():
    trip = ReservationFactory()
    for amount in ("50", "25.50"):
        GreeterFactory(reservation=trip, lead=trip.lead, pricing="fixed", amount=Decimal(amount))
    assert trip.greeter_total == Decimal("75.50")


def test_an_order_level_greeter_is_not_on_any_trip():
    trip = ReservationFactory()
    GreeterFactory(order_level=True, lead=trip.lead, amount=Decimal("90"))
    trip.refresh_from_db()
    assert trip.greeter_total == Decimal("0.00")
    assert trip.extras_total == Decimal("0.00")


def test_deleting_it_takes_it_off():
    trip = ReservationFactory()
    TripExtraFactory(reservation=trip, kind="tolls", amount=Decimal("10"))
    g = GreeterFactory(reservation=trip, lead=trip.lead, amount=Decimal("50"))
    trip.refresh_from_db()
    assert trip.extras_total == Decimal("60.00")
    g.delete()
    trip.refresh_from_db()
    assert trip.extras_total == Decimal("10.00")


def test_skip_refresh_leaves_the_stored_total_alone():
    trip = ReservationFactory()
    GreeterFactory(reservation=trip, lead=trip.lead, amount=Decimal("50"), skip_refresh=True)
    trip.refresh_from_db()
    assert trip.extras_total == Decimal("0.00")


def test_extras_total_is_the_signed_sum_of_a_credit_and_a_greeter():
    trip = ReservationFactory()
    TripExtraFactory(reservation=trip, kind="credit", amount=Decimal("30"))
    GreeterFactory(reservation=trip, lead=trip.lead, amount=Decimal("50"))
    trip.refresh_from_db()
    assert trip.extras_total == Decimal("20.00")


@pytest.mark.parametrize(
    "field, value",
    [
        ("service_date", date(2026, 12, 20)),
        ("start_time", time(9, 30)),
        ("timezone", "America/New_York"),
        ("booked_total", Decimal("10.00")),
        ("revenue_status", "recognized"),
        ("recognized_at", datetime(2026, 12, 20, tzinfo=UTC)),
        ("recognized_amount", Decimal("10.00")),
        ("cancelled_at", datetime(2026, 12, 20, tzinfo=UTC)),
        ("cancel_refund", Decimal("10.00")),
        ("paid_outside_amount", Decimal("10.00")),
    ],
)
def test_order_level_only_fields_must_be_blank_on_a_trip_greeter(field, value):
    trip = ReservationFactory()
    with pytest.raises(IntegrityError), transaction.atomic():
        GreeterFactory(reservation=trip, lead=trip.lead, **{field: value})


def test_the_check_allows_the_same_fields_on_an_order_level_greeter():
    g = GreeterFactory(
        order_level=True, service_date="2026-12-20", start_time="09:30", timezone="America/New_York"
    )
    assert g.pk and g.is_order_level


def test_trip_greeter_must_share_the_trip_order():
    trip = ReservationFactory()
    g = GreeterFactory.build(reservation=trip, lead=LeadFactory())
    with pytest.raises(ValidationError):
        g.full_clean()


def test_level_cannot_change():
    trip = ReservationFactory()
    g = GreeterFactory(reservation=trip, lead=trip.lead)
    g.reservation = None
    with pytest.raises(ValidationError):
        g.full_clean()


def test_an_order_level_greeter_cannot_be_given_a_trip():
    trip = ReservationFactory()
    g = GreeterFactory(order_level=True, lead=trip.lead)
    g.reservation = trip
    with pytest.raises(ValidationError):
        g.full_clean()


def test_person_name_and_assigned():
    g = GreeterFactory.build(first_name="Ana", last_name="")
    assert g.person_name == "Ana"
    assert g.is_assigned
    g = GreeterFactory.build(first_name="Ana", last_name="Diaz")
    assert g.person_name == "Ana Diaz"
    g = GreeterFactory.build(first_name="", last_name="", email="", mobile="")
    assert g.person_name == ""
    assert not g.is_assigned
    assert GreeterFactory.build(first_name="", last_name="", email="a@b.test").is_assigned


def test_levels():
    trip = ReservationFactory()
    assert not GreeterFactory.build(reservation=trip, lead=trip.lead).is_order_level
    assert GreeterFactory.build(order_level=True).is_order_level


def test_greeter_total_is_zero_without_greeters():
    assert ReservationFactory().greeter_total == Decimal("0.00")


def test_registered_for_history():
    trip = ReservationFactory()
    g = GreeterFactory(reservation=trip, lead=trip.lead, first_name="Ana", last_name="Diaz")
    entry = AuditEntry.objects.get(
        content_type__model="greeter", object_pk=str(g.pk), action=0, order_id=trip.lead_id
    )
    assert entry.trip_id == trip.pk


def test_an_order_level_greeter_is_filed_on_its_order_only():
    lead = LeadFactory()
    g = GreeterFactory(order_level=True, lead=lead)
    entry = AuditEntry.objects.get(
        content_type__model="greeter", object_pk=str(g.pk), action=0, order_id=lead.pk
    )
    assert entry.trip_id is None


def test_refresh_extras_total_returns_the_signed_sum_with_greeters():
    trip = Reservation.objects.get(pk=ReservationFactory().pk)
    GreeterFactory(reservation=trip, lead=trip.lead, amount=Decimal("12"))
    assert trip.refresh_extras_total() == Decimal("12.00")
    assert Greeter.objects.filter(reservation=trip).count() == 1


# --- the trip's itemiser and the editor payload ------------------------------
def _trip_with_greeter(**greeter_kwargs):
    res = ReservationFactory(rate=Decimal("100.00"), hours=Decimal("1"), min_hours=0)
    greeter = GreeterFactory(
        lead=res.lead, reservation=res, pricing="fixed", amount=Decimal("50.00"), **greeter_kwargs
    )
    res.refresh_extras_total()
    return res, greeter


def test_price_lines_list_a_greeter_and_still_sum_to_the_total():
    res, _ = _trip_with_greeter()
    lines = res.price_lines()
    assert [(line.label, line.amount) for line in lines] == [
        ("Base fare", Decimal("100.00")),
        ("Greeter", Decimal("50.00")),
    ]
    assert sum(line.amount for line in lines) == res.line_total == Decimal("150.00")


def test_zero_greeter_left_off_customer_lines():
    res = ReservationFactory(rate=Decimal("100.00"), hours=Decimal("1"), min_hours=0)
    GreeterFactory(lead=res.lead, reservation=res, pricing="fixed", amount=Decimal("0"))
    res.refresh_extras_total()
    assert res.price_lines() == []


def test_order_level_greeter_never_appears_in_a_trips_lines():
    res, _ = _trip_with_greeter()
    GreeterFactory(lead=res.lead, order_level=True, pricing="fixed", amount=Decimal("80.00"))
    assert [line.label for line in res.price_lines()] == ["Base fare", "Greeter"]


def test_big_credit_clips_the_credit_not_the_greeter():
    res, _ = _trip_with_greeter()
    TripExtraFactory(reservation=res, kind="credit", label="Goodwill", amount=Decimal("300.00"))
    res.refresh_extras_total()
    lines = res.price_lines()
    assert res.line_total == Decimal("0.00")
    assert sum(line.amount for line in lines) == Decimal("0.00")
    assert next(line for line in lines if line.label == "Greeter").amount == Decimal("50.00")


def test_has_extras_true_with_only_a_greeter():
    res, _ = _trip_with_greeter()
    assert res.has_extras is True


def test_has_extras_true_when_a_greeter_is_cancelled_out_by_a_credit():
    res, _ = _trip_with_greeter()
    TripExtraFactory(reservation=res, kind="credit", label="Goodwill", amount=Decimal("50.00"))
    res.refresh_extras_total()
    assert res.extras_total == Decimal("0.00")
    assert res.has_extras is True


def test_editor_payload_carries_greeters_zero_dollar_included():
    from apps.reservations.editor import reservation_draft

    res, greeter = _trip_with_greeter(
        first_name="Ana", last_name="Ruiz", email="a@example.com", mobile="+12025550143"
    )
    zero = GreeterFactory(lead=res.lead, reservation=res, pricing="fixed", amount=Decimal("0"))
    payload = reservation_draft(res)["greeters"]
    assert {g["id"] for g in payload} == {greeter.pk, zero.pk}
    row = next(g for g in payload if g["id"] == greeter.pk)
    assert row["pricing"] == "fixed"
    assert row["amount"] == 50.0
    assert (row["firstName"], row["lastName"], row["email"]) == ("Ana", "Ruiz", "a@example.com")
    assert row["mobile"] == "(202) 555-0143"
    assert {"rate", "hours", "notes"} <= row.keys()


# --- editing greeters in the trip editor (Task 3) ----------------------------------------


def _row(**over):
    base = {
        "id": None,
        "pricing": "fixed",
        "amount": 120,
        "rate": 0,
        "hours": 0,
        "firstName": "Ana",
        "lastName": "Diaz",
        "email": "",
        "mobile": "",
        "notes": "",
    }
    base.update(over)
    return base


def _parse(*rows):
    from apps.reservations import drafts

    return drafts._greeters(list(rows))


@pytest.mark.parametrize(
    "row",
    [
        _row(pricing="weekly"),
        _row(amount=-1),
        _row(pricing="hourly", rate=-5, hours=2),
        _row(pricing="hourly", rate=50, hours=0),
        _row(pricing="hourly", rate=50, hours=-1),
        _row(email="not-an-email"),
        _row(mobile="12"),
    ],
    ids=[
        "pricing",
        "negative-amount",
        "negative-rate",
        "hours-zero",
        "hours-negative",
        "email",
        "mobile",
    ],
)
def test_a_bad_greeter_row_is_refused(row):
    from apps.reservations.drafts import DraftError

    with pytest.raises(DraftError):
        _parse(row)


def test_a_non_dict_greeter_is_refused():
    from apps.reservations.drafts import DraftError

    with pytest.raises(DraftError):
        _parse("nope")


def test_parse_normalises_the_mobile_to_e164_and_keeps_a_free_greeter():
    rows = _parse(_row(amount=0, mobile="(202) 555-0143", email="a@b.com"))
    assert rows[0]["mobile"] == "+12025550143"
    assert rows[0]["amount"] == Decimal("0")
    assert rows[0]["email"] == "a@b.com"


def test_an_absent_greeters_key_leaves_the_saved_ones_alone():
    from apps.reservations import drafts

    assert drafts._greeters(None) is None


def test_replace_upserts_by_id_keeping_who_and_when():
    from apps.accounts.factories import UserFactory
    from apps.reservations import greeters

    trip = ReservationFactory()
    maker = UserFactory()
    first = greeters.replace_trip_greeters(trip, _parse(_row(amount=100)), user=maker)[0]
    created_at = first.created_at

    editor = UserFactory()
    kept = greeters.replace_trip_greeters(
        trip, _parse(_row(id=first.pk, amount=150, notes="Gate 4")), user=editor
    )

    assert [g.pk for g in kept] == [first.pk]
    first.refresh_from_db()
    assert first.amount == Decimal("150.00")
    assert first.notes == "Gate 4"
    assert first.created_by == maker
    assert first.created_at == created_at
    assert first.lead_id == trip.lead_id
    trip.refresh_from_db()
    assert trip.extras_total == Decimal("150.00")


def test_a_row_left_out_is_deleted_and_the_total_follows():
    from apps.reservations import greeters

    trip = ReservationFactory()
    a, b = greeters.replace_trip_greeters(
        trip, _parse(_row(amount=100), _row(amount=40, firstName="Bo")), user=None
    )
    greeters.replace_trip_greeters(trip, _parse(_row(id=b.pk, amount=40)), user=None)

    assert list(trip.greeters.values_list("pk", flat=True)) == [b.pk]
    trip.refresh_from_db()
    assert trip.extras_total == Decimal("40.00")


def test_a_foreign_id_is_not_adopted():
    from apps.reservations import greeters

    other = GreeterFactory()
    trip = ReservationFactory()
    made = greeters.replace_trip_greeters(trip, _parse(_row(id=other.pk)), user=None)

    assert made[0].pk != other.pk
    other.refresh_from_db()
    assert other.reservation_id != trip.pk


def test_the_editor_round_trip_saves_and_reloads_the_same_greeters():
    from apps.reservations.drafts import save_reservation_from_draft
    from apps.reservations.editor import reservation_draft

    trip = ReservationFactory()
    draft = reservation_draft(trip)
    draft["greeters"] = [
        _row(amount=75, mobile="(202) 555-0143", email="ana@example.com"),
        _row(pricing="hourly", rate=47.33, hours=2.75, firstName="Bo"),
    ]
    save_reservation_from_draft(trip.lead, draft, instance=trip)

    again = reservation_draft(Reservation.objects.get(pk=trip.pk))
    saved = Reservation.objects.get(pk=trip.pk)
    assert [(g["pricing"], g["firstName"]) for g in again["greeters"]] == [
        ("fixed", "Ana"),
        ("hourly", "Bo"),
    ]
    assert again["greeters"][0]["email"] == "ana@example.com"
    assert saved.extras_total == Decimal("205.16")  # 75 + 130.16

    # Posting the reloaded draft unchanged changes nothing.
    save_reservation_from_draft(trip.lead, again, instance=saved)
    assert saved.greeters.count() == 2


def test_a_draft_without_the_key_leaves_greeters_alone():
    from apps.reservations.drafts import save_reservation_from_draft
    from apps.reservations.editor import reservation_draft

    trip = ReservationFactory()
    GreeterFactory(reservation=trip, lead=trip.lead, amount=60)
    draft = reservation_draft(trip)
    del draft["greeters"]
    save_reservation_from_draft(trip.lead, draft, instance=trip)

    assert trip.greeters.count() == 1


def test_copying_a_trip_does_not_copy_its_greeters():
    from apps.reservations import groups

    trip = ReservationFactory(pickup_date=date(2026, 9, 8))
    GreeterFactory(reservation=trip, lead=trip.lead, amount=60)

    groups.clone_reservation(trip, 5)
    made = groups.copy_to_dates(trip, [date(2026, 9, 9)])

    assert Greeter.objects.filter(lead=trip.lead).count() == 1
    assert made[0].extras_total == 0


def test_apply_to_group_leaves_each_trips_greeters_alone():
    from apps.reservations import groups

    trip = ReservationFactory(pickup_date=date(2026, 9, 8))
    siblings = [m for m in groups.set_group_size(trip, 2) if m.pk != trip.pk]
    trip.refresh_from_db()
    mine = GreeterFactory(reservation=trip, lead=trip.lead, amount=60)
    trip.refresh_extras_total()

    groups.apply_to_group(Reservation.objects.get(pk=trip.pk))

    assert list(Greeter.objects.filter(lead=trip.lead)) == [mine]
    for s in Reservation.objects.filter(pk__in=[r.pk for r in siblings]):
        assert s.extras_total == 0
        assert s.greeters.count() == 0
    trip.refresh_from_db()
    assert trip.extras_total == Decimal("60.00")


def test_an_hourly_tie_rounds_half_up_like_the_editor_preview():
    g = GreeterFactory.build(pricing="hourly", rate=Decimal("92.50"), hours=Decimal("0.25"))
    assert g.total == Decimal("23.13")  # 23.125


@pytest.mark.parametrize(
    "row",
    [_row(amount="100000000"), _row(pricing="hourly", rate="100000000", hours=1)],
    ids=["amount", "rate"],
)
def test_a_price_beyond_the_column_is_refused(row):
    from apps.reservations.drafts import DraftError

    with pytest.raises(DraftError, match="too large"):
        _parse(row)


def test_the_largest_price_the_column_holds_is_accepted():
    assert _parse(_row(amount="99999999.99"))[0]["amount"] == Decimal("99999999.99")


# --- the marker on the trip line -----------------------------------------------------


def _order_page(client, trip):
    from django.urls import reverse

    from apps.accounts.factories import UserFactory
    from apps.accounts.models import User

    trip.lead.status = "booked"
    trip.lead.save()
    client.force_login(UserFactory(role=User.Role.OWNER_ADMIN))
    return client.get(reverse("order_detail", args=[trip.lead.pk])).content.decode()


def test_trip_line_names_an_assigned_greeter(client):
    trip = ReservationFactory()
    GreeterFactory(reservation=trip, lead=trip.lead, first_name="Ana", last_name="Diaz")

    assert "Greeter · Ana Diaz" in _order_page(client, trip)


def test_trip_line_flags_an_unassigned_greeter(client):
    trip = ReservationFactory()
    GreeterFactory(reservation=trip, lead=trip.lead, first_name="", last_name="")

    assert "Greeter unassigned" in _order_page(client, trip)


def test_trip_line_has_no_marker_without_a_greeter_or_for_an_order_level_one(client):
    trip = ReservationFactory()
    GreeterFactory(order_level=True, lead=trip.lead, first_name="Ana", last_name="Diaz")

    assert "data-greeter-marker" not in _order_page(client, trip)


# --- who a greeter is paid and how much (Task 12) ------------------------------------------


def _billed(greeter, *, status="draft", expected=None):
    from apps.payments.models import AffiliatePayable

    return AffiliatePayable.objects.create(
        greeter=greeter,
        status=status,
        expected_amount=greeter.pay_amount if expected is None else Decimal(expected),
    )


def test_parse_reads_the_vendor_and_pay():
    from apps.vendors.factories import VendorFactory

    vendor = VendorFactory()
    [row] = _parse(_row(vendor=vendor.pk, payAmount="60.50"))

    assert row["vendor_id"] == vendor.pk
    assert row["pay_amount"] == Decimal("60.50")


def test_parse_takes_a_blank_vendor_as_nobody():
    [row] = _parse(_row(vendor="", payAmount=0))

    assert row["vendor_id"] is None
    assert row["pay_amount"] == Decimal("0")


def test_parse_leaves_pay_alone_when_the_keys_are_absent():
    [row] = _parse(_row())

    assert "vendor_id" not in row
    assert "pay_amount" not in row


@pytest.mark.parametrize(
    "over, says",
    [
        ({"vendor": 999999999, "payAmount": 10}, "vendor"),
        ({"vendor": "abc", "payAmount": 10}, "vendor"),
        ({"vendor": "", "payAmount": 10}, "paid to"),
        ({"vendor": "", "payAmount": -1}, "negative"),
        ({"vendor": "", "payAmount": "100000000"}, "too large"),
    ],
    ids=["unknown-vendor", "garbled-vendor", "pay-without-vendor", "negative", "too-large"],
)
def test_a_bad_vendor_or_pay_is_refused(over, says):
    from apps.reservations.drafts import DraftError

    with pytest.raises(DraftError, match=says):
        _parse(_row(**over))


def test_the_editor_saves_and_reloads_who_is_paid():
    from apps.reservations.drafts import save_reservation_from_draft
    from apps.reservations.editor import reservation_draft
    from apps.vendors.factories import VendorFactory

    vendor = VendorFactory(name="Meet & Greet Co")
    trip = ReservationFactory()
    draft = reservation_draft(trip)
    draft["greeters"] = [_row(vendor=vendor.pk, payAmount=45)]
    save_reservation_from_draft(trip.lead, draft, instance=trip)

    [g] = reservation_draft(Reservation.objects.get(pk=trip.pk))["greeters"]
    assert (g["vendor"], g["vendorName"], g["payAmount"]) == (vendor.pk, "Meet & Greet Co", 45.0)
    assert (g["billed"], g["payLocked"]) == (False, False)


def test_the_editor_draft_says_when_the_greeter_is_billed_and_when_its_pay_is_locked():
    from apps.reservations.editor import reservation_draft

    greeter = GreeterFactory(paid=True)
    _billed(greeter, status="approved")

    [g] = reservation_draft(greeter.reservation)["greeters"]
    assert (g["billed"], g["payLocked"]) == (True, True)


def test_a_billed_trip_greeters_vendor_cannot_change_or_be_cleared():
    from apps.reservations import greeters
    from apps.reservations.drafts import DraftError
    from apps.vendors.factories import VendorFactory

    greeter = GreeterFactory(paid=True)
    _billed(greeter)
    trip = greeter.reservation
    for vendor, pay in ((VendorFactory().pk, 60), ("", 0)):
        with pytest.raises(DraftError, match="vendor bill"):
            greeters.replace_trip_greeters(
                trip, _parse(_row(id=greeter.pk, vendor=vendor, payAmount=pay)), user=None
            )
    greeter.refresh_from_db()
    assert greeter.vendor_id is not None


def test_a_billed_trip_greeter_saves_unchanged_and_its_draft_bill_follows_the_pay():
    from apps.reservations import greeters

    greeter = GreeterFactory(paid=True)
    payable = _billed(greeter)

    greeters.replace_trip_greeters(
        greeter.reservation,
        _parse(_row(id=greeter.pk, vendor=greeter.vendor_id, payAmount="75.25")),
        user=None,
    )

    payable.refresh_from_db()
    assert payable.expected_amount == Decimal("75.25")
    assert payable.greeter.vendor_id == greeter.vendor_id


def test_an_approved_bill_locks_the_greeters_pay():
    from apps.reservations import greeters
    from apps.reservations.drafts import DraftError

    greeter = GreeterFactory(paid=True)
    payable = _billed(greeter, status="approved")
    row = _row(id=greeter.pk, vendor=greeter.vendor_id, payAmount=90)

    with pytest.raises(DraftError, match="approved"):
        greeters.replace_trip_greeters(greeter.reservation, _parse(row), user=None)

    # The same pay saves: only a change is refused.
    greeters.replace_trip_greeters(greeter.reservation, _parse(dict(row, payAmount=60)), user=None)
    payable.refresh_from_db()
    assert payable.expected_amount == Decimal("60.00")


def test_an_order_greeter_takes_a_vendor_and_pay_and_its_bill_follows_the_rules():
    from apps.reservations import greeters
    from apps.vendors.factories import VendorFactory

    trip = ReservationFactory(pickup_date=date(2026, 9, 8), pickup_time=time(9, 0))
    vendor = VendorFactory()
    greeter = greeters.add_order_greeter(
        trip.lead, _row(vendor=vendor.pk, payAmount="40"), user=None
    )
    assert (greeter.vendor_id, greeter.pay_amount) == (vendor.pk, Decimal("40.00"))

    payable = _billed(greeter)
    greeters.update_greeter(greeter, _row(vendor=vendor.pk, payAmount="55"), user=None)
    payable.refresh_from_db()
    assert payable.expected_amount == Decimal("55.00")

    with pytest.raises(greeters.GreeterRefused, match="vendor bill"):
        greeters.update_greeter(greeter, _row(vendor="", payAmount=0), user=None)
    payable.status = "approved"
    payable.save()
    with pytest.raises(greeters.GreeterRefused, match="approved"):
        greeters.update_greeter(greeter, _row(vendor=vendor.pk, payAmount="70"), user=None)


# --- what we keep -----------------------------------------------------------------------


def _priced_trip():
    return ReservationFactory(
        rate=Decimal("100"), hours=Decimal("2"), min_hours=0, affiliate_cost=Decimal("120")
    )


def test_vendor_pay_never_includes_a_greeter():
    trip = _priced_trip()
    before = trip.vendor_pay
    GreeterFactory(reservation=trip, lead=trip.lead, amount=Decimal("80"), paid=True)
    trip.cost_ratio_pct = Decimal("50")
    trip.affiliate_cost = 0
    trip.save()
    trip = Reservation.objects.get(pk=trip.pk)

    assert before == Decimal("120.00")
    assert trip.vendor_pay == Decimal("100.00")  # 50% of the $200 subtotal, not of $280


def test_a_trip_greeters_pay_is_a_cost_of_the_trip():
    trip = _priced_trip()
    GreeterFactory(reservation=trip, lead=trip.lead, amount=Decimal("80"), paid=True)
    GreeterFactory(reservation=trip, lead=trip.lead, amount=Decimal("30"))  # in-house, unpaid
    trip = Reservation.objects.get(pk=trip.pk)

    assert trip.greeter_pay == Decimal("60.00")
    # Base 200 + greeters 110, less vendor 120 and greeter pay 60.
    assert trip.quoted_profit == Decimal("130.00")
    assert trip.quoted_margin_pct == Decimal("41.94")  # 130 / 310


def test_the_dispatch_margin_takes_off_the_greeters_pay():
    from apps.dispatch.factories import AssignmentFactory

    trip = _priced_trip()
    GreeterFactory(reservation=trip, lead=trip.lead, amount=Decimal("80"), paid=True)
    trip = Reservation.objects.get(pk=trip.pk)
    assignment = AssignmentFactory(reservation=trip, payout=Decimal("150"))

    assert assignment.margin == trip.line_total - Decimal("150") - Decimal("60")


def test_an_order_greeter_keeps_its_price_less_its_pay():
    greeter = GreeterFactory(order_level=True, amount=Decimal("100"), paid=True)

    assert greeter.margin == Decimal("40.00")


def test_the_dispatch_drawer_shows_the_trips_greeter_pay_with_the_payout(client):
    from django.urls import reverse

    from apps.accounts.factories import UserFactory
    from apps.accounts.models import User
    from apps.dispatch import services
    from apps.vendors.factories import VendorFactory

    trip = _priced_trip()
    GreeterFactory(reservation=trip, lead=trip.lead, amount=Decimal("80"), paid=True)
    trip.lead.status = "booked"
    trip.lead.save()
    services.assign_direct(trip, VendorFactory(), payout=Decimal("100.00"))
    client.force_login(UserFactory(role=User.Role.OWNER_ADMIN))

    body = client.get(reverse("dispatch_assign_panel", args=[trip.pk])).content.decode()

    pay = body[body.index("data-greeter-pay") :]
    assert "Greeter pay" in pay[:200] and "$60.00" in pay[:300]


def test_the_greeter_form_picks_the_vendor_with_the_searchable_select(client):
    from django.urls import reverse

    from apps.accounts.factories import UserFactory
    from apps.vendors.factories import VendorFactory

    VendorFactory(name="Meet & Greet Co")
    VendorFactory(name="Gone Greeters", status="inactive")
    trip = ReservationFactory()
    GreeterFactory(order_level=True, lead=trip.lead)
    trip.lead.status = "booked"
    trip.lead.save()
    client.force_login(UserFactory())  # no payments access: pay is shown like vendor pay

    body = client.get(reverse("order_detail", args=[trip.lead.pk])).content.decode()

    row = body[body.index("data-greeter-pay-row") :]
    select = row[row.index("<select") : row.index("</select>")]
    assert 'name="greeter_vendor"' in select and "data-tom" in select
    assert "Meet &amp; Greet Co" in select
    assert "Gone Greeters" not in select
    assert 'aria-label="Greeter pay"' in row


# --- polish round (Task 12 review) ----------------------------------------------------------


def test_pay_without_a_saved_vendor_is_refused_when_the_vendor_is_not_posted():
    from apps.reservations import greeters
    from apps.reservations.drafts import DraftError

    greeter = GreeterFactory()  # nobody to pay
    row = _row(id=greeter.pk, payAmount=40)  # no "vendor" key at all

    with pytest.raises(DraftError, match="Pick who greeter 1 is paid to"):
        greeters.replace_trip_greeters(greeter.reservation, _parse(row), user=None)
    order_greeter = GreeterFactory(order_level=True)
    with pytest.raises(greeters.GreeterRefused, match="Pick who this greeter is paid to"):
        greeters.update_greeter(order_greeter, _row(payAmount=40), user=None)


def test_pay_with_a_saved_vendor_saves_when_the_vendor_is_not_posted():
    from apps.reservations import greeters

    greeter = GreeterFactory(paid=True)
    greeters.replace_trip_greeters(
        greeter.reservation, _parse(_row(id=greeter.pk, payAmount=45)), user=None
    )

    greeter.refresh_from_db()
    assert greeter.pay_amount == Decimal("45.00") and greeter.vendor_id is not None


@pytest.mark.parametrize("level", ["trip", "order"])
def test_pay_set_to_zero_removes_a_draft_bill_with_no_invoice(level):
    from apps.payments.models import AffiliatePayable
    from apps.reservations import greeters

    greeter = GreeterFactory(paid=True, order_level=level == "order")
    _billed(greeter)
    row = _row(id=greeter.pk, vendor=greeter.vendor_id, payAmount=0)
    if level == "trip":
        greeters.replace_trip_greeters(greeter.reservation, _parse(row), user=None)
    else:
        greeters.update_greeter(Greeter.objects.get(pk=greeter.pk), row, user=None)

    assert not AffiliatePayable.objects.filter(greeter=greeter).exists()
    greeter.refresh_from_db()
    assert greeter.pay_amount == 0


def test_pay_cannot_go_to_zero_once_the_vendors_invoice_is_in():
    from apps.reservations import greeters
    from apps.reservations.drafts import DraftError

    greeter = GreeterFactory(paid=True)
    payable = _billed(greeter)
    payable.invoice_number, payable.invoice_amount = "G-1", Decimal("60")
    payable.save()
    row = _row(id=greeter.pk, vendor=greeter.vendor_id, payAmount=0)

    with pytest.raises(DraftError, match="invoice"):
        greeters.replace_trip_greeters(greeter.reservation, _parse(row), user=None)
    payable.refresh_from_db()
    assert payable.expected_amount == Decimal("60.00")


def test_a_no_payments_user_cannot_change_a_billed_greeters_vendor_through_the_endpoint(client):
    import json

    from django.urls import reverse

    from apps.accounts.factories import UserFactory
    from apps.vendors.factories import VendorFactory

    greeter = GreeterFactory(paid=True, order_level=True)
    greeter.lead.status = "booked"
    greeter.lead.save()
    ReservationFactory(lead=greeter.lead)
    _billed(greeter)
    before = greeter.vendor_id
    client.force_login(UserFactory())  # an agent without payments access

    res = client.post(
        reverse("order_greeter_update", args=[greeter.pk]),
        json.dumps(_row(vendor=VendorFactory().pk, payAmount=60)),
        content_type="application/json",
    )

    assert res.status_code == 400
    assert (
        res.json()["error"] == "This greeter is on a vendor bill, so who it's paid to can't change."
    )
    greeter.refresh_from_db()
    assert greeter.vendor_id == before


def test_a_billed_greeters_vendor_reads_as_a_labelled_read_only_field(client):
    trip = ReservationFactory()
    _billed(GreeterFactory(order_level=True, lead=trip.lead, paid=True))

    body = _order_page(client, trip)

    row = body[body.index("data-greeter-pay-row") :]
    row = row[: row.index("Bill approved.")]
    assert "readonly" in row
    assert 'aria-label="Greeter paid to"' in row
    assert "aria-describedby" in row


def test_the_vendor_picker_says_where_to_add_a_vendor_when_there_are_none(client):
    from django.urls import reverse

    trip = ReservationFactory()
    GreeterFactory(order_level=True, lead=trip.lead)

    body = _order_page(client, trip)

    row = body[body.index("data-greeter-pay-row") :]
    assert "data-no-greeter-vendors" in row
    assert reverse("vendor_list") in row[: row.index("Bill approved.")]


def test_the_vendor_picker_has_no_empty_hint_with_vendors(client):
    from apps.vendors.factories import VendorFactory

    VendorFactory()
    trip = ReservationFactory()
    GreeterFactory(order_level=True, lead=trip.lead)

    assert "data-no-greeter-vendors" not in _order_page(client, trip)


def test_the_dispatch_drawer_reads_the_trips_greeters_once(client):
    from django.db import connection
    from django.test.utils import CaptureQueriesContext
    from django.urls import reverse

    from apps.accounts.factories import UserFactory
    from apps.accounts.models import User
    from apps.dispatch import services
    from apps.vendors.factories import VendorFactory

    trip = _priced_trip()
    GreeterFactory(reservation=trip, lead=trip.lead, amount=Decimal("80"), paid=True)
    trip.lead.status = "booked"
    trip.lead.save()
    services.assign_direct(trip, VendorFactory(), payout=Decimal("100.00"))
    client.force_login(UserFactory(role=User.Role.OWNER_ADMIN))

    with CaptureQueriesContext(connection) as seen:
        body = client.get(reverse("dispatch_assign_panel", args=[trip.pk])).content.decode()

    on_trip = f"`reservations_greeter`.`reservation_id` IN ({trip.pk})"
    alone = f"`reservations_greeter`.`reservation_id` = {trip.pk}"
    trip_reads = [q for q in seen if on_trip in q["sql"] or alone in q["sql"]]
    assert len(trip_reads) == 1  # the prefetch; pay and margin reuse it
    margin = body[body.index(">Margin<") :]
    assert "$" in margin[:200]
