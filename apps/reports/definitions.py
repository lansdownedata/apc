"""The reports. Each one's rows and card live beside the data they read; this file only
wires them into the registry (spec 2026-12-02 §5)."""

from apps.payments import reports as payments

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
    )
)
