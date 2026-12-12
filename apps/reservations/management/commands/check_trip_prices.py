"""Find trips whose stored `price` is not what their numbers come to.

`Reservation.save` keeps the two equal, so a mismatch means something wrote a pricing column
without it (a queryset update, hand-run SQL, or old code still running during a deploy).

A command, not a system check: the Heroku release line runs `check --deploy` before
`migrate`, so a check that reads this column would fail the deploy that adds it.
"""

from django.core.management.base import BaseCommand, CommandError

from apps.reservations.models import Reservation


class Command(BaseCommand):
    help = "List trips whose stored price differs from their line total. --fix rewrites them."

    def add_arguments(self, parser):
        parser.add_argument("--fix", action="store_true", help="store the right price")

    def handle(self, *args, **options):
        total = wrong = 0
        for trip in Reservation.objects.order_by("pk").iterator(chunk_size=500):
            total += 1
            price = trip.line_total
            if trip.price == price:
                continue
            wrong += 1
            self.stdout.write(f"Trip {trip.pk}: stored {trip.price}, comes to {price}")
            if options["fix"]:
                trip.price = price
                trip.save(update_fields=["price"])
        if not wrong:
            self.stdout.write(f"All {total} trip prices match.")
        elif options["fix"]:
            self.stdout.write(f"Fixed {wrong} of {total} trip prices.")
        else:
            raise CommandError(f"{wrong} of {total} trip prices are wrong. Run again with --fix.")
