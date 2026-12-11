from django.db import models

from apps.core.models import TimeStampedModel


class Address(TimeStampedModel):
    """A postal address + LocationIQ metadata. Shared, reusable across hosts (Contact now)."""

    landmark_name = models.CharField(max_length=160, blank=True)
    line1 = models.CharField(max_length=200, blank=True)
    line2 = models.CharField(max_length=200, blank=True)
    city = models.CharField(max_length=120, blank=True)
    state = models.CharField(max_length=80, blank=True)
    postal = models.CharField(max_length=20, blank=True)
    country = models.CharField(max_length=100, blank=True, default="United States")

    latitude = models.DecimalField(max_digits=9, decimal_places=6, null=True, blank=True)
    longitude = models.DecimalField(max_digits=10, decimal_places=6, null=True, blank=True)
    locationiq_place_id = models.CharField(max_length=64, blank=True)
    place_type = models.CharField(max_length=60, blank=True)
    place_class = models.CharField(max_length=60, blank=True)
    display_name = models.CharField(max_length=300, blank=True)

    _USER_FIELDS = ("landmark_name", "line1", "line2", "city", "state", "postal")

    @property
    def is_blank(self) -> bool:
        """True when the user-facing fields are all empty (country has a default, ignore it)."""
        return not any(getattr(self, f) for f in self._USER_FIELDS)

    def __str__(self) -> str:
        return self.landmark_name or self.line1 or self.display_name or "Address (empty)"


class Airport(TimeStampedModel):
    """A US passenger airport, seeded from OurAirports data (see apps/addresses/data/).

    Searched alongside LocationIQ so airports rank above street addresses in every
    address input. The CSV's coordinates are authoritative — `enrich_airports` may
    add a street line and place id, but must never touch latitude/longitude.

    Two independent concerns, deliberately kept as separate flags rather than one axis
    (2026-08-29 data expansion): `serves_ground_transport` is "can a car be sent here" —
    true for the original 863 curated rows (DC-area + the client's usual destinations,
    plus US territories) and false for the global set added only so a flight's other
    endpoint (e.g. a London arrival) has a resolvable name. `has_scheduled_service` is
    "do scheduled passenger flights exist here" — false for 391 of the curated 863
    (military fields, GA relievers, private strips like Andrews or Manassas) that are
    legitimate pickups but can never be looked up with a flight number.
    """

    class Size(models.TextChoices):
        LARGE = "large_airport", "Large"
        MEDIUM = "medium_airport", "Medium"

    ourairports_id = models.PositiveIntegerField(unique=True)
    ident = models.CharField(max_length=8, unique=True, db_index=True)
    # The source sheet's `iata_code`, verbatim. For small fields this is a local
    # ident rather than a real IATA code (e.g. "07FA", "67L") — matching treats it
    # as a code either way, which is what a user typing it expects.
    iata = models.CharField(max_length=8, blank=True, db_index=True)
    icao = models.CharField(max_length=8, blank=True, db_index=True)
    size = models.CharField(max_length=20, choices=Size.choices)
    name = models.CharField(max_length=120, db_index=True)
    city = models.CharField(max_length=80, db_index=True)
    state = models.CharField(max_length=2)
    country = models.CharField(max_length=2, default="US")
    latitude = models.DecimalField(max_digits=9, decimal_places=6)
    longitude = models.DecimalField(max_digits=10, decimal_places=6)
    elevation_ft = models.IntegerField(null=True, blank=True)
    # IANA zone, e.g. "America/New_York" — filled from the CSV's `timezone` column (spec
    # 2026-08-29 §4.1). Flight times arrive airport-local and are stored UTC via this.
    timezone = models.CharField(max_length=40, blank=True)
    is_active = models.BooleanField(default=True)
    # See the class docstring — these two are independent axes, not one flag.
    serves_ground_transport = models.BooleanField(default=False)
    has_scheduled_service = models.BooleanField(default=False)

    # LocationIQ enrichment — blank until `manage.py enrich_airports` runs.
    locationiq_place_id = models.CharField(max_length=64, blank=True)
    line1 = models.CharField(max_length=200, blank=True)
    postal = models.CharField(max_length=20, blank=True)
    display_name = models.CharField(max_length=300, blank=True)
    enriched_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["name"]

    @property
    def label(self) -> str:
        """Dropdown main line: 'DCA - Ronald Reagan Washington National Airport'."""
        return f"{self.iata} - {self.name}" if self.iata else self.name

    def __str__(self) -> str:
        return self.label


# A tail-numbered private flight (Manassas/Andrews/FBO traffic) has no commercial carrier
# code — it rides in the airline directory as this one reserved IATA-shaped row so the
# picker, drafts.py, public/forms.py, and flights.py can all key off it the same way they
# already key off a real carrier (2026-08-29). "N" is the FAA prefix for a US-registered
# aircraft's tail number (e.g. "N561FX"), which is what `Stop.flight_number` holds for it.
PRIVATE_AIRLINE_IATA = "N"


class Airline(TimeStampedModel):
    """A carrier that can be attached to an airport stop.

    Seeded from `apps/addresses/data/airlines.csv` (`iata,icao,name`) by migration 0004
    (+ 0007 for the later-added Private row) and `manage.py seed_airlines`. Retire a
    carrier with `is_active=False` rather than deleting it — stops keep a PROTECT link to
    the airline they were booked on.
    """

    iata = models.CharField(max_length=3, unique=True)
    icao = models.CharField(max_length=4, blank=True)
    name = models.CharField(max_length=120)
    is_active = models.BooleanField(default=True)

    class Meta:
        ordering = ["name"]

    @property
    def label(self) -> str:
        """Picker line: 'UA - United Airlines' (a plain hyphen, owner feedback 2026-12-04)."""
        return f"{self.iata} - {self.name}"

    @property
    def is_private(self) -> bool:
        """True for the seeded tail-number carrier — no scheduled flight number exists to
        verify, and its stops render just the tail number, not "N <tail>"."""
        return self.iata == PRIVATE_AIRLINE_IATA

    def __str__(self) -> str:
        return self.label


class Venue(TimeStampedModel):
    """A wedding venue, guest hotel, or ceremony site — a curated directory, not
    user-generated (same contract as `Airport`).

    The wedding intake typeaheads search this before falling through to LocationIQ, so
    a couple picking "The Oak Barn at Loyalty" gets its address, its shuttle cap, and
    its recurrence hint without typing anything. Seeded names and towns only
    (`manage.py seed_venues`); coordinates and street lines arrive later from
    LocationIQ, exactly like `Airport.enriched_at`.
    """

    class Kind(models.TextChoices):
        VENUE = "venue", "Venue"
        HOTEL = "hotel", "Hotel"
        CHURCH = "church", "Ceremony site"

    name = models.CharField(max_length=160, db_index=True)
    kind = models.CharField(max_length=12, choices=Kind.choices, default=Kind.VENUE)
    address = models.CharField(max_length=255, blank=True)
    city = models.CharField(max_length=120, blank=True)
    state = models.CharField(max_length=2, blank=True)
    latitude = models.DecimalField(max_digits=9, decimal_places=6, null=True, blank=True)
    longitude = models.DecimalField(max_digits=10, decimal_places=6, null=True, blank=True)
    locationiq_place_id = models.CharField(max_length=64, blank=True)
    # Some venues cap shuttle size in their own contract — a gravel drive, a small
    # bridge, a short turning circle. Sizing the run around it up front is the
    # difference between a quote that works and one that gets rebuilt on site.
    vehicle_cap = models.PositiveIntegerField(null=True, blank=True)
    # The same limit said as a *vehicle* — what the office picks in Settings. Blank means
    # no limit of its own, which sizes runs against our largest coach. Deliberately not
    # backfilled from `vehicle_cap` and never written by the CSV loader: that column stays
    # the seeded contract figure, and this one is the office's own call on top of it.
    max_vehicle = models.ForeignKey(
        "leads.VehicleType",
        related_name="capped_venues",
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
    )
    cap_note = models.CharField(max_length=255, blank=True)
    access_note = models.CharField(max_length=255, blank=True)
    is_active = models.BooleanField(default=True)
    # How often this place has appeared in inbound leads — drives typeahead ranking
    # and the "we run here often" hint.
    lead_hits = models.PositiveIntegerField(default=0)

    class Meta:
        ordering = ["name"]

    @property
    def own_limit(self) -> int | None:
        """A limit this place imposes *itself*, or None when it imposes none.

        A vehicle chosen in Settings wins over the seeded contract figure. None is
        meaningful and is not the same as "our largest coach": it is what tells the
        recommender there is nothing to size down to, and what keeps the agent's notes
        from claiming a cap that no venue actually stated.
        """
        if self.max_vehicle_id is not None:
            return self.max_vehicle.capacity
        return self.vehicle_cap or None

    @property
    def max_passengers(self) -> int | None:
        """The most this place can take in one vehicle, limit or no limit.

        `own_limit` when it has one, else our largest group vehicle — the "defaults to
        coach" the office sees in Settings. None only when the catalog holds no group
        vehicle at all.
        """
        from apps.leads.services import largest_group_capacity

        return self.own_limit or largest_group_capacity()

    @property
    def location_line(self) -> str:
        """The typeahead's second line: a street address once enriched, else the town."""
        return ", ".join(p for p in (self.address, self.city, self.state) if p)

    def __str__(self) -> str:
        return self.name
