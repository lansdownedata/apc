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
