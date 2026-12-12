"""`{{ greeter|greeter_person }}`: what a customer page may print about a greeter
(`greeters.person_of`), so a template renders the same normalised name and mobile the
portals do. The page still decides whether it may name anyone (a booked order only)."""

from django import template

from apps.reservations.greeters import person_of

register = template.Library()


@register.filter
def greeter_person(greeter) -> dict | None:
    return person_of(greeter) if greeter is not None else None
