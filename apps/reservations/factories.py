from datetime import timedelta

import factory
from django.utils import timezone

from apps.addresses.factories import AirlineFactory, AirportFactory
from apps.leads.factories import LeadFactory, VehicleTypeFactory
from apps.vendors.factories import VendorFactory

from .models import (
    Flight,
    FlightDirection,
    Greeter,
    Passenger,
    Reservation,
    Stop,
    TripExtra,
    position_type,
)


class ReservationFactory(factory.django.DjangoModelFactory):
    class Meta:
        model = Reservation
        skip_postgeneration_save = True

    lead = factory.SubFactory(LeadFactory)
    vehicle = factory.SubFactory(VehicleTypeFactory)
    trip_type = Reservation.TripType.TRANSFER
    passengers = 2
    rate = 185
    hours = 1  # transfer default → subtotal = rate * 1

    @factory.post_generation
    def stops(self, create, extracted, **kwargs):
        if not create:
            return
        addresses = list(extracted) if extracted is not None else ["Pickup", "Drop-off"]
        for i, address in enumerate(addresses):
            Stop.objects.create(
                reservation=self,
                sequence=i,
                address=address,
                stop_type=position_type(i, len(addresses)),
            )


class TransferReservationFactory(ReservationFactory):
    trip_type = Reservation.TripType.TRANSFER


class HourlyReservationFactory(ReservationFactory):
    trip_type = Reservation.TripType.HOURLY
    rate = 295
    hours = 5
    min_hours = 4


class StopFactory(factory.django.DjangoModelFactory):
    class Meta:
        model = Stop

    reservation = factory.SubFactory(TransferReservationFactory)
    sequence = 1
    address = factory.Faker("street_address")


class FlightFactory(factory.django.DjangoModelFactory):
    class Meta:
        model = Flight

    airline = factory.SubFactory(AirlineFactory)
    flight_number = "123"
    flight_date = factory.LazyFunction(lambda: timezone.localdate() + timedelta(days=30))
    airport = factory.SubFactory(AirportFactory)
    direction = FlightDirection.ARRIVAL
    status = Flight.Status.SCHEDULED
    scheduled_at = factory.LazyFunction(lambda: timezone.now() + timedelta(hours=1))
    source = Flight.Source.FUTURE
    checked_at = factory.LazyFunction(timezone.now)


class TripExtraFactory(factory.django.DjangoModelFactory):
    class Meta:
        model = TripExtra

    reservation = factory.SubFactory(ReservationFactory)
    kind = TripExtra.Kind.TOLLS
    label = "Tolls"
    amount = 10


class PassengerFactory(factory.django.DjangoModelFactory):
    class Meta:
        model = Passenger

    reservation = factory.SubFactory(ReservationFactory)
    name = factory.Sequence(lambda n: f"Passenger {n}")


class GreeterFactory(factory.django.DjangoModelFactory):
    """Trip-level by default; `order_level=True` clears the trip; `paid=True` gives it a
    vendor and $60 of pay."""

    class Meta:
        model = Greeter

    class Params:
        order_level = factory.Trait(reservation=None)
        paid = factory.Trait(vendor=factory.SubFactory(VendorFactory), pay_amount=60)

    reservation = factory.SubFactory(ReservationFactory)
    lead = factory.LazyAttribute(lambda o: o.reservation.lead if o.reservation else LeadFactory())
    pricing = Greeter.Pricing.FIXED
    amount = 100
    first_name = "Ana"
    last_name = "Diaz"

    @classmethod
    def _create(cls, model_class, *args, **kwargs):
        # `skip_refresh` is a save() kwarg, not a field.
        skip = kwargs.pop("skip_refresh", False)
        obj = model_class(*args, **kwargs)
        obj.save(skip_refresh=skip)
        return obj
