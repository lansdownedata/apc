from django.contrib import admin
from django.core.exceptions import ValidationError
from django.forms.models import BaseInlineFormSet

from .drafts import STOP_ENDS_MESSAGE
from .models import (
    Flight,
    Passenger,
    Reservation,
    Stop,
    TripExtra,
    TripIssue,
    TripReview,
    TripStatusEvent,
)


class StopInlineFormSet(BaseInlineFormSet):
    """The same rule as the trip editor: the first stop is the Pickup, the last the Drop-off."""

    def clean(self) -> None:
        super().clean()
        rows = [
            form.cleaned_data
            for form in self.forms
            if form.cleaned_data and not form.cleaned_data.get("DELETE")
        ]
        rows.sort(key=lambda row: row.get("sequence") or 0)
        if not rows:
            return
        last = rows[-1].get("stop_type") if len(rows) > 1 else Stop.StopType.DROPOFF
        if rows[0].get("stop_type") != Stop.StopType.PICKUP or last != Stop.StopType.DROPOFF:
            raise ValidationError(STOP_ENDS_MESSAGE)


class StopInline(admin.TabularInline):
    model = Stop
    formset = StopInlineFormSet
    extra = 0


class TripExtraInline(admin.TabularInline):
    model = TripExtra
    extra = 0


class PassengerInline(admin.TabularInline):
    model = Passenger
    extra = 0


@admin.register(Reservation)
class ReservationAdmin(admin.ModelAdmin):
    list_display = ("__str__", "lead", "trip_type", "trip_status", "pickup_date", "line_total")
    list_filter = ("trip_type", "trip_status")
    search_fields = ("service_type__name", "lead__contact__name")
    inlines = [StopInline, TripExtraInline, PassengerInline]
    list_select_related = ("lead",)


@admin.register(TripStatusEvent)
class TripStatusEventAdmin(admin.ModelAdmin):
    list_display = ("reservation", "status_label", "source", "changed_by", "created_at")
    list_filter = ("status", "source")


@admin.register(Flight)
class FlightAdmin(admin.ModelAdmin):
    list_display = ("__str__", "airport", "direction", "flight_date", "status", "checked_at")
    list_filter = ("status", "source", "direction")
    search_fields = ("flight_number", "airline__iata", "airport__iata")
    list_select_related = ("airline", "airport")
    readonly_fields = ("raw",)


class TripIssueInline(admin.TabularInline):
    model = TripIssue
    extra = 0
    fields = ("category", "severity", "note", "created_by", "resolved_at", "resolved_by")
    readonly_fields = ("created_by", "resolved_by")


@admin.register(TripReview)
class TripReviewAdmin(admin.ModelAdmin):
    list_display = (
        "reservation",
        "suggested_overtime_minutes",
        "billable_overtime_minutes",
        "overtime_waived",
        "affiliate_rating",
        "completed_at",
    )
    list_filter = ("overtime_waived",)
    readonly_fields = ("suggested_overtime_minutes", "decided_by", "decided_at", "completed_by")
    inlines = [TripIssueInline]
    list_select_related = ("reservation",)
