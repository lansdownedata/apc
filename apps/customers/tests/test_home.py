"""Home, `/account/`: the next trip, what is waiting on the customer, and what is coming up."""

import re
from datetime import datetime, time, timedelta
from decimal import Decimal
from unittest.mock import patch
from zoneinfo import ZoneInfo

import pytest
from django.urls import NoReverseMatch, resolve, reverse
from django.utils import timezone

from apps.addresses.factories import AirlineFactory, AirportFactory
from apps.billing.factories import AccountGroupFactory
from apps.customers import home, selectors
from apps.customers.factories import CustomerAccountFactory
from apps.leads import services as lead_services
from apps.leads.factories import VehicleTypeFactory
from apps.leads.models import Lead
from apps.payments import ledger
from apps.payments.factories import ChargeFactory, PaymentPlanFactory
from apps.payments.models import Charge, JournalEntry, PaymentPlan
from apps.payments.trip_money import money_for
from apps.reservations.factories import FlightFactory, HourlyReservationFactory
from apps.reservations.models import Reservation, Stop

pytestmark = pytest.mark.django_db

S = Reservation.TripStatus
HOME = "/account/"
LA = ZoneInfo("America/Los_Angeles")


def _day(days: int):
    return timezone.localdate() + timedelta(days=days)


def _quote(account, make_trip, days: int = 20, **kw) -> Reservation:
    kw.setdefault("lead__quote_expires_at", timezone.now() + timedelta(days=10))
    return make_trip(
        account,
        lead__status=Lead.Status.QUOTED,
        pickup_date=_day(days),
        pickup_time=time(9, 0),
        **kw,
    )


def _paid_plan(lead: Lead, **kw) -> PaymentPlan:
    """Deposit paid; the balance is the cron's to take from the saved card."""
    return PaymentPlanFactory(
        lead=lead,
        quote_total=lead.quote_total,
        deposit_status=PaymentPlan.DepositStatus.PAID,
        balance_status=PaymentPlan.BalanceStatus.SCHEDULED,
        stripe_payment_method_id="pm_saved",
        **kw,
    )


def _confirmed(account, make_trip, days: int = 40, **kw) -> Reservation:
    trip = make_trip(
        account,
        lead__status=Lead.Status.BOOKED,
        trip_status=kw.pop("trip_status", S.UNASSIGNED),
        pickup_date=_day(days),
        pickup_time=time(9, 10),
        **kw,
    )
    _paid_plan(trip.lead)
    return trip


def _direct_booking(account, make_trip, days: int = 40) -> Lead:
    """Booked by staff with no payment: the 50% deposit is still owed."""
    trip = make_trip(account, lead__status=Lead.Status.NEW, pickup_date=_day(days))
    lead_services.book_lead(trip.lead)
    return trip.lead


def _collect(lead: Lead, amount: Decimal) -> None:
    ledger.post_capture(
        lead=lead,
        amount=amount,
        kind=JournalEntry.Kind.DEPOSIT_CAPTURED,
        idempotency_key=f"seed-{lead.pk}-{amount}",
    )


def _page(client) -> str:
    response = client.get(HOME)
    assert response.status_code == 200
    return response.content.decode()


def _pay_target(url: str) -> tuple[str, int]:
    """(route name, lead pk) of a pay link. The token is timestamped, so a second one made
    in the test can differ from the page's by a second; read it back instead."""
    match = resolve(url)
    return match.url_name, lead_services.read_deposit_token(match.kwargs["token"]).pk


def _trips_route() -> str | None:
    try:
        return reverse("customers:trips")
    except NoReverseMatch:
        return None


# --- layout ----------------------------------------------------------------------------


def test_home_shows_next_trip_then_waiting_then_upcoming(account, client_as, make_trip):
    confirmed = _confirmed(account, make_trip, days=3)
    quote = _quote(account, make_trip, days=20)
    request = make_trip(account, lead__status=Lead.Status.NEW, pickup_date=_day(50))

    data = home.home(account)
    assert data["next_trip"]["pk"] == confirmed.pk
    assert [row["pk"] for row in data["waiting"]] == [quote.pk]
    assert [row["pk"] for row in data["upcoming"]] == [confirmed.pk, request.pk]

    body = _page(client_as(account))
    order = [body.index(text) for text in ("Your next trip", "Waiting on you", "Upcoming")]
    assert order == sorted(order)
    assert "Request received" in body
    assert "We&#x27;re preparing your quote." in body


def test_waiting_section_absent_when_empty(account, client_as, make_trip):
    _confirmed(account, make_trip)

    assert home.home(account)["waiting"] == []
    assert "Waiting on you" not in _page(client_as(account))


def test_quote_ready_links_to_quote_page_for_that_lead(account, client_as, make_trip):
    one = _quote(account, make_trip, days=30)
    two = _quote(account, make_trip, days=10)
    make_trip(account, lead=two.lead, pickup_date=_day(12))  # a second trip, same quote
    _quote(account, make_trip, lead__quote_expires_at=timezone.now() - timedelta(days=1))
    make_trip(account, lead__status=Lead.Status.ENGAGED)  # their deposit is already held

    waiting = home.home(account)["waiting"]

    assert [row["pk"] for row in waiting] == [two.pk, one.pk]  # one row per quote
    for row, trip in zip(waiting, (two, one), strict=True):
        assert _pay_target(row["action_url"]) == ("quote_page", trip.lead_id)
        assert row["action_label"] == "Review and pay"
        assert row["amount"] == trip.lead.quote_total
    client = client_as(account)
    body = _page(client)
    assert "Review and pay" in body
    for row in waiting:
        assert client.get(row["action_url"]).status_code == 200


def test_booked_order_with_money_owed_waits_with_pay_now(account, client_as, make_trip):
    unpaid_deposit = _direct_booking(account, make_trip, days=40)
    failed = _confirmed(account, make_trip, days=20).lead
    failed.payment.balance_status = PaymentPlan.BalanceStatus.FAILED
    failed.payment.save(update_fields=["balance_status"])
    _collect(failed, failed.payment.deposit_amount)

    waiting = home.home(account)["waiting"]

    assert [row["lead"] for row in waiting] == [failed.pk, unpaid_deposit.pk]
    assert [row["amount"] for row in waiting] == [
        failed.quote_total - failed.payment.deposit_amount,
        unpaid_deposit.payment.deposit_amount,
    ]
    client = client_as(account)
    assert "Pay now" in _page(client)
    for row, lead in zip(waiting, (failed, unpaid_deposit), strict=True):
        assert row["action_label"] == "Pay now"
        assert _pay_target(row["action_url"]) == ("quote_pay", lead.pk)
        assert client.get(row["action_url"]).status_code == 200


def test_a_trip_pay_link_waits_with_pay_now(account, client_as, make_trip):
    trip = _confirmed(account, make_trip, days=40)
    _collect(trip.lead, trip.lead.payment.deposit_amount)
    owed = money_for(trip).difference
    ChargeFactory(
        plan=trip.lead.payment,
        kind=Charge.Kind.TRIP,
        status=Charge.Status.PENDING,
        amount=owed,
        reservation=trip,
        stripe_client_secret="pi_1_secret",
    )

    [row] = home.home(account)["waiting"]

    assert (row["lead"], row["action_label"], row["amount"]) == (trip.lead_id, "Pay now", owed)
    assert client_as(account).get(row["action_url"]).status_code == 200


def test_orders_the_cron_will_collect_are_not_waiting(account, make_trip):
    _confirmed(account, make_trip, days=40)  # balance taken from the card in ten days
    on_account = _direct_booking(account, make_trip)
    on_account.billing_group = AccountGroupFactory()
    on_account.save(update_fields=["billing_group"])
    paid_up = _direct_booking(account, make_trip)
    _collect(paid_up, paid_up.quote_total)

    assert home.home(account)["waiting"] == []


# --- the next trip ---------------------------------------------------------------------


def test_next_trip_is_the_soonest_confirmed_or_later(account, make_trip):
    make_trip(account, lead__status=Lead.Status.NEW, pickup_date=_day(1))
    make_trip(account, lead__status=Lead.Status.ENGAGED, pickup_date=_day(2))
    _quote(account, make_trip, days=3)
    later = _confirmed(account, make_trip, days=30)
    sooner = _confirmed(account, make_trip, days=9, trip_status=S.DISPATCHED)

    assert home.home(account)["next_trip"]["pk"] == sooner.pk
    assert home.home(account)["next_trip"]["label"] == "Driver assigned"
    sooner.trip_status = S.DONE
    sooner.save(update_fields=["trip_status"])
    assert home.home(account)["next_trip"]["pk"] == later.pk


def test_a_confirmed_trip_left_open_after_its_day_is_past_not_upcoming(
    account, client_as, make_trip
):
    stale = _confirmed(account, make_trip, days=-1)
    ahead = _confirmed(account, make_trip, days=5)

    data = home.home(account)
    assert data["next_trip"]["pk"] == ahead.pk
    assert [row["pk"] for row in data["upcoming"]] == [ahead.pk]
    assert data["history_banner"] == 1

    client = client_as(account)
    upcoming = client.get("/account/trips/", {"tab": "upcoming"}).context["groups"]
    assert [row["pk"] for group in upcoming for row in group["rows"]] == [ahead.pk]
    [past] = client.get("/account/trips/", {"tab": "past"}).context["groups"]
    assert [(row["pk"], row["label"]) for row in past["rows"]] == [(stale.pk, "Confirmed")]


def test_a_trip_under_way_stays_next_after_midnight(account, make_trip):
    running = _confirmed(account, make_trip, days=-1, trip_status=S.CUSTOMER_IN_CAR)
    _confirmed(account, make_trip, days=5)

    assert home.home(account)["next_trip"]["pk"] == running.pk


def test_no_next_trip_before_anything_is_confirmed(account, client_as, make_trip):
    make_trip(account, lead__status=Lead.Status.ENGAGED, pickup_date=_day(2))

    assert home.home(account)["next_trip"] is None
    body = _page(client_as(account))
    assert "Your next trip" not in body
    assert "Confirming" in body


def test_next_trip_summary_and_its_own_zone(account, client_as, make_trip):
    lax = AirportFactory(iata="LAX", city="Los Angeles", timezone="America/Los_Angeles")
    trip = _confirmed(
        account,
        make_trip,
        days=12,
        vehicle=VehicleTypeFactory(name="Executive SUV"),
        passengers=2,
        pickup_timezone="America/Los_Angeles",
        stops=[],
    )
    american = AirlineFactory(iata="AA", name="American Airlines")
    flight = FlightFactory(
        airline=american,
        flight_number="2114",
        airport=lax,
        flight_date=trip.pickup_date,
        scheduled_at=datetime.combine(trip.pickup_date, time(8, 52), tzinfo=LA),
    )
    Stop.objects.create(
        reservation=trip,
        sequence=0,
        address="1 World Way",
        airport=lax,
        airline=american,
        flight_number="2114",
        flight=flight,
    )
    Stop.objects.create(reservation=trip, sequence=1, address="1 Main St, Santa Monica, CA")

    next_trip = home.home(account)["next_trip"]

    # The flight's time in the airport's zone, named: never the viewer's.
    arriving = f"arriving 8:52 AM {next_trip['zone']}"
    assert (
        next_trip["summary"] == f"Executive SUV, 2 passengers. Meeting flight AA 2114, {arriving}."
    )
    assert next_trip["zone"] in ("PST", "PDT")  # the pickup's zone, not the viewer's
    body = re.sub(r"\s+", " ", re.sub(r"<[^>]+>", "", _page(client_as(account))))
    assert f"at 9:10 AM {next_trip['zone']}" in body


# --- history banner, money, empty -------------------------------------------------------


def test_history_banner_shows_once(account, client_as, make_trip):
    for days in (-90, -60):
        make_trip(
            account, lead__status=Lead.Status.BOOKED, trip_status=S.DONE, pickup_date=_day(days)
        )
    client = client_as(account)

    assert home.home(account)["history_banner"] == 2
    first = _page(client)
    assert "added" in first and "2 past trips" in first
    assert "added" not in _page(client)
    account.refresh_from_db()
    assert account.history_banner_seen_at is not None
    assert home.home(account)["history_banner"] is None


def test_no_history_banner_for_a_trip_completed_after_the_first_visit(
    account, client_as, make_trip
):
    trip = _confirmed(account, make_trip, days=1)
    client = client_as(account)

    assert "added" not in _page(client)
    account.refresh_from_db()
    assert account.history_banner_seen_at is not None  # first visit: nothing was found
    trip.trip_status = S.DONE
    trip.save(update_fields=["trip_status"])

    assert "added" not in _page(client)  # a portal trip, not history we found


def test_home_has_no_dollar_total(account, client_as, make_trip):
    _confirmed(account, make_trip, days=5)
    _confirmed(account, make_trip, days=-5, trip_status=S.DONE)
    make_trip(account, factory=HourlyReservationFactory, lead__status=Lead.Status.NEW)

    body = _page(client_as(account))
    assert not re.search(r"\$\s*\d", body)  # no amount at all; the shell's `$store` stays
    assert "Trip history and receipts" in body or _trips_route() is None


def test_empty_account_invites_a_first_request(account, client_as):
    body = _page(client_as(account))

    assert "No trips yet" in body
    assert "Request your first trip" in body
    assert "Waiting on you" not in body and "Your next trip" not in body


def test_only_past_trips_says_nothing_is_coming_up(account, client_as, make_trip):
    make_trip(account, lead__status=Lead.Status.BOOKED, trip_status=S.DONE, pickup_date=_day(-9))

    body = _page(client_as(account))
    assert "No trips coming up." in body
    assert "No trips yet" not in body


def test_another_customers_trips_never_show(account, client_as, make_trip):
    theirs = _quote(CustomerAccountFactory(), make_trip)

    data = home.home(account)
    assert data["waiting"] == [] and data["upcoming"] == [] and data["next_trip"] is None
    assert theirs.lead.quote_no not in _page(client_as(account))


def test_nav_shows_home_and_history_link_only_with_a_trips_route(account, client_as, make_trip):
    _confirmed(account, make_trip)

    body = _page(client_as(account))
    assert 'aria-current="page"' in body and ">Home</a>" in body
    # Task 6 adds `customers:trips`; the link then appears with no change here.
    assert ("Trip history and receipts" in body) is (_trips_route() is not None)


# --- cost --------------------------------------------------------------------------------


# Session, account, last seen; the trips ahead; finished orders that may owe; the asked
# orders' trips; open trip pay links; the shown rows' stops and passengers; deposits held;
# the next trip's open requests; the orders' charges, for the balance date; the orders'
# own greeters, for their total (measured: 13).
HOME_QUERIES = 13
# The first visit also counts the past trips for the banner and stamps it seen.
FIRST_VISIT_QUERIES = 2
# `payments.services.pay_state` reads the ledger: about 11 queries for each order it is asked.
PAY_CHECK_QUERIES = 11


def test_home_query_count(account, client_as, make_trips, django_assert_max_num_queries):
    make_trips(account, 25)
    client = client_as(account)

    with django_assert_max_num_queries(HOME_QUERIES + FIRST_VISIT_QUERIES):
        response = client.get(HOME)
    assert response.status_code == 200
    assert len(response.context["upcoming"]) > 5
    with django_assert_max_num_queries(HOME_QUERIES):
        assert client.get(HOME).status_code == 200


def _finished(account, make_trip, n: int, **kw) -> list[Reservation]:
    """`n` completed trips, each on its own booked order paid in full."""
    trips = []
    for i in range(n):
        trip = make_trip(
            account,
            lead__status=Lead.Status.BOOKED,
            trip_status=S.DONE,
            pickup_date=_day(-10 - i),
            pickup_time=time(9, 0),
            **kw,
        )
        PaymentPlanFactory(
            lead=trip.lead,
            quote_total=trip.line_total,
            deposit_status=PaymentPlan.DepositStatus.PAID,
            balance_status=PaymentPlan.BalanceStatus.PAID,
            stripe_payment_method_id="pm_saved",
        )
        trips.append(trip)
    return trips


def _reads(queries: list[dict], table: str) -> list[str]:
    return [q["sql"] for q in queries if f"FROM `{table}`" in q["sql"]]


def test_home_never_loads_a_finished_history(
    account, client_as, make_trip, django_assert_max_num_queries
):
    ahead = _confirmed(account, make_trip, days=5)
    past = _finished(account, make_trip, 6)
    client = client_as(account)
    client.get(HOME)  # the first visit: the banner is behind us

    with django_assert_max_num_queries(HOME_QUERIES) as few:
        client.get(HOME)
    past += _finished(account, make_trip, 30)
    with django_assert_max_num_queries(HOME_QUERIES) as many:
        response = client.get(HOME)

    assert len(many.captured_queries) == len(few.captured_queries)
    assert [row["pk"] for row in response.context["upcoming"]] == [ahead.pk]
    for captured in (few, many):
        sql = " ".join(
            q["sql"]
            for q in captured.captured_queries
            if "FROM `reservations_reservation`" in q["sql"] or "FROM `leads_lead`" in q["sql"]
        )
        asked = {int(n) for ids in re.findall(r"IN \(([\d, ]+)\)", sql) for n in ids.split(",")}
        # No query asks for a finished trip or its order by id: they were never loaded.
        assert asked and asked.isdisjoint({t.pk for t in past} | {t.lead_id for t in past})


def test_home_query_count_with_owing_orders(
    account, client_as, make_trips, make_trip, django_assert_max_num_queries
):
    make_trips(account, 25)
    owing = [_direct_booking(account, make_trip, days=10 + i) for i in range(3)]
    client = client_as(account)

    with django_assert_max_num_queries(HOME_QUERIES + FIRST_VISIT_QUERIES + 3 * PAY_CHECK_QUERIES):
        response = client.get(HOME)
    assert {row["lead"] for row in response.context["waiting"]} >= {lead.pk for lead in owing}


def test_only_the_soonest_orders_that_may_owe_are_priced(
    account, client_as, make_trip, django_assert_max_num_queries
):
    leads = [_direct_booking(account, make_trip, days=70 - 10 * i) for i in range(7)]
    soonest = {lead.pk for lead in leads[-selectors.WAITING_PAY_CHECKS :]}
    client = client_as(account)

    with patch.object(selectors, "pay_state", wraps=selectors.pay_state) as pay_state:
        with django_assert_max_num_queries(
            HOME_QUERIES + FIRST_VISIT_QUERIES + selectors.WAITING_PAY_CHECKS * PAY_CHECK_QUERIES
        ):
            response = client.get(HOME)

    assert selectors.WAITING_PAY_CHECKS == 5
    assert {call.args[0].pk for call in pay_state.call_args_list} == soonest
    assert {row["lead"] for row in response.context["waiting"]} == soonest


def test_home_loads_stops_for_the_rows_it_shows_not_the_history(
    account, make_trip, django_assert_max_num_queries
):
    today = timezone.localdate()
    past = [
        make_trip(
            account,
            lead__status=Lead.Status.BOOKED,
            trip_status=Reservation.TripStatus.DONE,
            pickup_date=today - timedelta(days=10 + i),
        )
        for i in range(8)
    ]
    ahead = make_trip(
        account,
        lead__status=Lead.Status.BOOKED,
        trip_status=Reservation.TripStatus.UNASSIGNED,
        pickup_date=today + timedelta(days=5),
        pickup_time=time(9, 0),
    )

    with django_assert_max_num_queries(HOME_QUERIES) as captured:
        data = home.home(account)

    assert data["next_trip"]["pk"] == ahead.pk
    reads = [q["sql"] for q in captured.captured_queries if "FROM `reservations_stop`" in q["sql"]]
    assert reads
    asked = {int(pk) for sql in reads for pk in re.findall(r"\d+", sql.split(" IN (")[1])}
    assert ahead.pk in asked
    assert asked.isdisjoint(trip.pk for trip in past)


# --- an order with nothing ahead that still owes -------------------------------------------


def _finished_order(account, make_trip, days: int = -20) -> Lead:
    """A direct booking whose only trip is done: nothing ahead, the deposit never paid."""
    trip = make_trip(
        account, lead__status=Lead.Status.NEW, pickup_date=_day(days), pickup_time=time(9, 0)
    )
    lead_services.book_lead(trip.lead)
    trip.trip_status = S.DONE
    trip.save(update_fields=["trip_status"])
    return trip.lead


def test_a_finished_order_with_an_unpaid_deposit_still_waits(account, client_as, make_trip):
    owing = _finished_order(account, make_trip)
    _confirmed(account, make_trip, days=5)
    _finished(account, make_trip, 3)

    [row] = home.home(account)["waiting"]

    assert (row["lead"], row["action_label"], row["note"]) == (owing.pk, "Pay now", "Payment due")
    assert row["amount"] == owing.payment.deposit_amount
    assert row["pk"] == owing.reservations.get().pk
    assert "Pay now" in _page(client_as(account))


def test_a_finished_order_with_a_failed_balance_still_waits(account, make_trip):
    lead = _finished_order(account, make_trip)
    _collect(lead, lead.payment.deposit_amount)
    plan = lead.payment
    plan.deposit_status = PaymentPlan.DepositStatus.PAID
    plan.balance_status = PaymentPlan.BalanceStatus.FAILED
    plan.stripe_payment_method_id = "pm_saved"
    plan.save(update_fields=["deposit_status", "balance_status", "stripe_payment_method_id"])

    [row] = home.home(account)["waiting"]

    assert (row["lead"], row["action_label"]) == (lead.pk, "Pay now")
    assert row["amount"] == lead.quote_total - plan.deposit_amount


def test_a_finished_order_with_a_due_balance_and_no_saved_card_still_waits(account, make_trip):
    lead = _finished_order(account, make_trip)
    _collect(lead, lead.payment.deposit_amount)
    plan = lead.payment
    plan.deposit_status = PaymentPlan.DepositStatus.PAID
    plan.save(update_fields=["deposit_status"])
    assert plan.stripe_payment_method_id == "" and plan.balance_due_now

    [row] = home.home(account)["waiting"]

    assert (row["lead"], row["action_label"]) == (lead.pk, "Pay now")


def test_a_finished_order_with_an_open_trip_pay_link_still_waits(account, make_trip):
    [trip] = _finished(account, make_trip, 1)
    _collect(trip.lead, trip.lead.payment.deposit_amount)
    owed = money_for(trip).difference
    ChargeFactory(
        plan=trip.lead.payment,
        kind=Charge.Kind.TRIP,
        status=Charge.Status.PENDING,
        amount=owed,
        reservation=trip,
        stripe_client_secret="pi_1_secret",
    )

    [row] = home.home(account)["waiting"]

    assert (row["lead"], row["action_label"], row["amount"]) == (trip.lead_id, "Pay now", owed)


def test_finished_orders_that_owe_nothing_do_not_wait(account, make_trip):
    _finished(account, make_trip, 4)  # paid in full
    on_account = _finished_order(account, make_trip)
    on_account.billing_group = AccountGroupFactory()
    on_account.save(update_fields=["billing_group"])
    theirs = _finished_order(CustomerAccountFactory(), make_trip)

    data = home.home(account)

    assert data["waiting"] == [] and data["has_trips"] is True
    assert theirs.pk not in {row.get("lead") for row in data["waiting"]}


def test_a_finished_wedding_order_that_owes_never_waits(account, make_trip):
    """Outside the scope, so not on Home, however its plan reads."""
    wedding = _finished_order(account, make_trip)
    trip = wedding.reservations.get()
    trip.source_leg_id = "early-out"
    trip.save(update_fields=["source_leg_id"])
    owing = _finished_order(account, make_trip, days=-40)

    assert [row["lead"] for row in home.home(account)["waiting"]] == [owing.pk]


def test_orders_ahead_are_priced_before_finished_ones(account, make_trip):
    behind = [_finished_order(account, make_trip, days=-30 - i) for i in range(3)]
    ahead = [_direct_booking(account, make_trip, days=10 + i) for i in range(4)]

    with patch.object(selectors, "pay_state", wraps=selectors.pay_state) as pay_state:
        waiting = home.home(account)["waiting"]

    asked = [call.args[0].pk for call in pay_state.call_args_list]
    assert asked == [lead.pk for lead in ahead] + [behind[-1].pk]  # the oldest finished one
    # Shown soonest first, so the finished order's old trip leads.
    assert [row["lead"] for row in waiting] == [behind[-1].pk, *(lead.pk for lead in ahead)]


# --- wording and structure (deferred 24, 25, 26) --------------------------------------------


def _text(body: str) -> str:
    return re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", body))


def test_a_flight_into_another_zone_is_timed_in_the_airports_zone(account, make_trip):
    """A New York pickup meeting a flight whose cached time is kept for Chicago's airport."""
    ord_ = AirportFactory(iata="ORD", city="Chicago", timezone="America/Chicago")
    trip = _confirmed(account, make_trip, days=12, pickup_timezone="America/New_York", stops=[])
    airline = AirlineFactory(iata="UA", name="United Airlines")
    chicago = ZoneInfo("America/Chicago")
    flight = FlightFactory(
        airline=airline,
        flight_number="88",
        airport=ord_,
        flight_date=trip.pickup_date,
        scheduled_at=datetime.combine(trip.pickup_date, time(8, 5), tzinfo=chicago),
    )
    Stop.objects.create(
        reservation=trip,
        sequence=0,
        address="10000 W O'Hare Ave",
        airport=ord_,
        airline=airline,
        flight_number="88",
        flight=flight,
    )

    summary = home.home(account)["next_trip"]["summary"]

    zone = flight.scheduled_at.astimezone(chicago).tzname()
    assert zone in ("CST", "CDT")
    assert summary.endswith(f"Meeting flight UA 88, arriving 8:05 AM {zone}.")


def test_next_trip_with_no_date_or_time_yet_says_so_once(account, client_as, make_trip):
    trip = make_trip(account, lead__status=Lead.Status.BOOKED, trip_status=S.UNASSIGNED)
    _paid_plan(trip.lead)
    assert trip.pickup_date is None and trip.pickup_time is None

    next_trip = home.home(account)["next_trip"]
    assert (next_trip["heading"], next_trip["heading_zone"]) == ("Date to be confirmed", "")
    assert next_trip["when_note"] == ""
    text = _text(_page(client_as(account)))
    assert "Date to be confirmed at" not in text
    heading = re.search(r"<h1[^>]*>(.*?)</h1>", _page(client_as(account)), re.S).group(1)
    assert _text(heading).strip() == "Date to be confirmed"


def test_next_trip_with_a_date_and_no_time_notes_the_time(account, client_as, make_trip):
    trip = make_trip(
        account,
        lead__status=Lead.Status.BOOKED,
        trip_status=S.UNASSIGNED,
        pickup_date=_day(6),
    )
    _paid_plan(trip.lead)

    next_trip = home.home(account)["next_trip"]
    assert next_trip["heading"] == f"{trip.pickup_date:%A, %B} {trip.pickup_date.day}"
    assert (next_trip["heading_zone"], next_trip["when_note"]) == ("", "Time to be confirmed")
    body = _page(client_as(account))
    heading = re.search(r"<h1[^>]*>(.*?)</h1>", body, re.S).group(1)
    assert _text(heading).strip() == next_trip["heading"]
    assert "Time to be confirmed" in _text(body)


def test_next_trip_with_both_reads_date_at_time_zone(account, client_as, make_trip):
    trip = _confirmed(account, make_trip, days=4)

    next_trip = home.home(account)["next_trip"]
    day = f"{trip.pickup_date:%A, %B} {trip.pickup_date.day}"
    assert (next_trip["heading"], next_trip["when_note"]) == (f"{day} at 9:10 AM", "")
    assert next_trip["heading_zone"] == next_trip["zone"]


def test_an_on_account_quote_is_reviewed_and_booked_not_paid(account, client_as, make_trip):
    """Billed to an account there is no pay step: the quote page's button is Book."""
    on_account = _quote(account, make_trip, days=10, lead__billing_group=AccountGroupFactory())
    card = _quote(account, make_trip, days=20)

    waiting = home.home(account)["waiting"]

    assert [(row["pk"], row["action_label"]) for row in waiting] == [
        (on_account.pk, "Review and book"),
        (card.pk, "Review and pay"),
    ]
    assert _pay_target(waiting[0]["action_url"]) == ("quote_page", on_account.lead_id)
    assert "Review and book" in _page(client_as(account))


@pytest.mark.parametrize("state", ["empty", "next", "upcoming-only", "past-only", "waiting-only"])
def test_home_always_has_exactly_one_h1(account, client_as, make_trip, state):
    if state == "next":
        _confirmed(account, make_trip)
    elif state == "upcoming-only":
        make_trip(account, lead__status=Lead.Status.NEW, pickup_date=_day(9))
    elif state == "past-only":
        make_trip(
            account, lead__status=Lead.Status.BOOKED, trip_status=S.DONE, pickup_date=_day(-9)
        )
    elif state == "waiting-only":
        _quote(account, make_trip)

    body = _page(client_as(account))

    assert len(re.findall(r"<h1[\s>]", body)) == 1


def test_home_balance_dates_cost_no_query_per_order(
    account, client_as, make_trip, django_assert_max_num_queries
):
    """`owing` reads each plan's balance date, which reads its trips and charges."""

    def booked(days: int) -> None:
        trip = _confirmed(account, make_trip, days=days)
        ChargeFactory(plan=trip.lead.payment, kind=Charge.Kind.DEPOSIT, status="succeeded")

    for i in range(2):
        booked(10 + i)
    client = client_as(account)
    client.get(HOME)  # the first visit: the banner is behind us
    with django_assert_max_num_queries(HOME_QUERIES) as few:
        client.get(HOME)
    for i in range(3):
        booked(14 + i)
    with django_assert_max_num_queries(HOME_QUERIES) as many:
        client.get(HOME)
    assert len(many.captured_queries) == len(few.captured_queries)
