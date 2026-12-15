from datetime import date, time
from decimal import Decimal
from typing import Annotated, Literal
from pydantic import BaseModel, Field, StringConstraints, model_validator

Short = Annotated[str, StringConstraints(strip_whitespace=True, max_length=150)]
Notes = Annotated[str, StringConstraints(strip_whitespace=True, max_length=4000)]
Odo = Annotated[int, Field(ge=0, le=10_000_000)]
Amount = Annotated[Decimal, Field(ge=0, le=10_000_000, max_digits=20, decimal_places=10)]
Positive = Annotated[Decimal, Field(gt=0, le=100_000, max_digits=20, decimal_places=10)]
Share = Annotated[Decimal, Field(ge=0, le=1, max_digits=12, decimal_places=10)]

class VehicleIn(BaseModel):
    name: Annotated[Short, Field(min_length=1)]
    registration: Annotated[Short, Field(min_length=1, max_length=30)]
    fuel_type: Annotated[Short, Field(max_length=60)] = ""
    kind: Annotated[Short, Field(max_length=60)] = ""
    responsible: Annotated[Short, Field(max_length=120)] = ""
    start_date: date
    initial_odo: Odo
    capacity: Positive
    initial_liters: Amount = Decimal(0)
    initial_net: Amount = Decimal(0)
    city_rate: Positive
    outside_rate: Positive
    city_limit: Odo = 60
    long_trip_chance: Share = Decimal("0.1")
    city_spread: Share = Decimal("0.3")
    city_share: Share = Decimal("0.7")

    @model_validator(mode="after")
    def check_balance(self):
        if self.initial_liters > self.capacity or (self.initial_liters == 0 and self.initial_net > 0):
            raise ValueError("Skontrolujte počiatočný stav nádrže a jeho hodnotu.")
        return self

class VehicleDelete(BaseModel):
    registration: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=30)]

class RefuelIn(BaseModel):
    """Tankovanie počas jazdy: jazda sa rozdelí na cestu tam a späť a tankovanie dostane tento tachometer."""
    odo: Odo
    fuel_id: int | None = None     # tankovanie, ktoré už je v knihe (napr. z faktúry FleetCor)
    liters: Positive | None = None
    gross: Positive | None = None
    station: Short = ""

    @model_validator(mode="after")
    def require_fuel(self):
        if self.fuel_id is None and (self.liters is None or self.gross is None):
            raise ValueError("Vyberte tankovanie z knihy alebo zadajte litre a sumu.")
        return self

class TripIn(BaseModel):
    day: date
    start_odo: Odo | None = None
    end_odo: Odo
    origin: Short = ""
    destination: Short = ""
    purpose: Short = ""
    category: Literal["mesto", "mimo mesto"]
    note: Notes = ""
    rate: Positive | None = None
    refuel: RefuelIn | None = None

class FuelIn(BaseModel):
    day: date
    odo: Odo | None = None
    liters: Positive
    gross: Positive | None = None
    unit_price: Positive | None = None
    vat: Annotated[Amount, Field(le=100)]
    station: Short = ""
    clock: time | None = None
    note: Notes = ""
    measured: Amount | None = None

    @model_validator(mode="after")
    def require_price(self):
        if (self.gross is None) == (self.unit_price is None):
            raise ValueError("Zadajte buď celkovú sumu, alebo cenu za liter.")
        return self

class DestinationIn(BaseModel):
    name: Annotated[Short, Field(min_length=1)]
    origin: Short = ""
    distance: Annotated[int, Field(gt=0, le=100_000)]
    note: Notes = ""

class UserIn(BaseModel):
    username: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=80)]
    password: Annotated[str, StringConstraints(min_length=12, max_length=256)] | None = None
    admin: bool = False
    active: bool = True
    vehicle_ids: list[int] = []

class MonthOp(BaseModel):
    """One edit in the Excel-like month (Vyplniť mesiac); the touched odometer sections are re-chained after it."""
    # dayoff: toggles „bez jazdy“; fuelodo: tachometer tankovania `id`; refill: re-chain after a refuel was saved;
    # recalc: Prepočítať the section ending on `day` with odometer `odo`; move: trip `id` dragged before/after refuel `fuel`
    action: Literal["trip", "delete", "reading", "dayoff", "refill", "recalc", "estimate", "fuelodo", "move"]
    id: int | None = None          # trip being changed or deleted (fuelodo: the fuel row)
    day: date | None = None
    destination: Short = ""
    km: Annotated[int, Field(ge=0, le=5000)] | None = None   # empty: km from the catalogue / last trip there; 0: no trip that day
    odo: Odo | None = None         # reading at the end of `day`; empty removes it
    fuel: int | None = None        # move: the refuel of that day the trip is dragged across
    before: bool = False           # move: the trip goes before the refuel (else after it)
