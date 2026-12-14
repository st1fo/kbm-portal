"""Vyplniť mesiac the way the Excel workbook did it (its FillCounter macro).

Fixed points are odometers the user knows: the end of the frozen period (closed months, Excel lock), every refuel with
an odometer and readings typed for the end of a day.
Between two fixed points lies a section. Trips that are not estimates keep their km; the free working days of the
section share the rest exactly like the workbook did; then every trip of the section gets its odometer chained from
the section's start. An edit only re-chains the odometers; the km are redistributed only when the user clicks
Prepočítať on a section.
"""
import random
from collections import namedtuple
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

from sqlalchemy import func, select

from . import distances
from .db import Destination, Fuel, Holiday, Reading, Trip
from .ledger import frozen_until, ledger, month_of, next_month, norm_rate

PURPOSE = "Služobná cesta"   # every trip is a business trip; there is no purpose field

# odometer `odo` on `day`; `cut`: trips of that day starting below it come before the point (None: end of the day);
# `morning`: a refuel before 11:00, so a free day's estimated trip comes after it (the Excel rule)
Point = namedtuple("Point", "day odo cut morning")
Section = namedtuple("Section", "start end first last")   # end None: open, no reading after it yet
PARKED = 40_000_000   # temporary odometer while rows are re-chained (the unique index must never see two equal rows)


def today():
    return datetime.now(ZoneInfo("Europe/Bratislava")).date()


def sk_day(value):
    return f"{value.day}. {value.month}."


def km(value):
    return f"{value:,}".replace(",", " ") + " km"


def history(db, vehicle):
    """(destination, origin, km, estimate) of the vehicle's last 500 trips, newest first; memo for one request."""
    memo = db.info.setdefault("history", {})
    if vehicle.id not in memo:
        memo[vehicle.id] = [(distances.normalized(dest), distances.normalized(place), length, guess) for dest, place, length, guess
                            in db.execute(select(Trip.destination, Trip.origin, Trip.end_odo - Trip.start_odo,
                                                 Trip.draft_id.is_not(None) | Trip.estimated)
                                          .where(Trip.vehicle_id == vehicle.id, Trip.destination != "").order_by(Trip.day.desc()).limit(500))]
    return memo[vehicle.id]


def known_km(db, vehicle, destination):
    """Round-trip km: the vehicle's last trip there from Žilina (typed trips before estimates), then its catalogue
    (implausibly short entries skipped), then the Žilina table."""
    name, home = distances.normalized(destination), distances.normalized(distances.HOME)
    same = [(length, guess) for dest, place, length, guess in history(db, vehicle) if dest == name and length > 0 and place in ("", home)]
    lengths = [length for length, guess in same if not guess] or [length for length, _ in same]
    if lengths and (lengths[0] >= 20 or distances.is_city(destination)):
        return lengths[0]
    matches = [d for d in db.scalars(select(Destination).where(Destination.vehicle_id == vehicle.id).order_by(Destination.name))
               if distances.normalized(d.name) == name and (not d.origin or distances.normalized(d.origin) == home)
               and (d.distance * 2 >= 20 or distances.is_city(destination))]
    return matches[0].distance * 2 if matches else distances.round_trip(destination, distances.HOME)


def destination_history(db, vehicle, month):
    """Destinations of the vehicle's trips in the year before the month, most frequent first."""
    since = month_of(month - timedelta(days=365))
    return list(db.scalars(select(Trip.destination).where(Trip.vehicle_id == vehicle.id, Trip.day >= since, Trip.day < month,
                                                          Trip.destination != "")
                           .group_by(Trip.destination).order_by(func.count().desc()).limit(60)))


def base(db, vehicle):
    """The odometer the user may no longer change: end of the frozen period, or the vehicle's start."""
    day = max(frozen_until(db, vehicle), vehicle.start_date - timedelta(days=1))
    last = db.scalar(select(Trip).where(Trip.vehicle_id == vehicle.id, Trip.day <= day)
                     .order_by(Trip.day.desc(), Trip.end_odo.desc()).limit(1))
    return Point(day, last.end_odo if last else vehicle.initial_odo, None, False)


def opening(point):
    """First day that can hold trips after the point."""
    return point.day if point.cut is not None else point.day + timedelta(days=1)


def sections(db, vehicle):
    first = base(db, vehicle)
    points = {Point(f.day, f.odo, f.odo, "" < (f.clock or "") < "11:00") for f in db.scalars(
        select(Fuel).where(Fuel.vehicle_id == vehicle.id, Fuel.odo.is_not(None), Fuel.day > first.day))}
    points |= {Point(r.day, r.odo, None, False) for r in db.scalars(
        select(Reading).where(Reading.vehicle_id == vehicle.id, Reading.day > first.day))}
    chain = [first, *sorted(points, key=lambda p: (p.day, p.odo))]
    result = [Section(a, b, opening(a), b.day) for a, b in zip(chain, chain[1:])]
    if opening(chain[-1]) <= today():
        result.append(Section(chain[-1], None, opening(chain[-1]), today()))
    return result


def before(trip, point):
    """Is the trip before the fixed point? A point without `cut` is the odometer at the end of its day (reading, base)."""
    return point is None or trip.day < point.day or (trip.day == point.day and (point.cut is None or trip.start_odo < point.cut))


def section_trips(db, vehicle, section):
    rows = db.scalars(select(Trip).where(Trip.vehicle_id == vehicle.id, Trip.day >= section.first, Trip.day <= section.last)
                      .order_by(Trip.day, Trip.start_odo, Trip.id))
    return [t for t in rows if not before(t, section.start) and before(t, section.end)]


def free_days(db, vehicle, section):
    """Working days without a trip the user entered (Excel: rows that are not a holiday and have no fixed distance)."""
    off = set(db.scalars(select(Holiday.day).where(Holiday.vehicle_id == vehicle.id)))
    fixed = set(db.scalars(select(Trip.day).where(Trip.vehicle_id == vehicle.id, Trip.estimated.is_(False),
                                                  Trip.day >= section.first, Trip.day <= section.last)))
    edges = {section.start.day} if not section.start.morning else set()
    if section.end and section.end.morning:
        edges.add(section.end.day)   # refuel before 11:00: that day's driving belongs to the next section
    count = (section.last - section.first).days + 1
    days = [section.first + timedelta(days=i) for i in range(max(count, 0))]
    return [d for d in days if d >= vehicle.start_date and d.weekday() < 5 and d not in off | fixed | edges]


def length(trip):
    return trip.end_odo - trip.start_odo


def status(section, trips, free):
    fixed = sum(length(t) for t in trips if not t.estimated)
    planned = sum(length(t) for t in trips)
    info = dict(first=section.first, last=section.last, start_odo=section.start.odo, start_day=section.start.day,
                end_odo=section.end.odo if section.end else None, fixed_km=fixed, planned_km=planned, free_days=len(free),
                open=section.end is None, problem=None)
    odo, chained = section.start.odo, True
    for trip in trips:
        chained, odo = chained and trip.start_odo == odo, trip.end_odo
    if section.end is None:
        if not chained:
            info["problem"] = "Úsek nie je prepočítaný. Stlačte Prepočítať."
        return info
    budget = section.end.odo - section.start.odo
    info["budget"] = budget
    if budget < 0:
        info["problem"] = (f"Tachometer {km(section.end.odo)} ({sk_day(section.end.day)}) je nižší ako {km(section.start.odo)} "
                           f"({sk_day(section.start.day)}). Opravte jedno z týchto čísel.")
    elif fixed > budget:
        info["problem"] = (f"Zadané jazdy majú {km(fixed)}, o {km(fixed - budget)} viac, než ukazuje tachometer ({km(budget)}). "
                           "Znížte km niektorej jazdy alebo opravte tachometer.")
    elif planned != budget and not free:
        info["problem"] = (f"Chýba {km(budget - fixed)} a v úseku nie je voľný pracovný deň. "
                           "Pridajte jazdu alebo zvýšte km niektorej jazdy.")
    elif planned < budget:
        info["problem"] = f"Do tachometra chýba {km(budget - planned)}. Doplňte jazdy alebo stlačte Prepočítať."
    elif planned > budget:
        info["problem"] = f"Jazdy majú o {km(planned - budget)} viac, než ukazuje tachometer. Znížte km alebo stlačte Prepočítať."
    elif not chained:
        info["problem"] = "Úsek nie je prepočítaný. Stlačte Prepočítať."
    # Prepočítať pomôže, iba keď zadané jazdy sa do tachometra zmestia a je kam dať zvyšok; inak treba opraviť číslo
    info["recalc"] = budget >= 0 and fixed <= budget and (planned == budget or bool(free))
    return info


def catalogue(db, vehicle):
    """The vehicle's destinations from the base (Excel sheet „miesta“), longest first."""
    rows = db.scalars(select(Destination).where(Destination.vehicle_id == vehicle.id))
    return sorted([d for d in rows if distances.is_home(d.origin) and d.distance * 2 >= 20 and not distances.is_city(d.name)],
                  key=lambda d: -d.distance)


def distribute(vehicle, days, loose, places, rng):
    """FillCounter: {day: (destination, category, km)} for the free days, summing exactly to `loose`."""
    limit = vehicle.city_limit
    result, left, remaining = {}, loose, len(days)
    for day in days:
        average = round(left / remaining)
        # a long trip leaves every later free day at least a short town trip, so the rest of the section is not empty
        reserve = (remaining - 1) * min(average, round(float(vehicle.city_share) * limit / 2))
        if remaining == 1:
            long_trip = average > limit
        else:
            long_trip = bool(limit) and float(vehicle.long_trip_chance) * average / limit > rng.random()
        place = next((d for d in places if 2 * d.distance <= left - reserve), None) if long_trip else None
        if place:
            plan = [place.name, "mimo mesto", min(2 * place.distance + round(limit * rng.random()), left - reserve)]
        else:
            usual = min(average, round(float(vehicle.city_share) * limit))
            plan = ["Mesto", "mesto", usual + round(float(vehicle.city_spread) * usual * (rng.random() - 0.5) / 0.5)]
        if remaining == 1 or plan[2] > left:
            plan[2] = left   # the last free day takes the rest, so the section meets the odometer to the km
        if plan[1] == "mesto" and limit and plan[2] > limit and places:
            # too long for the town: the nearest catalogue trip instead (Excel kept it as a city day)
            plan[:2] = [min(places, key=lambda d: abs(2 * d.distance - plan[2])).name, "mimo mesto"]
        plan[2] = max(plan[2], 0)
        remaining, left = remaining - 1, left - plan[2]
        if plan[2]:
            result[day] = tuple(plan)
    return result


def refill(db, vehicle, section, rng, estimate=False, redistribute=False):
    """Chain the section's trips from its start; only on the user's click (`redistribute`, or `estimate` for an open
    section, like Excel's guess) are the estimates thrown away and the free days filled anew."""
    trips = section_trips(db, vehicle, section)
    keep = trips
    if (section.end is not None and redistribute) or estimate:
        keep = [t for t in trips if not t.estimated]
        for trip in trips:
            if trip.estimated:
                db.delete(trip)
        free = free_days(db, vehicle, section)
        fixed = sum(length(t) for t in keep)
        budget = section.end.odo - section.start.odo if section.end else fixed + round(vehicle.city_limit * len(free) / 2)
        if budget - fixed > 0 and free:
            for day, (place, category, distance) in distribute(vehicle, free, budget - fixed, catalogue(db, vehicle), rng).items():
                trip = Trip(vehicle_id=vehicle.id, day=day, origin=distances.HOME, destination=place, purpose=PURPOSE,
                            category=category, note="", rate=norm_rate(vehicle, category), estimated=True,
                            start_odo=PARKED, end_odo=PARKED + distance)
                keep.append(trip)
    keep.sort(key=lambda t: (t.day, t.start_odo, t.id or 0))
    lengths = [length(t) for t in keep]
    for trip in keep:
        if trip.id is not None:
            trip.start_odo, trip.end_odo = trip.start_odo + PARKED, trip.end_odo + PARKED
    db.flush()
    ends, odo = [], section.start.odo
    for distance in lengths:
        odo += distance
        ends.append(odo)
    cut = section.end.cut if section.end else None
    if cut is not None and odo > cut:
        # jazdy majú viac km, než dovolí tankovanie: jazdy dňa tankovania ostanú pred ním (končia na jeho tachometri),
        # úsek ukáže, o koľko je viac, a nenadväzujúci tachometer, kým to používateľ neopraví
        odo = cut
        for index in reversed(range(len(keep))):
            if keep[index].day != section.end.day:
                break
            ends[index], odo = odo, odo - lengths[index]
    for trip, distance, end in zip(keep, lengths, ends):
        trip.start_odo, trip.end_odo = end - distance, end
        if trip.id is None:
            db.add(trip)
    db.flush()


def refuel_days(*days):
    """A refuel is a fixed point inside its day: the sections on both sides of it, and the day before, may change."""
    return [d - timedelta(days=shift) for d in days if d for shift in (1, 0)]


def recalc(db, vehicle, days, rng=None, estimate=False):
    """After an edit: chain the trips of the sections around the changed days (km stay as they are); `estimate` also
    fills the open section's free days up to today."""
    rng = rng or random.Random()
    days = [d for d in days if d]
    for section in sections(db, vehicle):
        if any(section.first - timedelta(days=1) <= day <= section.last for day in days) or (estimate and section.end is None):
            refill(db, vehicle, section, rng, estimate)


def redistribute(db, vehicle, last, odo, rng=None):
    """Prepočítať: the one section that ends with odometer `odo` on day `last` gets its free days filled anew."""
    for section in sections(db, vehicle):
        if section.end is not None and section.last == last and section.end.odo == odo:
            refill(db, vehicle, section, rng or random.Random(), redistribute=True)
            return True
    return False


def destination_options(db, vehicle, month):
    seen, options = set(), []
    for name in [*(d.name for d in catalogue(db, vehicle)), *destination_history(db, vehicle, month)]:
        key = distances.normalized(name)
        if key and key not in seen and not distances.is_city(name):
            seen.add(key)
            options.append(dict(name=name, km=known_km(db, vehicle, name)))
    return sorted(options, key=lambda option: distances.normalized(option["name"]))


def month_view(db, vehicle, year, month):
    """The month as the Excel sheet: one block per day with its trips and refuels, the odometer at the end of the day,
    and the sections (from fixed odometer to fixed odometer) with what is wrong in them."""
    first = date(year, month, 1)
    last = next_month(first) - timedelta(days=1)
    rows = ledger(db, vehicle)
    frozen = frozen_until(db, vehicle)
    readings = {r.day: r.odo for r in db.scalars(select(Reading).where(Reading.vehicle_id == vehicle.id,
                                                                        Reading.day >= first, Reading.day <= last))}
    off = set(db.scalars(select(Holiday.day).where(Holiday.vehicle_id == vehicle.id)))
    before = [r for r in rows if r["day"] < first.isoformat()]
    odo = before[-1]["end_odo"] if before else vehicle.initial_odo
    days = []
    for offset in range((last - first).days + 1):
        day = first + timedelta(days=offset)
        items = [r for r in rows if r["day"] == day.isoformat()]
        odo = items[-1]["end_odo"] if items else odo
        days.append(dict(day=day, weekend=day.weekday() >= 5, holiday=day in off, rows=items, end_odo=odo,
                         reading=readings.get(day), locked=day <= frozen or day < vehicle.start_date, future=day > today()))
    shown = []
    for section in sections(db, vehicle):
        if section.first <= last and section.last >= first:
            trips = section_trips(db, vehicle, section)
            shown.append(status(section, trips, free_days(db, vehicle, section)))
    return dict(month=first, days=days, sections=shown, frozen=frozen, destinations=destination_options(db, vehicle, first),
                city_limit=vehicle.city_limit)

