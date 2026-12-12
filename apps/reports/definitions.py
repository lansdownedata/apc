"""The reports. Each one's rows and card live beside the data they read; this file only
wires them into the registry (spec 2026-12-02 §5)."""

from apps.billing import reports as billing
from apps.dispatch import reports as dispatch
from apps.payments import reports as payments
from apps.vendors import reports as vendors

from . import revenue
from .ranges import BACKWARD, YEAR
from .registry import Report, register

register(
    Report(
        key="unpaid-balances",
        title="Unpaid balances",
        group="Money",
        question="How much is owed before dispatch, and what needs chasing?",
        description=(
            "Card orders with the deposit paid and the final balance still open. Your policy "
            "is paid in full before dispatch, so declined charges and missing cards come first."
        ),
        default_preset="n60",
        filters=(("problem", "Needs action"), ("ok", "Scheduled")),
        columns=payments.BALANCE_COLUMNS,
        rows=payments.balance_rows,
        card=payments.balance_card,
        card_columns=("order", "amount", "pickup_day"),
    )
)

register(
    Report(
        key="unpaid-deposits",
        title="Unpaid deposits",
        group="Money",
        question="Who still owes a deposit, and have they been asked?",
        description=(
            "Booked orders where no deposit has been paid. Orders with no pay link sent, or "
            "a pickup under 14 days away, come first."
        ),
        default_preset="n30",
        filters=(),
        columns=payments.DEPOSIT_COLUMNS,
        rows=payments.deposit_rows,
        card=payments.deposit_card,
        card_columns=("order", "amount", "pickup_day"),
    )
)

register(
    Report(
        key="missing-po",
        title="Missing PO",
        group="Billing",
        question="Which account orders can't be invoiced yet?",
        description=(
            "Booked orders on an account that requires a PO number, where none has been "
            "entered. Orders with finished trips come first, because that money can't be "
            "invoiced until the PO arrives."
        ),
        default_preset="p30n60",
        filters=(("problem", "Trips done"), ("ok", "Upcoming")),
        columns=billing.MISSING_PO_COLUMNS,
        rows=billing.missing_po_rows,
        card=billing.missing_po_card,
        card_columns=("label", "amount", "pickup_day"),
    )
)

register(
    Report(
        key="missing-driver-details",
        title="Missing driver details",
        group="Dispatch",
        question="Which trips could roll without a confirmed driver?",
        description=(
            "Trips an affiliate has accepted but whose driver details are not on file yet. "
            "Trips picking up within 24 hours come first."
        ),
        default_preset="n7",
        filters=(("problem", "Within 24 hours"), ("ok", "Later")),
        columns=dispatch.MISSING_DRIVER_COLUMNS,
        rows=dispatch.missing_driver_rows,
        card=dispatch.missing_driver_card,
    )
)

register(
    Report(
        key="sales-to-date",
        title="Sales to date",
        group="Sales",
        question="What have we sold, and who to?",
        description=(
            "Booked trips by pickup date and order greeters by their own date, at the price "
            "on the order (overtime included; a late cancel at the money kept). Revenue per "
            "trip leaves the greeters out. Customers with the most revenue come first."
        ),
        default_preset="ytd",
        filters=(),
        columns=revenue.SALES_COLUMNS,
        rows=revenue.sales_rows,
        card=revenue.sales_card,
        presets=BACKWARD,
        problems_toggle=False,
        status_pill=False,
    )
)

register(
    Report(
        key="sales-by-month",
        title="Sales by month",
        group="Sales",
        question="How is each month doing against last year?",
        description=(
            "Booked trips and order greeters by month, beside the same month a year "
            "earlier. Months still to come show what is already on the books."
        ),
        default_preset="ytd",
        filters=(),
        columns=revenue.MONTH_COLUMNS,
        rows=revenue.month_rows,
        card=revenue.month_card,
        presets=(*BACKWARD, YEAR),
        dates="year",
        problems_toggle=False,
        status_pill=False,
    )
)

register(
    Report(
        key="sales-by-year",
        title="Sales by year",
        group="Sales",
        question="Are we growing year on year?",
        description=(
            "Booked trips and order greeters by year, each against the year before. This "
            "year includes what is already on the books for later in the year."
        ),
        default_preset="all",
        filters=(),
        columns=revenue.YEAR_COLUMNS,
        rows=revenue.year_rows,
        card=revenue.year_card,
        presets=BACKWARD,
        dates="none",
        problems_toggle=False,
        status_pill=False,
    )
)

register(
    Report(
        key="affiliate-revenue",
        title="Affiliate revenue vs paid out",
        group="Sales",
        question="What did each affiliate's trips bring in, and what did we pay them?",
        description=(
            "Sold trips covered by a farm-out affiliate, and order greeters it was paid for: "
            "what the customers were charged against what was paid out for the trip, its "
            "greeter included, and is still owed. Margin is in each row's details and the "
            "export."
        ),
        default_preset="ytd",
        filters=(("problem", "Owed only"),),
        columns=vendors.AFFILIATE_COLUMNS,
        rows=vendors.affiliate_rows,
        card=vendors.affiliate_card,
        presets=BACKWARD,
        problems_toggle=False,
        status_pill=False,
    )
)
