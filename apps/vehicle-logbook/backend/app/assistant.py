"""Monthly wizard with an AI advisor.

The draft (chat, receipts, trips the user enters) lives in `assistant_sessions` until the user presses
"Schváliť a uložiť výkaz". The AI only reads receipts and writes advice (`ai.advise`); every change is an
allowed operation on one draft row, kilometres and odometers are recomputed deterministically, and approval
writes trips and fuel purchases to the logbook in a single transaction.
"""
import hashlib
from collections import namedtuple
from copy import deepcopy
from datetime import date, datetime, timedelta
from decimal import Decimal, InvalidOperation
from typing import Annotated, Literal
from uuid import uuid4
from zoneinfo import ZoneInfo

from fastapi import APIRouter, Depends, File, HTTPException, Response, UploadFile
from fastapi.encoders import jsonable_encoder
from pydantic import BaseModel, Field, StringConstraints
from sqlalchemy import delete, func, select
from sqlalchemy.orm.attributes import flag_modified

from . import ai, distances, planner
from .auth import current_user, db_session
from .db import Access, AssistantFile, AssistantSession, Audit, Closing, Destination, Fuel, Holiday, MonthlyDraft, Trip, Vehicle, now
from .ledger import frozen_until, ledger, month_of, next_month, norm_rate, rounded, tank_tolerance

router = APIRouter(prefix="/api")
Db = Depends(db_session)
Member = Depends(current_user)

MAX_FILE_BYTES = 8_000_000
MAX_FILES = 20
MAX_MESSAGE = 2000
MAX_MESSAGES = 300
MAX_TRIPS = 120
MAX_AI_CALLS = 150
# The per-draft limit resets with a new draft; this one is per user and day (in memory, enough for one API process).
MAX_AI_PER_DAY = 300
_spent = {}


def spend(user_id):
    """Count one AI call of the user; refuse when the daily budget is used up."""
    now = datetime.now().timestamp()
    calls = _spent[user_id] = [t for t in _spent.get(user_id, []) if t > now - 86400]
    if len(calls) >= MAX_AI_PER_DAY:
        raise ai.AssistantError("Dnešný limit požiadaviek na asistenta je vyčerpaný. Údaje doplňte ručne alebo pokračujte zajtra.")
    calls.append(now)
HISTORY = 10
ALLOWED = {"image/jpeg": "JPG", "image/png": "PNG", "image/webp": "WebP", "image/heic": "HEIC",
           "image/heif": "HEIF", "application/pdf": "PDF"}
D = Decimal


class Problem(ValueError):
    """A validation result phrased as a question or instruction for the user."""


def fail(message, code=422):
    raise HTTPException(code, message)


def today():
    return datetime.now(ZoneInfo("Europe/Bratislava")).date()


def json_value(data):
    return jsonable_encoder(data, custom_encoder={Decimal: str})


def sk_day(value):
    day = value if isinstance(value, date) else date.fromisoformat(value)
    return f"{day.day}. {day.month}."


def km(value):
    return f"{value:,}".replace(",", " ") + " km"


NO_DESTINATION = "Doplňte cieľ"   # placeholder of a trip added with „+“ in the month view; cannot be approved
PURPOSE = "Služobná cesta"        # every wizard trip is a business trip; the dialog has no purpose field


def plural(count, one, few, many):
    return one if count == 1 else few if 2 <= count <= 4 else many


# --- Input models ------------------------------------------------------------------------------

Text = Annotated[str, StringConstraints(strip_whitespace=True, max_length=150)]


class SessionIn(BaseModel):
    month: date


class MessageIn(BaseModel):
    text: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=MAX_MESSAGE)]


class Operation(BaseModel):
    """The only changes allowed on a draft, used by both the chat and the editable tables."""
    action: Literal["set_odometers", "set_replace", "update_trip", "add_trip", "delete_trip", "add_receipt", "update_receipt",
                    "delete_receipt", "dismiss_duplicate", "delete_file", "reorder", "set_shorten_next", "refresh"]
    row: Annotated[str, StringConstraints(max_length=40)] | None = None
    day: date | None = None
    destination: Text | None = None
    origin: Text | None = None
    category: Literal["mesto", "mimo mesto"] | None = None
    purpose: Text | None = None
    km: Annotated[int, Field(ge=1, le=5000)] | None = None
    liters: Annotated[Decimal, Field(gt=0, le=1000, decimal_places=3)] | None = None
    gross: Annotated[Decimal, Field(gt=0, le=10000, decimal_places=2)] | None = None
    currency: Annotated[str, StringConstraints(strip_whitespace=True, to_upper=True, max_length=3)] | None = None
    vat: Annotated[Decimal, Field(ge=0, le=100, decimal_places=2)] | None = None
    odo: Annotated[int, Field(ge=0, le=10_000_000)] | None = None
    station: Text | None = None
    start_odo: Annotated[int, Field(ge=0, le=10_000_000)] | None = None
    end_odo: Annotated[int, Field(ge=0, le=10_000_000)] | None = None
    end_day: date | None = None
    month_end_odo: Annotated[int, Field(ge=0, le=10_000_000)] | None = None
    replace: bool | None = None
    clear: list[Literal["odo", "start_odo", "end_odo", "end_day", "month_end_odo", "day", "liters", "gross", "km"]] = []
    rows: Annotated[list[Annotated[str, StringConstraints(max_length=40)]], Field(max_length=60)] = []   # reorder: the day's rows in order


class OperationsIn(BaseModel):
    operations: Annotated[list[Operation], Field(min_length=1, max_length=50)]


class ApproveIn(BaseModel):
    version: int
    receipts_checked: bool = False


# --- Draft helpers -----------------------------------------------------------------------------

def blank_state():
    return dict(start_odo=None, end_odo=None, end_day=None, origin=distances.HOME, files=[], receipts=[],
                replace_existing=False, trips=[], messages=[], highlight=[], problems=[],
                counter={"B": 0, "J": 0}, gemini_calls=0, fingerprint=None)


def vehicle_for(db, user, identifier, lock=False):
    query = select(Vehicle).where(Vehicle.id == identifier)
    if lock:
        query = query.with_for_update()
    vehicle = db.scalar(query)
    if not vehicle or (not user.admin and not db.get(Access, (user.id, identifier))):
        fail("Vozidlo nie je dostupné.", 404)
    return vehicle


def session_for(db, user, identifier, lock=True):
    """Load a draft the user may edit; the vehicle row is locked first so writes serialise per vehicle."""
    session = db.get(AssistantSession, identifier)
    if not session or (session.user_id != user.id and not user.admin):
        fail("Koncept sa nenašiel.", 404)
    vehicle = vehicle_for(db, user, session.vehicle_id, lock)
    if lock:
        session = db.scalar(select(AssistantSession).where(AssistantSession.id == identifier).with_for_update())
        db.refresh(session)
    state = deepcopy(session.state)
    for key, value in blank_state().items():
        state.setdefault(key, value)
    if session.status == "draft":   # the opening reading is the logbook's, also after earlier months were edited
        state["start_odo"] = expected_start(db, vehicle, session.month)
    return session, vehicle, state


def store(session, state, changed=None):
    if changed is not None:
        state["highlight"] = sorted(set(changed))
    session.state = deepcopy(state)
    flag_modified(session, "state")
    session.version += 1
    session.updated_at = now()


def require_draft(session):
    if session.status != "draft":
        fail("Výkaz z tohto konceptu je už uložený. Ďalšie úpravy robte v knihe jázd.", 409)


def next_id(state, prefix):
    state["counter"][prefix] += 1
    return f"{prefix}{state['counter'][prefix]}"


def find(state, kind, row):
    for item in state[kind]:
        if item["id"] == (row or "").upper():
            return item
    raise Problem(f"Riadok {row or '?'} v koncepte neexistuje.")


def month_bounds(session, state=None):
    """First and last day of the draft: the month, or up to the closing reading when it was read after the month."""
    first, last = session.month, next_month(session.month) - timedelta(days=1)
    read = (state or {}).get("end_day")
    return first, max(last, date.fromisoformat(read)) if read else last


def cached(db, key, compute):
    """Per-request memo (the SQLAlchemy session lives for one request): the month's logbook rows, holidays and the
    vehicle's history do not change while a draft is being recalculated, but are needed by many helpers."""
    memo = db.info.setdefault("assistant", {})
    if key not in memo:
        memo[key] = compute()
    return memo[key]


def expected_start(db, vehicle, month):
    previous = db.scalar(select(Trip).where(Trip.vehicle_id == vehicle.id, Trip.day < month)
                         .order_by(Trip.day.desc(), Trip.end_odo.desc()).limit(1))
    return previous.end_odo if previous else vehicle.initial_odo


def catalogue(db, vehicle):
    return cached(db, ("catalogue", vehicle.id), lambda: list(db.scalars(
        select(Destination).where(Destination.vehicle_id == vehicle.id).order_by(Destination.name))))


def holidays(db, vehicle):
    return cached(db, ("holidays", vehicle.id), lambda: set(db.scalars(select(Holiday.day).where(Holiday.vehicle_id == vehicle.id))))


def workdays(db, vehicle, start, stop, fallback=True):
    """Weekdays without a vehicle holiday in start..stop; with `fallback`, every day when there is no such day."""
    days = [start + timedelta(days=i) for i in range((stop - start).days + 1)]
    free = holidays(db, vehicle)
    work = [day for day in days if day.weekday() < 5 and day not in free]
    return work or (days if fallback else [])


def norm(vehicle, category):
    return D(norm_rate(vehicle, category))


def history_km(db, vehicle, destination, origin=None):
    """Length of this vehicle's last recorded trip to the destination from the same origin (trips without an origin
    count too); manual trips are preferred over earlier estimates (monthly drafts, Excel estimates)."""
    name = planner.normalized(destination or "")
    if not name:
        return None
    start = planner.normalized(origin or distances.HOME)
    rows = cached(db, ("history", vehicle.id), lambda: [
        (planner.normalized(dest), planner.normalized(place or ""), length, draft) for dest, place, length, draft in db.execute(
            select(Trip.destination, Trip.origin, Trip.end_odo - Trip.start_odo, Trip.draft_id.is_not(None) | Trip.estimated)
            .where(Trip.vehicle_id == vehicle.id, Trip.destination != "").order_by(Trip.day.desc()).limit(500))])
    same = [(length, draft) for dest, place, length, draft in rows if dest == name and length > 0 and place in ("", start)]
    lengths = [length for length, draft in same if not draft] or [length for length, _ in same]
    return lengths[0] if lengths else None   # newest first: the same km as last time


def known_km(db, vehicle, state, destination, origin=None):
    """Round-trip km: what this vehicle really drove there (logbook history), then its catalogue for this origin
    (implausibly short entries are skipped), then the Žilina table."""
    origin = origin or state.get("origin") or distances.HOME
    recorded = history_km(db, vehicle, destination, origin)
    if recorded and (recorded >= 20 or distances.is_city(destination)):   # same sanity rule as for the catalogue below
        return recorded
    name = planner.normalized(destination or "")
    matches = [item for item in catalogue(db, vehicle) if planner.normalized(item.name) == name
               and (not item.origin or planner.normalized(item.origin) == planner.normalized(origin))
               and (item.distance * 2 >= 20 or distances.is_city(destination))]
    if matches:
        return matches[0].distance * 2
    return distances.round_trip(destination, origin)


def month_rows(db, vehicle, month, last=None):
    """Trips and fuel purchases of the month (up to `last`, the draft's last day) already in the logbook."""
    stop = last + timedelta(days=1) if last else next_month(month)
    def load():
        trips = list(db.scalars(select(Trip).where(Trip.vehicle_id == vehicle.id, Trip.day >= month, Trip.day < stop)
                                .order_by(Trip.day, Trip.start_odo, Trip.id)))
        fuels = list(db.scalars(select(Fuel).where(Fuel.vehicle_id == vehicle.id, Fuel.day >= month, Fuel.day < stop)
                                .order_by(Fuel.day, Fuel.clock, Fuel.id)))
        return trips, fuels
    return cached(db, ("month", vehicle.id, month, stop), load)


def month_trips(db, vehicle, month, last=None):
    """Trips already saved in the month: estimates from an earlier monthly draft can be replaced, manual ones stay
    and the draft only fills the kilometres between them."""
    rows = month_rows(db, vehicle, month, last)[0]
    replaceable = [row for row in rows if row.draft_id]
    manual = [row for row in rows if not row.draft_id]
    return dict(count=len(rows), replaceable=len(replaceable), manual=len(manual),
                km=sum(row.end_odo - row.start_odo for row in replaceable),
                manual_km=sum(row.end_odo - row.start_odo for row in manual), ids=[row.id for row in replaceable])


def saved_rows(db, vehicle, session, state):
    """Fuel purchases and trips of the month already in the logbook (e.g. a FleetCor invoice, trips entered by hand).
    They are read-only in the draft; trips replaced by this draft (earlier estimates) are left out."""
    trips, fuels = month_rows(db, vehicle, session.month, month_bounds(session, state)[1])
    if state.get("replace_existing"):
        trips = [trip for trip in trips if not trip.draft_id]
    return trips, fuels


def existing_text(info, month):
    return (f"Mesiac {month.month}/{month.year} už obsahuje jazdy uložené skôr ako mesačný odhad: {info['replaceable']} "
            f"({km(info['km'])}). Ak ich chcete nahradiť týmto návrhom, zapnite vľavo voľbu „Nahradiť uložený odhad“. Staré "
            "jazdy sa odstránia až pri schválení výkazu, v tej istej transakcii.")


def saved_text(db, vehicle, session, state):
    """Greeting line about rows loaded from the logbook."""
    trips, fuels = saved_rows(db, vehicle, session, state)
    manual = [trip for trip in trips if not trip.draft_id]
    parts = []
    if fuels:
        parts.append(f"{len(fuels)} {plural(len(fuels), 'tankovanie', 'tankovania', 'tankovaní')} "
                     f"({liters(sum((f.liters for f in fuels), D(0)))})")
    if manual:
        parts.append(f"{len(manual)} {plural(len(manual), 'jazdu', 'jazdy', 'jázd')} "
                     f"({km(sum(t.end_odo - t.start_odo for t in manual))})")
    if not parts:
        return ""
    text = f"Z knihy jázd som načítal {' a '.join(parts)} z tohto mesiaca. Vidíte ich v prehľade so štítkom „v knihe“ a započítam ich."
    if fuels:
        text += " Bločky k týmto tankovaniam už nenahrávajte, započítali by sa dvakrát."
    return text


def decimal_text(value, places):
    return str(rounded(D(str(value)), places)) if value is not None else None


def remove_file(db, state, file_id):
    state["files"] = [item for item in state["files"] if item["id"] != file_id]
    if not any(item.get("file_id") == file_id for item in state["receipts"]):
        db.execute(delete(AssistantFile).where(AssistantFile.id == file_id))


# --- Receipts ---------------------------------------------------------------------------------

def default_vat(day):
    return "23" if (day or date.today().isoformat()) >= "2025-01-01" else "20"


def receipt_checks(db, vehicle, session, state):
    """Mark missing fields and possible duplicates; returns problems that block approval."""
    first, last = month_bounds(session, state)
    existing = month_rows(db, vehicle, session.month, last)[1]
    problems = []
    receipts = sorted(state["receipts"], key=lambda r: (r.get("day") or "9999", r["id"]))
    for index, receipt in enumerate(receipts):
        missing = [field for field in ("day", "liters", "gross") if not receipt.get(field)]
        if receipt.get("currency") and receipt["currency"] != "EUR":
            missing.append("currency")
        receipt["missing"] = missing
        if missing:
            names = {"day": "dátum", "liters": "litre", "gross": "suma", "currency": "suma v EUR"}
            problems.append(f"Bloček {receipt['id']}: doplňte {', '.join(names[m] for m in missing)}.")
        if receipt.get("day") and not first.isoformat() <= receipt["day"] <= last.isoformat():
            problems.append(f"Bloček {receipt['id']} má dátum {sk_day(receipt['day'])} mimo vybraného mesiaca.")
        elif receipt.get("day") and receipt["day"] < vehicle.start_date.isoformat():
            problems.append(f"Bloček {receipt['id']} je pred začiatkom evidencie vozidla ({sk_day(vehicle.start_date)}).")
        if receipt.get("liters") and D(receipt["liters"]) > vehicle.capacity:
            problems.append(f"Bloček {receipt['id']}: {receipt['liters']} l presahuje kapacitu nádrže {rounded(vehicle.capacity)} l.")
        duplicate = None
        if receipt.get("day") and receipt.get("liters"):
            for other in receipts[:index]:
                if other.get("day") == receipt["day"] and other.get("liters") == receipt["liters"] and \
                        other.get("gross") == receipt.get("gross"):
                    duplicate = f"rovnaký ako bloček {other['id']}"
            for fuel in existing:
                if fuel.draft_id and fuel.day.isoformat() == receipt["day"] and abs(fuel.liters - D(receipt["liters"])) < D("0.01") \
                        and receipt.get("gross") and abs(fuel.gross - D(receipt["gross"])) < D("0.01"):
                    receipt["duplicate"] = f"tankovanie {sk_day(fuel.day)} je už uložené z mesačného sprievodcu"
                    receipt["duplicate_saved"] = True
                    problems.append(f"Bloček {receipt['id']}: {receipt['duplicate']} ({rounded(fuel.liters)} l, "
                                    f"{rounded(fuel.gross)} €). Odstráňte ho, inak by sa tankovanie započítalo dvakrát.")
                    break
                same_amount = abs(fuel.liters - D(receipt["liters"])) < D("0.01") or \
                    (receipt.get("gross") and abs(fuel.gross - D(receipt["gross"])) < D("0.01"))
                if fuel.day.isoformat() == receipt["day"] and same_amount:
                    duplicate = f"podobné tankovanie {sk_day(fuel.day)} je už v evidencii ({rounded(fuel.liters)} l, {rounded(fuel.gross)} €)"
        if receipt.pop("duplicate_saved", False):
            continue
        receipt["duplicate"] = duplicate
        if duplicate and not receipt.get("duplicate_ok"):
            problems.append(f"Bloček {receipt['id']} je možná duplicita: {duplicate}. Odstráňte ho alebo potvrďte, že nejde o duplicitu.")
    for item in state["files"]:
        if item["status"] == "pending":
            problems.append(f"Súbor {item['name']} ešte nebol spracovaný.")
        elif item["status"] == "error":
            problems.append(f"Súbor {item['name']}: {item['error']} Spracujte ho znova, odstráňte ho alebo pridajte bloček ručne.")
    state["receipts"] = receipts
    return problems


def extract_pending(db, session, state, retry=False):
    """Send unprocessed uploads to the AI. Each processed file is committed so failures keep the draft.
    Files that already failed are sent again only on an explicit `retry` (the „Skúsiť znova“ button), not with
    every chat message: each attempt uploads the whole file again."""
    notes, changed = [], []
    for item in state["files"]:
        if item["status"] != "pending" and not (retry and item["status"] == "error"):
            continue
        stored = db.get(AssistantFile, item["id"])
        if not stored:
            item.update(status="error", error="Súbor sa nenašiel.")
            continue
        if state["gemini_calls"] >= MAX_AI_CALLS:
            raise ai.AssistantError("Koncept dosiahol limit volaní asistenta. Zvyšné údaje doplňte ručne.")
        state["gemini_calls"] += 1
        spend(session.user_id)
        try:
            result = ai.extract_receipt(stored.data, stored.mime)
        except ai.AssistantError as error:
            item.update(status="error", error=str(error))
            store(session, state)
            db.commit()
            raise
        state["receipts"] = [r for r in state["receipts"] if r.get("file_id") != item["id"]]
        if not result.is_receipt or not result.receipts:
            item.update(status="error", error="V súbore sa nenašiel doklad o tankovaní.")
            notes.append(f"V súbore {item['name']} som nenašiel doklad o tankovaní.")
            continue
        for fields in result.receipts[:10]:
            receipt = dict(id=next_id(state, "B"), file_id=item["id"], file_name=item["name"], source="ai",
                           duplicate_ok=False, unreadable=[])
            receipt.update(clean_receipt(fields))
            # Only fields that are both reported illegible and actually empty need the user's attention.
            receipt["unreadable"] = sorted({name for name in fields.unreadable
                                            if name in {"day", "station", "liters", "gross"} and not receipt.get(name)})
            state["receipts"].append(receipt)
            changed.append(receipt["id"])
        item.update(status="done", error=None)
    return notes, changed


def clean_receipt(fields):
    """Turn the model's loosely typed values into draft values; anything implausible becomes empty."""
    values = {}
    try:
        values["day"] = date.fromisoformat(fields.day).isoformat() if fields.day else None
    except ValueError:
        values["day"] = None
    values["station"] = (fields.station or "").strip()[:150]

    def amount(value, limit, places):
        try:
            return decimal_text(value, places) if value is not None and 0 < value <= limit else None
        except InvalidOperation:
            return None
    values["liters"] = amount(fields.liters, 1000, "0.001")
    values["gross"] = amount(fields.gross, 10000, "0.01")
    values["vat"] = decimal_text(fields.vat, "0.01") if fields.vat is not None and 0 <= fields.vat <= 100 else default_vat(values["day"])
    values["currency"] = (fields.currency or "EUR").strip().upper()[:3] or "EUR"
    values["odo"] = fields.odo if fields.odo is not None and 0 <= fields.odo <= 10_000_000 else None
    return values


# --- Schedule ---------------------------------------------------------------------------------
#
# Odometer readings that are known (receipts with an odometer, trips kept in the logbook, the closing reading) cut the
# month into segments whose kilometres are fixed; `distribute` splits each segment's kilometres between its trips by
# their usual length. Refuels without an odometer (FleetCor invoices, most receipts) do not cut anything.

Frame = namedtuple("Frame", "points spans close")  # anchors (day, odo), kept trips (day, start, end), closing (day, odo)


def next_trip(db, vehicle, close_day):
    """The first trip in the logbook after the closing reading day (the closing reading must meet its start)."""
    return db.scalar(select(Trip).where(Trip.vehicle_id == vehicle.id, Trip.day > close_day)
                     .order_by(Trip.day, Trip.end_odo, Trip.id).limit(1))


def anchors(db, vehicle, session, state):
    """Odometer readings the schedule must hit: fuel purchases and draft receipts with an odometer, kept trips."""
    fuels = month_rows(db, vehicle, session.month, month_bounds(session, state)[1])[1]
    points = {(fuel.day, fuel.odo) for fuel in fuels if fuel.odo is not None}
    points |= {(date.fromisoformat(r["day"]), r["odo"]) for r in state["receipts"] if r.get("odo") is not None and r.get("day")}
    for day, start, end in kept_spans(db, vehicle, session, state):
        points |= {(day, start), (day, end)}
    month_end = next_month(session.month) - timedelta(days=1)
    if state.get("month_end_odo") is not None and state.get("end_day") and state["end_day"] > month_end.isoformat():
        points.add((month_end, state["month_end_odo"]))   # stav na konci mesiaca zadaný ručne (odčítané až v ďalšom mesiaci)
    return sorted(points)


def kept_spans(db, vehicle, session, state):
    """(day, start odo, end odo) of trips that stay in the logbook; the draft plans only the kilometres between them."""
    return [(trip.day, trip.start_odo, trip.end_odo) for trip in saved_rows(db, vehicle, session, state)[0]]


def closing(db, vehicle, session, state):
    """The draft's closing anchor (day, odometer, estimated).

    The closing reading can carry the day it was read: trips are planned only up to that day. Read after the month,
    the draft reaches into the next month up to that day (`month_bounds`), so the reading is never estimated."""
    last = month_bounds(session, state)[1]
    read = date.fromisoformat(state["end_day"]) if state.get("end_day") else last
    return read, state["end_odo"], False


def closing_text(db, vehicle, session, state):
    day, odo, estimated = closing(db, vehicle, session, state)
    if odo is None or not state.get("end_day"):
        return ""
    read = date.fromisoformat(state["end_day"])
    if read > next_month(session.month) - timedelta(days=1):
        return f"Tachometer ste odčítali {sk_day(read)}, jazdy preto navrhujem až do tohto dňa (aj v ďalšom mesiaci)."
    if read < next_month(session.month) - timedelta(days=1):
        return f"Tachometer ste odčítali {sk_day(read)}, jazdy preto navrhujem iba do tohto dňa."
    return ""


def odometer_question(state):
    missing = [label for key, label in (("start_odo", "na začiatku"), ("end_odo", "na konci")) if state[key] is None]
    return f"Aký bol stav tachometra {' a '.join(missing)} mesiaca?" if missing else ""


def check_month(db, vehicle, session, state):
    """Backend rules for the month (closing, existing trips, odometer continuity); returns the planning Frame."""
    if odometer_question(state):
        raise Problem(odometer_question(state))
    if state["end_odo"] <= state["start_odo"]:
        raise Problem("Koncový stav tachometra musí byť vyšší ako počiatočný. Skontrolujte, prosím, obe hodnoty.")
    close_day, close_odo, _ = closing(db, vehicle, session, state)
    spans = kept_spans(db, vehicle, session, state)
    points = anchors(db, vehicle, session, state)
    try:
        planner.month_context(db, vehicle, session.month, state["start_odo"], close_odo, today(), points, stop=close_day + timedelta(days=1),
                              replaceable=state.get("replace_existing", False), keep_manual=True,
                              shorten_next=state.get("shorten_next", False))
    except planner.PlanError as error:
        message = str(error)
        if "Mesiac už obsahuje jazdy" in message:
            message = existing_text(month_trips(db, vehicle, session.month, close_day), session.month)
        following = next_trip(db, vehicle, close_day)
        if "Nasledujúci mesiac začína" in message and following:
            message = (f"V knihe je jazda {sk_day(following.day)} ({following.destination or 'bez cieľa'}) od "
                       f"{km(following.start_odo)}, takže stav na konci nemôže byť {km(close_odo)}. ")
            if following.start_odo < close_odo < following.end_odo:
                message += (f"Ak je {km(close_odo)} správne, zapnite v prehľade voľbu „Skrátiť jazdu {sk_day(following.day)}“: "
                            f"pri uložení bude začínať na {km(close_odo)}. Inak opravte koncový stav.")
            else:
                message += "Opravte koncový stav alebo túto jazdu v Jazdách."
        if "Tachometre tankovaní" in message:
            details = ", ".join(f"{sk_day(day)} {km(odo)}" for day, odo in points)
            source = "na bločkoch a v uložených jazdách" if spans else "na bločkoch"
            message = (f"Stavy tachometra {source} ({details}) nesedia s rozsahom {km(state['start_odo'])} – "
                       f"{km(state['end_odo'])} alebo nejdú chronologicky. Ktorá hodnota je správna?")
        raise Problem(message) from error
    return Frame(points, spans, (close_day, close_odo))


def segments_for(session, state, vehicle, frame):
    """Odometer segments between anchors. A segment covered by a trip kept in the logbook is `fixed`: draft trips
    never go there and its kilometres are already accounted for."""
    result, prior_day, prior_odo = [], max(session.month, vehicle.start_date), state["start_odo"]
    for day, odo in [*frame.points, frame.close]:
        fixed = odo > prior_odo and prior_day == day and any(
            span_day == day and start <= prior_odo and odo <= end for span_day, start, end in frame.spans)
        result.append(dict(first=prior_day, last=day, start=prior_odo, end=odo, budget=odo - prior_odo, trips=[], fixed=fixed))
        prior_day, prior_odo = day, odo
    return result


def assign(segments, trips):
    """Place trips (sorted by day) into odometer segments, preferring empty segments on shared days."""
    current = 0
    for trip in trips:
        day = date.fromisoformat(trip["day"])
        options = [i for i, s in enumerate(segments) if i >= current and s["first"] <= day <= s["last"] and not s["fixed"]]
        if not options and day > segments[-1]["last"]:
            raise Problem(f"Jazda {trip['id']} ({sk_day(day)}) je po dni odčítania tachometra ({sk_day(segments[-1]['last'])}). "
                          "Opravte jej dátum alebo dátum odčítania.")
        if not options:
            raise Problem(f"Jazda {trip['id']} ({sk_day(day)}) nenadväzuje chronologicky na tankovania. Skontrolujte jej dátum.")
        index = next((i for i in options if segments[i]["budget"] > 0 and not segments[i]["trips"]),
                     next((i for i in options if segments[i]["budget"] > 0), options[0]))
        if trip.get("anchor_slot") is not None:   # dragged before/after the day's refuels with an odometer
            passed = {i: sum(1 for s in segments[:i] if s["last"] == day) for i in options}
            fitting = [i for i in options if passed[i] <= trip["anchor_slot"]]
            index = max(fitting, key=lambda i: (passed[i], -i)) if fitting else index
        segments[index]["trips"].append(trip)
        current = index


def distribute(segments):
    """Exact integer kilometres per segment, keeping confirmed distances and weighting the rest."""
    problems = []
    for segment in segments:
        if segment["fixed"]:
            continue
        trips, budget = segment["trips"], segment["budget"]
        span = f"medzi {sk_day(segment['first'])} ({km(segment['start'])}) a {sk_day(segment['last'])} ({km(segment['end'])})"
        if budget > 0 and not trips:
            problems.append(f"Tachometer {span} pribudol o {km(budget)}, ale v tomto období nie je žiadna jazda. Kam ste vtedy išli?")
            continue
        if budget == 0 and trips:
            problems.append(f"Jazdy {', '.join(t['id'] for t in trips)} sú {span}, kde sa tachometer nezmenil. Majú iný dátum?")
            continue
        fixed = [t for t in trips if t.get("km_confirmed")]
        free = [t for t in trips if not t.get("km_confirmed")]
        remaining = budget - sum(t["distance"] for t in fixed)
        if (not free and remaining != 0) or (free and remaining < len(free)):
            problems.append(f"Potvrdené kilometre jázd {', '.join(t['id'] for t in fixed)} nesedia s tachometrom {span} "
                            f"(k dispozícii je {km(budget)}). Ktorú vzdialenosť mám upraviť?")
            continue
        if not free:
            continue
        known = [t["approximate_km"] for t in free if t.get("approximate_km")]
        fallback = D(sum(known)) / len(known) if known else D(1)
        weights = [D(t.get("approximate_km") or fallback) for t in free]
        spare = remaining - len(free)
        quotas = [D(spare) * w / sum(weights) for w in weights]
        lengths = [1 + int(q) for q in quotas]
        order = sorted(range(len(free)), key=lambda i: (quotas[i] - int(quotas[i]), -i), reverse=True)
        for index in order[:remaining - sum(lengths)]:
            lengths[index] += 1
        for trip, distance in zip(free, lengths):
            trip["distance"] = distance
    return problems


def after_reading(state, close_day):
    """Draft trips after the closing reading day: they keep their km, continue the odometer from the reading and are
    saved with the month, but the month's checks (km sum, tank) cover only the trips up to the reading."""
    return [t for t in state["trips"] if t["day"] > close_day.isoformat()]


def place(session, state, vehicle, frame):
    """Segments with the draft trips assigned and their kilometres distributed; returns (segments, problems)."""
    segments = segments_for(session, state, vehicle, frame)
    later = after_reading(state, frame.close[0])
    assign(segments, [t for t in state["trips"] if t not in later])
    return segments, distribute(segments)


def chain(state, segments=None):
    """Odometers of draft trips: within each segment from its start reading (kept trips sit between segments)."""
    if segments is None:
        segments = [dict(start=state["start_odo"] or 0, trips=state["trips"])]
    for segment in segments:
        odo = segment["start"]
        for trip in segment["trips"]:
            trip["start_odo"], trip["end_odo"] = odo, odo + (trip.get("distance") or 0)
            odo = trip["end_odo"]


def sort_trips(state):
    state["trips"].sort(key=lambda t: (t["day"], t.get("order", 0)))
    for index, trip in enumerate(state["trips"]):
        trip["order"] = index


# --- Fuel -------------------------------------------------------------------------------------

def tank_opening(db, vehicle, month):
    """Tank level at the start of the month by the ledger (it replays the vehicle's whole history, so once a request)."""
    def compute():
        history = [row for row in ledger(db, vehicle) if row["day"] < month.isoformat()]
        return D(history[-1]["end_liters"]) if history else D(vehicle.initial_liters)
    return cached(db, ("opening", vehicle.id, month), compute)


def prior_window(db, vehicle, month):
    """Start of the refuel window that is open at the month start: the tank level after the last refuel (or at the
    frozen date) and the live logbook trips since then, as (level, [(km, category)]). Those trips share the litres of
    the month's first refuel with the draft trips, exactly as the ledger will count them after approval."""
    def compute():
        frozen = frozen_until(db, vehicle).isoformat()
        rows = [row for row in ledger(db, vehicle) if row["day"] < month.isoformat()]
        trips = []
        while rows and rows[-1]["type"] == "trip" and rows[-1]["day"] > frozen:
            trips.insert(0, rows.pop())
        if not trips:
            return tank_opening(db, vehicle, month), []
        return D(trips[0]["start_liters"]), [(row["distance"], row["category"]) for row in trips]
    return cached(db, ("prior", vehicle.id, month), compute)


def planning_rate(vehicle, state):
    """Norm consumption (l/100 km) of the draft trips, weighted by their length."""
    weights = [(D(t.get("distance") or 1), t["category"]) for t in state["trips"]]
    total = sum((w for w, _ in weights), D(0))
    if not total:
        return D(vehicle.outside_rate)
    return sum((w * norm(vehicle, c) for w, c in weights), D(0)) / total


def recalculate(db, vehicle, session, state):
    """Re-run all backend checks on the draft trips (odometer chain, km per segment). Returns the problems."""
    sort_trips(state)
    if not state["trips"]:
        return []
    segments = None
    try:
        frame = check_month(db, vehicle, session, state)
        early = [t["id"] for t in state["trips"] if t["day"] < vehicle.start_date.isoformat()]
        if early:
            raise Problem(f"Jazdy {', '.join(early)} sú pred začiatkom evidencie vozidla ({sk_day(vehicle.start_date)}). Opravte ich dátum.")
        segments, problems = place(session, state, vehicle, frame)
        later = after_reading(state, frame.close[0])
        if later:
            segments.append(dict(start=frame.close[1], trips=later))
            blank = [t["id"] for t in later if not t.get("distance")]
            if blank:
                problems = problems + [f"Jazdy {', '.join(blank)} sú po odčítaní tachometra, doplňte im kilometre."]
            following = next_trip(db, vehicle, frame.close[0])
            if following:
                problems = problems + [f"Jazdy {', '.join(t['id'] for t in later)} sú po odčítaní tachometra, ale v knihe už je "
                                       f"jazda {sk_day(following.day)} ({following.destination or 'bez cieľa'}). Zapíšte ich tam."]
    except Problem as problem:
        problems = [str(problem)]
    chain(state, segments)
    for trip in state["trips"]:
        ratio = D(trip["distance"]) / trip["approximate_km"] if trip.get("approximate_km") and trip.get("distance") else D(1)
        trip["warning"] = (f"Vzdialenosť sa líši od odhadu {km(trip['approximate_km'])} o viac ako 30 %."
                           if abs(ratio - 1) > D("0.3") and not trip.get("km_confirmed") else None)
    unnamed = [t["id"] for t in state["trips"] if not (t.get("destination") or "").strip() or t["destination"] == NO_DESTINATION]
    if unnamed:
        problems = problems + [f"Jazdy {', '.join(unnamed)} nemajú cieľ. Doplňte, kam ste išli."]
    if not problems:
        state["fingerprint"] = cached(db, ("fingerprint", vehicle.id), lambda: planner.fingerprint(db, vehicle))
    return problems


# --- Operations -------------------------------------------------------------------------------

def apply_operation(db, vehicle, session, state, op):
    """Apply one allowed change to a concrete draft row. Returns the affected row ids."""
    first, last = month_bounds(session, state)
    month_end = next_month(first) - timedelta(days=1)
    if op.day and not first <= op.day <= last:
        raise Problem(f"Dátum {sk_day(op.day)} nie je vo vybranom mesiaci.")
    if op.day and op.day < vehicle.start_date:
        raise Problem("Dátum predchádza začiatku evidencie vozidla.")
    if op.action == "refresh":   # a saved row changed in the logbook (e.g. a fuel's odometer): only recompute
        return []
    if op.action == "set_shorten_next":
        state["shorten_next"] = bool(op.replace)
        return ["odo"]
    if op.action == "set_replace":
        info = month_trips(db, vehicle, session.month, last)
        state["replace_existing"] = bool(op.replace and info["replaceable"])
        return ["existing"]
    if op.action == "set_odometers":
        if op.start_odo is not None and op.start_odo != expected_start(db, vehicle, session.month):
            raise Problem(f"Začiatok mesiaca je daný knihou jázd: {km(expected_start(db, vehicle, session.month))} (koniec poslednej "
                          "jazdy pred týmto mesiacom). Ak nesedí, opravte najprv tú jazdu v Jazdách.")
        for key in ("start_odo", "end_odo"):
            if getattr(op, key) is not None:
                state[key] = getattr(op, key)
            if key in op.clear:
                state[key] = None
        if op.end_day:
            if op.end_day < max(first, vehicle.start_date) or op.end_day > min(month_end + timedelta(days=31), today()):
                raise Problem(f"Dátum odčítania tachometra musí byť od {sk_day(max(first, vehicle.start_date))} "
                              f"do {sk_day(min(month_end + timedelta(days=31), today()))}.")
            state["end_day"] = None if op.end_day == month_end else op.end_day.isoformat()
        if "end_day" in op.clear:
            state["end_day"] = None
        if op.month_end_odo is not None:
            low, high = state["start_odo"] or 0, state["end_odo"]
            if high is None or not low <= op.month_end_odo <= high:
                raise Problem(f"Stav na konci mesiaca musí byť medzi {km(low)} a {km(high or 0)}.")
            state["month_end_odo"] = op.month_end_odo
        if "month_end_odo" in op.clear or not state.get("end_day") or state["end_day"] <= month_end.isoformat():
            state["month_end_odo"] = None
        return ["odo"]
    if op.action in {"update_trip", "delete_trip"}:
        trip = find(state, "trips", op.row)
        if op.action == "delete_trip":
            state["trips"].remove(trip)
            return []
        if op.day:
            trip.update(day=op.day.isoformat(), day_confirmed=True, order=-1 if op.day.isoformat() < trip["day"] else 10**6)
            trip.pop("anchor_slot", None)
        if op.destination is not None:
            trip["destination"] = op.destination
            trip["category"] = "mesto" if distances.is_city(op.destination) else "mimo mesto"   # the type follows the destination
            known = known_km(db, vehicle, state, op.destination)
            trip["approximate_km"] = known or trip.get("approximate_km")
            # a destination driven before gets the same km as last time; city km come from the UI (random) or the odometer
            if known and not op.km and not distances.is_city(op.destination):
                trip.update(distance=known, km_confirmed=True)
        for key in ("origin", "category", "purpose"):
            if getattr(op, key) is not None:
                trip[key] = getattr(op, key)
        if op.km:
            trip.update(distance=op.km, km_confirmed=True)
        if "km" in op.clear:
            trip["km_confirmed"] = False
        return [trip["id"]]
    if op.action == "reorder":
        return reorder_day(db, vehicle, session, state, op)
    if op.action == "add_trip":
        if len(state["trips"]) >= MAX_TRIPS:
            raise Problem(f"Koncept môže mať najviac {MAX_TRIPS} jázd.")
        if not op.destination:
            raise Problem("Pri novej jazde uveďte cieľ.")
        day = op.day
        if not day:  # no date given: first free workday, flagged as an estimate
            used = {t["day"] for t in state["trips"]}
            options = workdays(db, vehicle, max(first, vehicle.start_date), min(last, closing(db, vehicle, session, state)[0]))
            day = next((d for d in options if d.isoformat() not in used), options[len(options) // 2])
        length = op.km or known_km(db, vehicle, state, op.destination)
        trip = dict(id=next_id(state, "J"), day=day.isoformat(), origin=op.origin or state["origin"] or distances.HOME,
                    destination=op.destination,
                    category=op.category or ("mesto" if distances.is_city(op.destination) else "mimo mesto"), purpose=op.purpose or PURPOSE,
                    approximate_km=length, distance=length or 1, day_confirmed=bool(op.day), km_confirmed=bool(length), order=10**6)
        state["trips"].append(trip)
        return [trip["id"]]
    if op.action == "delete_file":
        item = next((f for f in state["files"] if f["id"] == op.row), None)
        if not item:
            raise Problem("Súbor sa v koncepte nenašiel.")
        state["receipts"] = [r for r in state["receipts"] if r.get("file_id") != item["id"]]
        remove_file(db, state, item["id"])
        return []
    if op.action == "add_receipt":
        if len(state["receipts"]) >= 60:
            raise Problem("Koncept môže mať najviac 60 bločkov.")
        receipt = dict(id=next_id(state, "B"), file_id=None, file_name=None, source="ručne",
                       duplicate_ok=False, unreadable=[], day=op.day.isoformat() if op.day else None,
                       station=op.station or "", liters=decimal_text(op.liters, "0.001"), gross=decimal_text(op.gross, "0.01"),
                       currency=op.currency or "EUR", vat=decimal_text(op.vat, "0.01") if op.vat is not None else default_vat(op.day and op.day.isoformat()),
                       odo=op.odo)
        state["receipts"].append(receipt)
        return [receipt["id"]]
    receipt = find(state, "receipts", op.row)
    if op.action == "delete_receipt":
        state["receipts"].remove(receipt)
        if receipt.get("file_id") and not any(r.get("file_id") == receipt["file_id"] for r in state["receipts"]):
            remove_file(db, state, receipt["file_id"])
        return []
    if op.action == "dismiss_duplicate":
        receipt["duplicate_ok"] = True
        return [receipt["id"]]
    changes = {}
    if op.day:
        changes["day"] = op.day.isoformat()
        if changes["day"] != receipt.get("day"):
            receipt.pop("slot", None)   # its place among the trips belonged to the old day
    if op.station is not None:
        changes["station"] = op.station
    if op.liters is not None:
        changes["liters"] = decimal_text(op.liters, "0.001")
    if op.gross is not None:
        changes["gross"] = decimal_text(op.gross, "0.01")
    if op.vat is not None:
        changes["vat"] = decimal_text(op.vat, "0.01")
    if op.currency:
        changes["currency"] = op.currency
    if op.odo is not None:
        changes["odo"] = op.odo
    for key in op.clear:
        if key in {"odo", "day", "liters", "gross"}:
            changes[key] = None
    changes = {key: value for key, value in changes.items() if receipt.get(key) != value}
    if changes:
        receipt.update(changes)
        receipt["unreadable"] = [name for name in receipt.get("unreadable", []) if name not in changes]
        receipt["duplicate_ok"] = False
    return [receipt["id"]]


def reorder_day(db, vehicle, session, state, op):
    """The user dragged the day's rows into the order they happened. Draft trips take that order among themselves
    (kept trips stay where their odometer puts them); a refuel without an odometer remembers how many of the day's
    trips came before it (`slot`), saved ones in state["fuel_slots"]. Refuels with an odometer stay where their reading
    is; a trip dragged before or after one remembers how many of the day's readings precede it (`anchor_slot`), so
    `assign` puts it into the odometer segment on that side."""
    if not op.day:
        raise Problem("Chýba deň, ktorého poradie sa mení.")
    day = op.day.isoformat()
    kept, fuels = saved_rows(db, vehicle, session, state)
    trips = {t["id"]: t for t in state["trips"] if t["day"] == day}
    trips |= {f"kniha-j{t.id}": None for t in kept if t.day == op.day}
    soft = {r["id"]: r for r in state["receipts"] if r.get("day") == day and r.get("odo") is None}
    soft |= {f"kniha-t{f.id}": f for f in fuels if f.day == op.day and f.odo is None}
    rows = [row for row in op.rows if row in trips or row in soft]
    if len(set(rows)) != len(rows) or set(rows) != set(trips) | set(soft):
        raise Problem("Poradie sa medzičasom zmenilo. Obnovte stránku a presuňte riadok znova.")
    moved = [trips[row] for row in rows if trips.get(row)]
    for trip, order in zip(moved, sorted(t["order"] for t in moved)):
        trip.update(order=order, day_confirmed=True)
    # odometer readings of the day (refuels with an odometer, logbook trips: start and end) that come before each trip
    weight = {r["id"]: 1 for r in state["receipts"] if r.get("day") == day and r.get("odo") is not None}
    weight |= {f"kniha-t{f.id}": 1 for f in fuels if f.day == op.day and f.odo is not None}
    weight |= {f"kniha-j{t.id}": 2 for t in kept if t.day == op.day}
    for position, row in enumerate(op.rows):
        if trips.get(row):
            trips[row]["anchor_slot"] = sum(weight.get(r, 0) for r in op.rows[:position]) if weight else None
    slots = state.setdefault("fuel_slots", {})
    for position, row in enumerate(rows):
        if row in soft:
            slot = sum(1 for earlier in rows[:position] if earlier in trips)
            if row.startswith("kniha-t"):
                slots[row] = slot
            else:
                soft[row]["slot"] = slot
    return [t["id"] for t in moved] + [row for row in rows if row in soft and not row.startswith("kniha-")]


def slot_odo(ends, slot):
    """Sort odometer of a refuel without its own reading, `slot` trips into the day (ends = the day's trip end odometers):
    right after that trip, or before the first one; None keeps the default place after the day's trips."""
    if slot is None or slot >= len(ends):
        return None
    return ends[slot - 1] if slot else -1


def day_ends(kept, trips):
    ends = {}
    for day, end in [(t.day.isoformat(), t.end_odo) for t in kept] + [(t["day"], t.get("end_odo") or 0) for t in trips]:
        ends.setdefault(day, []).append(end)
    return {day: sorted(values) for day, values in ends.items()}


def slot_reading(kept, trips, day, slot):
    """Odometer written at approval for a refuel the user placed `slot` trips into its day (the ledger orders refuels
    without a reading by clock only): the start of the next trip, or the end of the day's last one."""
    spans = sorted([(t.start_odo, t.end_odo) for t in kept if t.day.isoformat() == day]
                   + [(t["start_odo"], t["end_odo"]) for t in trips if t["day"] == day], key=lambda span: span[1])
    if slot is None or not spans:
        return None
    return spans[slot][0] if slot < len(spans) else spans[-1][1]


# --- View -------------------------------------------------------------------------------------

def liters(value):
    return f"{rounded(D(value), '0.1')} l".replace(".", ",")


def tank_balance(db, vehicle, session, state):
    """The draft's tank exactly like the logbook (ledger.window_rates): every refuel fills the tank (or to the measured
    level), so the trips since the previous refuel burned (level then) − (full − refuel litres), split by km with city km
    weighted by the norm ratio. Trips after the month's last refuel use the norm (estimate). Refuels get the ledger's
    warnings (no trips before it, does not fit, average above / far below the norm), which the user fixes by adding or
    removing trips."""
    later = after_reading(state, closing(db, vehicle, session, state)[0])
    state = {**state, "trips": [t for t in state["trips"] if t not in later]}
    kept, fuels = saved_rows(db, vehicle, session, state)
    capacity, alpha = D(vehicle.capacity), D(vehicle.city_rate) / D(vehicle.outside_rate)
    events = []  # (sort key, row id, km or None, category, refuelled litres or None, measured level after refuel)
    ends, slots = day_ends(kept, state["trips"]), state.get("fuel_slots", {})
    # rows saved in the logbook get keys "kniha-j<id>" / "kniha-t<id>" so the draft can show them read-only
    for trip in kept:
        events.append(((trip.day.isoformat(), trip.end_odo, 0, "", trip.id), f"kniha-j{trip.id}",
                       trip.end_odo - trip.start_odo, trip.category, None, None))
    for fuel in fuels:   # without an odometer before 11:00 before the day's trips, else after them (as in the ledger)
        odo = fuel.odo if fuel.odo is not None else slot_odo(ends.get(fuel.day.isoformat(), []), slots.get(f"kniha-t{fuel.id}"))
        if odo is None:
            odo = -1 if "" < (fuel.clock or "") < "11:00" and f"kniha-t{fuel.id}" not in slots else 10**12
        events.append(((fuel.day.isoformat(), odo, 1, fuel.clock, fuel.id), f"kniha-t{fuel.id}", None, None,
                       D(fuel.liters), fuel.measured))
    for index, trip in enumerate(state["trips"]):
        events.append(((trip["day"], trip.get("end_odo") or 0, 0, "", index), trip["id"],
                       trip.get("distance") or 0, trip["category"], None, None))
    for index, receipt in enumerate(state["receipts"]):
        if receipt.get("day") and receipt.get("liters"):
            odo = receipt["odo"] if receipt.get("odo") is not None else slot_odo(ends.get(receipt["day"], []), receipt.get("slot"))
            odo = 10**12 if odo is None else odo
            events.append(((receipt["day"], odo, 1, "", 10**6 + index), receipt["id"], None, None, D(receipt["liters"]), None))
    events.sort(key=lambda event: event[0])
    weight = lambda event: D(event[2]) * (alpha if event[3] == "mesto" else 1)  # noqa: E731
    start, earlier = prior_window(db, vehicle, session.month)
    # trips of the previous month since its last refuel belong to the first window (only their km count here)
    window = [((), f"pred-{index}", distance, category, None, None) for index, (distance, category) in enumerate(earlier)]
    rates, windows = {}, {}
    for event in events:
        if event[4] is None:
            window.append(event)
            continue
        target = D(event[5]) if event[5] is not None else capacity
        burned = max(start + event[4] - target, D(0))
        weighted = sum((weight(t) for t in window), D(0))
        outside = burned * 100 / weighted if weighted else D(0)
        rates.update({t[1]: outside * alpha if t[3] == "mesto" else outside for t in window})
        windows[event[1]] = dict(trips=[t[1] for t in window if t[0]], km=sum(t[2] for t in window), burned=burned,
                                 norm=sum((D(t[2]) * norm(vehicle, t[3]) / 100 for t in window), D(0)),
                                 over=start + event[4] - target, start=start)   # < 0: the refuel could not fill the tank
        window, start = [], target
    rates.update({t[1]: norm(vehicle, t[3]) for t in window})
    estimates = {t[1] for t in window}
    opening = start - sum((rates[f"pred-{i}"] * D(d) / 100 for i, (d, _c) in enumerate(earlier)), D(0)) if earlier \
        else tank_opening(db, vehicle, session.month)
    level, purchased, consumed, rows, warnings, days = opening, D(0), D(0), {}, [], {}
    tolerance, planned, first = tank_tolerance(vehicle), bool(state["trips"]), True
    for key, row_id, distance, category, refuel, measured in events:
        before = level
        if refuel is None:
            use = rates[row_id] * D(distance) / 100
            level -= use
            consumed += use
            rows[row_id] = dict(before=rounded(before, "0.1"), after=rounded(level, "0.1"), used=rounded(use, "0.1"),
                                per100=rounded(rates[row_id], "0.1"), estimate=row_id in estimates)
        else:
            label = f"Tankovanie {sk_day(key[0])}" + (" (v knihe)" if row_id.startswith("kniha-") else f" ({row_id})")
            info = windows[row_id]
            average = info["burned"] * 100 / info["km"] if info["km"] else None
            norm100 = info["norm"] * 100 / info["km"] if info["km"] else None
            if planned and not info["km"] and not first:
                warnings.append(f"{label}: medzi tankovaniami nie sú žiadne jazdy – doplňte jazdy pred týmto tankovaním.")
            elif planned and info["km"] and measured is None and info["over"] < -tolerance:
                warnings.append(f"{label}: s {liters(refuel)} by nádrž ({liters(capacity)}) nebola plná – na začiatku úseku "
                                f"v nej bolo {liters(info['start'])}. Skontrolujte litre na bločku alebo zadajte zmeraný stav nádrže.")
            elif planned and average is not None and average > norm100 + D("0.05"):
                warnings.append(f"{label}: spotreba {str(rounded(average, '0.1')).replace('.', ',')} l/100 km je nad normou "
                                f"{str(rounded(norm100, '0.1')).replace('.', ',')} – pravdepodobne chýbajú jazdy pred týmto tankovaním.")
            elif planned and average is not None and average < norm100 * D("0.7"):
                warnings.append(f"{label}: spotreba {str(rounded(average, '0.1')).replace('.', ',')} l/100 km je výrazne pod normou "
                                f"{str(rounded(norm100, '0.1')).replace('.', ',')} – skontrolujte, či nie je priveľa km.")
            level = D(measured) if measured is not None else capacity
            purchased += refuel
            rows[row_id] = dict(day=key[0], before=rounded(before, "0.1"), after=rounded(level, "0.1"), used=None, km=info["km"],
                                burned=rounded(info["burned"], "0.1"), per100=rounded(average, "0.1") if average is not None else None)
            for trip_id in info["trips"]:
                rows[trip_id]["window"] = row_id
            first = False
        days[key[0]] = rounded(level, "0.1")
    if planned and level < -tolerance:
        warnings.append(fuel_shortage_text(vehicle, state, kept, opening, purchased, consumed, level))
    if planned:
        norm_hints(vehicle, state, events, windows, estimates, rows)
    return dict(opening=rounded(opening, "0.1"), purchased=rounded(purchased, "0.1"), consumed=rounded(consumed, "0.1"),
                closing=rounded(level, "0.1"), capacity=rounded(capacity, "0.1"), planned=planned,
                rows=rows, days=days, warnings=warnings, order=[event[1] for event in events])


def norm_hints(vehicle, state, events, windows, estimates, rows):
    """How many km the trips since the previous refuel lack (or have too many) for the window's average to match the
    norm (km ≈ burned litres × 100 / norm), and which draft trip of the neighbouring window to move to fix it. The
    month's km are fixed by the odometer, so "adding km" means moving a trip across the refuel."""
    trips = {t["id"]: t for t in state["trips"]}
    order = [event[1] for event in events if event[4] is not None]
    for index, row_id in enumerate(order):
        info, row = windows[row_id], rows[row_id]
        if info["burned"] <= 0:   # the refuel did not fill the tank: the litres are wrong, not the km (own warning)
            continue
        norm100 = info["norm"] * 100 / info["km"] if info["km"] else D(vehicle.outside_rate)
        target = int(info["burned"] * 100 / norm100) if norm100 else 0
        gap = target - info["km"]
        ratio = info["burned"] * 100 / info["km"] / norm100 if info["km"] and norm100 else None
        row.update(norm100=rounded(norm100, "0.1"), norm_km=target, gap=int(round(gap, -1)),
                   status="ok" if abs(gap) < 10 or ratio is not None and D("0.9") <= ratio <= D("1.05") else "low" if gap > 0 else "high")
        if row["status"] == "ok":
            row["hint"] = None
            continue
        later = windows[order[index + 1]]["trips"] if index + 1 < len(order) else [t for t in estimates if t in trips]
        pool = [trips[t] for t in (later if gap > 0 else info["trips"]) if t in trips]
        # moving it must bring the average clearly closer; placeholder trips are no advice
        pool = [t for t in pool if abs(gap) / 3 <= t["distance"] < 2 * abs(gap) and t["destination"] != NO_DESTINATION]
        best = min(pool, key=lambda t: abs(t["distance"] - abs(gap)), default=None)
        text = (f"Pred týmto tankovaním je {km(info['km'])}, pre normu {str(rounded(norm100, '0.1')).replace('.', ',')} l/100 km "
                f"treba asi {km(target)}. ")
        if best:
            where = "sem" if gap > 0 else "za toto tankovanie"
            text += f"Presuňte {where} napríklad jazdu {best['destination']} {km(best['distance'])} ({sk_day(best['day'])})."
        else:
            text += (f"Pridajte jazdu približne {km(abs(row['gap']))} pred toto tankovanie." if gap > 0
                     else f"Uberte približne {km(abs(row['gap']))} z jázd pred týmto tankovaním.")
        row["hint"] = text


def fuel_shortage_text(vehicle, state, kept, opening, purchased, consumed, level):
    rate = planning_rate(vehicle, state)
    if rate <= 0:
        return f"Na konci mesiaca by nádrž podľa normy bola na {liters(level)}. Chýba tankovanie alebo sú kilometre privysoké."
    available = opening + purchased
    month_km = sum(t.get("distance") or 0 for t in state["trips"]) + sum(t.end_odo - t.start_odo for t in kept)
    return (f"Palivo na celý mesiac nestačí: na {km(month_km)} treba podľa normy {liters(consumed)}, k dispozícii bolo "
            f"{liters(opening)} v nádrži + {liters(purchased)} natankovaných = {liters(available)}. Na konci mesiaca by "
            f"nádrž bola na {liters(level)}. Pri norme {str(rounded(rate, '0.1')).replace('.', ',')} l/100 km vystačí na "
            f"asi {km(int(available * 100 / rate))}. Skontrolujte, či nechýba bloček z tankovania, či sedí koncový stav "
            "tachometra a norma spotreby vozidla.")


def view(db, vehicle, session, state=None, error=None):
    state = {**blank_state(), **deepcopy(state or session.state)}
    draft = session.status == "draft"
    if draft:   # as in session_for: a stored draft may predate edits of earlier months
        state["start_odo"] = expected_start(db, vehicle, session.month)
    problems = receipt_checks(db, vehicle, session, state) if draft else []
    kept, fuels = saved_rows(db, vehicle, session, state) if draft else ([], [])
    kept_km = sum(t.end_odo - t.start_odo for t in kept)
    close_day, close_odo, estimated = closing(db, vehicle, session, state)
    later = after_reading(state, close_day)
    total = sum(t.get("distance") or 0 for t in state["trips"] if t not in later) + kept_km
    expected = (close_odo - state["start_odo"]) if state["start_odo"] is not None and close_odo is not None else None
    can_approve = (draft and not problems and bool(state["trips"])
                   and not state["problems"] and expected == total)
    first, last = month_bounds(session, state)
    last = max([last, *(date.fromisoformat(t["day"]) for t in later)])
    month_days = [dict(day=day, holiday=day in holidays(db, vehicle), weekend=day.weekday() >= 5,
                       before_start=day < vehicle.start_date, after_reading=day > close_day)
                  for day in (first + timedelta(days=i) for i in range((last - first).days + 1))]
    files = [{**item, "url": f"/vehicle-logbook/api/assistant/{session.id}/files/{item['id']}"} for item in state["files"]]
    return json_value(dict(
        id=session.id, vehicle_id=vehicle.id, month=session.month.isoformat()[:7], status=session.status,
        version=session.version, result=session.result, error=error,
        start_odo=state["start_odo"], end_odo=state["end_odo"], end_day=state.get("end_day"),
        closing=dict(day=close_day, odo=close_odo, estimated=estimated), days=month_days,
        origin=state["origin"], destinations=destination_options(db, vehicle, session, state),
        expected_start=expected_start(db, vehicle, session.month), files=files, receipts=state["receipts"],
        receipt_problems=problems, trips=state["trips"],
        problems=state["problems"], messages=state["messages"], highlight=state["highlight"],
        existing={k: v for k, v in month_trips(db, vehicle, session.month, last).items() if k != "ids"},
        tank=tank_balance(db, vehicle, session, state) if draft else None,
        saved=dict(km=kept_km, trips=[dict(key=f"kniha-j{t.id}", day=t.day, origin=t.origin, destination=t.destination,
                                         purpose=t.purpose, category=t.category, distance=t.end_odo - t.start_odo,
                                         start_odo=t.start_odo, end_odo=t.end_odo, estimated=bool(t.draft_id)) for t in kept],
                   fuels=[dict(key=f"kniha-t{f.id}", id=f.id, day=f.day, station=f.station, liters=f.liters, gross=f.gross, odo=f.odo,
                               vat=f.vat, clock=f.clock, measured=f.measured, note=f.note) for f in fuels]),
        replace_existing=state.get("replace_existing", False),
        next_trip=next_trip_view(db, vehicle, state, close_day, close_odo) if draft else None,
        month_end=month_end_view(session, state, kept),
        distance=expected, planned=total, can_approve=can_approve,
        assistant=dict(configured=ai.configured(), model=ai.model_name()),
        limits=dict(file_mb=MAX_FILE_BYTES // 1_000_000, files=MAX_FILES, message=MAX_MESSAGE,
                    types=sorted(set(ALLOWED.values())))))


def month_end_view(session, state, kept):
    """Odometer at the month's last day when it was read later (e.g. 9. 11.): typed by the user (`month_end_odo`) or
    estimated as the reading minus the km of the trips after the month, without them by the average km per day."""
    first, month_end = session.month, next_month(session.month) - timedelta(days=1)
    read, start, end = state.get("end_day"), state["start_odo"], state["end_odo"]
    if not read or read <= month_end.isoformat() or start is None or end is None:
        return None
    if state.get("month_end_odo") is not None:
        return dict(day=month_end, odo=state["month_end_odo"], estimated=False, after_km=None)
    after = sum(t.get("distance") or 0 for t in state["trips"] if month_end.isoformat() < t["day"] <= read) \
        + sum(t.end_odo - t.start_odo for t in kept if t.day > month_end)
    if after:
        return dict(day=month_end, odo=max(start, end - after), estimated=True, after_km=after)
    days = (date.fromisoformat(read) - first).days + 1
    return dict(day=month_end, odo=start + round((end - start) * ((month_end - first).days + 1) / days), estimated=True, after_km=None)


def next_trip_view(db, vehicle, state, close_day, close_odo):
    """The later trip that does not meet the closing reading, when moving its start up would fix it."""
    following = next_trip(db, vehicle, close_day)
    if not following or close_odo is None or following.start_odo == close_odo:
        return None
    return dict(day=following.day, destination=following.destination, start_odo=following.start_odo, end_odo=following.end_odo,
                can_shorten=following.start_odo < close_odo < following.end_odo, on=state.get("shorten_next", False))


def say(state, role, text, changed=()):
    state["messages"].append(dict(role=role, text=text[:4000], at=now().isoformat(timespec="seconds"),
                                  changed=list(changed)))
    state["messages"] = state["messages"][-MAX_MESSAGES:]


def refresh(db, vehicle, session, state):
    receipt_checks(db, vehicle, session, state)
    state["problems"] = recalculate(db, vehicle, session, state) if state["trips"] else []
    return state["problems"]


# --- Endpoints --------------------------------------------------------------------------------

@router.get("/assistant/config")
def config(user=Member):
    return dict(configured=ai.configured(), model=ai.model_name(),
                limits=dict(file_mb=MAX_FILE_BYTES // 1_000_000, files=MAX_FILES, types=sorted(set(ALLOWED.values()))))


@router.post("/vehicles/{vehicle_id}/assistant")
def open_session(vehicle_id: int, data: SessionIn, db=Db, user=Member):
    vehicle = vehicle_for(db, user, vehicle_id, True)
    month = month_of(data.month)
    if month >= month_of(today()):
        fail("Mesačný sprievodca je určený pre skončený mesiac. Vyberte predchádzajúci mesiac.", 409)
    if next_month(month) <= vehicle.start_date:   # also stops drafts (with uploads) for arbitrary past months
        fail("Vybraný mesiac predchádza začiatku evidencie vozidla.", 409)
    session = db.scalar(select(AssistantSession).where(AssistantSession.vehicle_id == vehicle_id,
        AssistantSession.user_id == user.id, AssistantSession.month == month))
    if not session:
        state = blank_state()
        # the opening reading continues the logbook; the closing one is known when the next month already has trips
        state["start_odo"] = expected_start(db, vehicle, month)
        following = db.scalar(select(Trip).where(Trip.vehicle_id == vehicle.id, Trip.day >= next_month(month))
                              .order_by(Trip.day, Trip.end_odo, Trip.id).limit(1))
        if following:
            state["end_odo"] = following.start_odo
        known = f"Začiatok mesiaca podľa knihy jázd je {km(state['start_odo'])}" + (
            f" a koniec {km(state['end_odo'])}." if state["end_odo"] is not None else ".")
        say(state, "assistant", f"Dobrý deň. {known} "
            + ("" if state["end_odo"] is not None else "Doplňte hore stav tachometra na konci mesiaca. ")
            + "Jazdy a tankovania pridajte tlačidlom „+“ pri dni. Keď budete chcieť, napíšte mi "
            "„skontroluj“ a napíšem, čo treba upraviť, aby spotreba medzi tankovaniami sedela s normou.")
        session = AssistantSession(id=str(uuid4()), vehicle_id=vehicle_id, user_id=user.id, month=month,
                                   status="draft", version=1, state=state)
        loaded = saved_text(db, vehicle, session, state)
        if loaded:
            say(state, "assistant", loaded)
        info = month_trips(db, vehicle, month)
        if info["replaceable"]:
            say(state, "assistant", existing_text(info, month))
        db.add(session)
        db.commit()
    return view(db, vehicle, session)


@router.get("/assistant/{session_id}")
def get_session(session_id: str, db=Db, user=Member):
    session, vehicle, _ = session_for(db, user, session_id, lock=False)
    return view(db, vehicle, session)


@router.delete("/assistant/{session_id}")
def discard(session_id: str, db=Db, user=Member):
    session, vehicle, _ = session_for(db, user, session_id)
    db.execute(delete(AssistantFile).where(AssistantFile.session_id == session.id))
    db.delete(session)
    db.commit()
    return {"ok": True}


def sniff(content):
    if content.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if content.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if content[:4] == b"RIFF" and content[8:12] == b"WEBP":
        return "image/webp"
    if content.startswith(b"%PDF-"):
        return "application/pdf"
    if content[4:8] == b"ftyp" and content[8:12] in {b"heic", b"heix", b"hevc", b"heim", b"heis"}:
        return "image/heic"
    if content[4:8] == b"ftyp" and content[8:12] in {b"mif1", b"msf1"}:
        return "image/heif"
    return None


@router.post("/assistant/{session_id}/files")
def upload(session_id: str, file: UploadFile = File(), db=Db, user=Member):
    session, vehicle, state = session_for(db, user, session_id)
    require_draft(session)
    if len(state["files"]) >= MAX_FILES:
        fail(f"Ku konceptu možno nahrať najviac {MAX_FILES} súborov.")
    content = file.file.read(MAX_FILE_BYTES + 1)
    if len(content) > MAX_FILE_BYTES:
        fail(f"Súbor presahuje {MAX_FILE_BYTES // 1_000_000} MB. Zmenšite fotografiu alebo PDF.")
    mime = sniff(content)
    if not mime:
        fail("Podporované sú iba fotografie JPG, PNG, WebP, HEIC a súbory PDF.")
    digest = hashlib.sha256(content).hexdigest()
    if db.scalar(select(AssistantFile.id).where(AssistantFile.session_id == session.id, AssistantFile.sha256 == digest)):
        fail("Tento súbor už je v koncepte nahraný.", 409)
    name = (file.filename or "bloček").replace("/", "_").replace("\\", "_")[-200:]
    stored = AssistantFile(id=str(uuid4()), session_id=session.id, filename=name, mime=mime, size=len(content),
                           sha256=digest, data=content)
    db.add(stored)
    state["files"].append(dict(id=stored.id, name=name, mime=mime, size=len(content), status="pending", error=None))
    store(session, state)
    db.commit()
    return view(db, vehicle, session)


@router.get("/assistant/{session_id}/files/{file_id}")
def download(session_id: str, file_id: str, db=Db, user=Member):
    session, vehicle, _ = session_for(db, user, session_id, lock=False)
    stored = db.get(AssistantFile, file_id)
    if not stored or stored.session_id != session.id:
        fail("Súbor sa nenašiel.", 404)
    extension = {"image/jpeg": "jpg", "image/png": "png", "image/webp": "webp", "application/pdf": "pdf"}.get(stored.mime, "heic")
    return Response(stored.data, media_type=stored.mime, headers={
        "Content-Disposition": f'inline; filename="blocek.{extension}"',
        "Content-Security-Policy": "default-src 'none'; style-src 'unsafe-inline'; img-src 'self' data:; frame-ancestors 'self'",
        "X-Content-Type-Options": "nosniff"})


def run_gemini_step(db, session, vehicle, state, work):
    """Run an AI step; on failure keep the draft and report the problem in the chat."""
    try:
        return work()
    except ai.AssistantError as error:
        calls = state["gemini_calls"]
        state = deepcopy(session.state)  # last stored draft; partial work of this step is dropped
        state["gemini_calls"] = max(calls, state["gemini_calls"])
        say(state, "error", str(error))
        store(session, state)
        db.commit()
        return view(db, vehicle, session, error=str(error))


@router.post("/assistant/{session_id}/extract")
def extract(session_id: str, db=Db, user=Member):
    session, vehicle, state = session_for(db, user, session_id)
    require_draft(session)

    def work():
        notes, changed = extract_pending(db, session, state, retry=True)
        refresh(db, vehicle, session, state)
        if changed:
            problems = receipt_checks(db, vehicle, session, state)
            count = len(changed)
            text = f"Spracoval som {count} {plural(count, 'bloček', 'bločky', 'bločkov')}. " \
                   "Skontrolujte ich v prehľade mesiaca pri danom dni; opraviť ich môžete kliknutím."
            if problems:
                text += " Treba doplniť: " + " ".join(problems[:5])
            say(state, "assistant", text + (" " + " ".join(notes) if notes else ""), changed)
        elif notes:
            say(state, "assistant", " ".join(notes))
        store(session, state, changed)
        db.commit()
        return view(db, vehicle, session)
    return run_gemini_step(db, session, vehicle, state, work)


@router.post("/assistant/{session_id}/messages")
def message(session_id: str, data: MessageIn, db=Db, user=Member):
    session, vehicle, state = session_for(db, user, session_id)
    require_draft(session)
    say(state, "user", data.text)
    store(session, state)
    db.commit()  # the user's message survives any AI failure

    def work():
        notes, changed = extract_pending(db, session, state)
        if state["gemini_calls"] >= MAX_AI_CALLS:
            raise ai.AssistantError("Koncept dosiahol limit volaní asistenta. Zvyšné údaje upravte ručne.")
        state["gemini_calls"] += 1
        spend(session.user_id)
        refresh(db, vehicle, session, state)
        history = [m for m in state["messages"][:-1] if m["role"] in {"user", "assistant"}][-HISTORY:]
        reply = ai.advise(context(db, vehicle, session, state), history, data.text,
                          lambda changes: simulate(db, vehicle, session, state, changes))
        say(state, "assistant", "\n".join([*notes, reply]), changed)
        store(session, state, changed)
        db.commit()
        return view(db, vehicle, session)
    return run_gemini_step(db, session, vehicle, state, work)


def problem_text(error):
    if hasattr(error, "errors"):
        return "hodnota je mimo povoleného rozsahu."
    return str(error)


def destination_history(db, vehicle, month):
    """Destinations of this vehicle's trips in the year before the month, most frequent first."""
    since = month_of(month - timedelta(days=365))
    return list(db.scalars(select(Trip.destination).where(Trip.vehicle_id == vehicle.id, Trip.day >= since, Trip.day < month,
                                                          Trip.destination != "")
                           .group_by(Trip.destination).order_by(func.count().desc()).limit(60)))


def destination_options(db, vehicle, session, state):
    """Destinations offered in the trip dialog (the vehicle's catalogue and its recent trips) with their usual km."""
    seen, options = set(), []
    for name in [*(d.name for d in catalogue(db, vehicle)), *destination_history(db, vehicle, session.month)]:
        key = planner.normalized(name)
        if key and key not in seen and name != NO_DESTINATION:
            seen.add(key)
            options.append(dict(name=name, km=known_km(db, vehicle, state, name)))
    return sorted(options, key=lambda option: planner.normalized(option["name"]))


def trip_rows(state):
    return [dict(row=t["id"], datum=t["day"], ciel=t["destination"], typ=t["category"], km=t.get("distance"),
                 km_zadane=t.get("km_confirmed")) for t in state["trips"]]


def month_check(db, vehicle, session, state):
    """What the advisor sees (also after a tried change): what blocks approval and every refuel window against the norm."""
    tank = tank_balance(db, vehicle, session, state)
    kept = saved_rows(db, vehicle, session, state)[0]
    close_odo = closing(db, vehicle, session, state)[1]
    windows = []
    for row_id in tank["order"]:
        row = tank["rows"].get(row_id, {})
        if "burned" in row:   # a refuel
            windows.append(dict(tankovanie=row_id, datum=row["day"], km_od_predosleho=row["km"], spalene_l=row["burned"],
                                spotreba_l_100km=row["per100"], norma_l_100km=row.get("norm100"),
                                km_pre_normu=row.get("norm_km"), rozdiel_km=row.get("gap"), stav=row.get("status"),
                                jazdy=[t for t, r in tank["rows"].items() if r.get("window") == row_id]))
    return dict(problemy=[*receipt_checks(db, vehicle, session, state), *state["problems"], *tank["warnings"]],
                km_podla_tachometra=close_odo - state["start_odo"] if close_odo is not None and state["start_odo"] is not None else None,
                km_v_jazdach=sum(t.get("distance") or 0 for t in state["trips"]) + sum(t.end_odo - t.start_odo for t in kept),
                tankovania=windows, jazdy_po_poslednom_tankovani=[t for t, r in tank["rows"].items() if r.get("estimate")])


def simulate(db, vehicle, session, state, changes):
    """The advisor's tool: apply trip changes to a copy of the draft and return the check; nothing is stored."""
    trial = deepcopy(state)
    try:
        for change in changes:
            apply_operation(db, vehicle, session, trial, Operation.model_validate(change.model_dump(exclude_none=True)))
    except (Problem, ValueError) as error:   # ValueError: pydantic rejected a value
        return dict(chyba=problem_text(error))
    trial["problems"] = recalculate(db, vehicle, session, trial)
    return dict(month_check(db, vehicle, session, trial), jazdy=trip_rows(trial))


def context(db, vehicle, session, state):
    first, last = month_bounds(session, state)
    close_day = closing(db, vehicle, session, state)[0]
    free = holidays(db, vehicle)
    kept, fuels = saved_rows(db, vehicle, session, state)
    days = (first + timedelta(days=i) for i in range((min(last, close_day) - first).days + 1))
    return dict(
        mesiac=session.month.isoformat()[:7], vozidlo=f"{vehicle.registration} · {vehicle.name}",
        obdobie=dict(od=first, do=close_day), volne_dni=[d for d in days if d.weekday() >= 5 or d in free],
        tachometer=dict(zaciatok=state["start_odo"], koniec=state["end_odo"]),
        norma_l_100km=dict(mesto=vehicle.city_rate, mimo_mesta=vehicle.outside_rate), objem_nadrze_l=vehicle.capacity,
        ciele=[dict(nazov=o["name"], km=o["km"]) for o in destination_options(db, vehicle, session, state)][:60],
        jazdy=trip_rows(state),
        v_knihe=dict(jazdy=[dict(id=f"kniha-j{t.id}", datum=t.day, ciel=t.destination, km=t.end_odo - t.start_odo) for t in kept],
                     tankovania=[dict(id=f"kniha-t{f.id}", datum=f.day, litre=f.liters) for f in fuels],
                     poznamka="uložené v knihe, nemenia sa"),
        blocky=[dict(row=r["id"], datum=r.get("day"), litre=r.get("liters"), suma=r.get("gross"), tachometer=r.get("odo"))
                for r in state["receipts"]],
        kontrola=month_check(db, vehicle, session, state))


@router.post("/assistant/{session_id}/operations")
def operations(session_id: str, data: OperationsIn, db=Db, user=Member):
    session, vehicle, state = session_for(db, user, session_id)
    require_draft(session)
    changed = []
    for op in data.operations:
        try:
            changed += apply_operation(db, vehicle, session, state, op)
        except Problem as problem:
            fail(str(problem))
    if any(op.action == "set_odometers" and (op.end_day or "end_day" in op.clear) for op in data.operations):
        text = closing_text(db, vehicle, session, state)
        if text:
            say(state, "assistant", text, ["odo"])
    refresh(db, vehicle, session, state)
    store(session, state, changed)
    db.commit()
    return view(db, vehicle, session)


@router.post("/assistant/{session_id}/approve")
def approve(session_id: str, data: ApproveIn, db=Db, user=Member):
    session, vehicle, state = session_for(db, user, session_id)
    if session.status == "saved":
        return view(db, vehicle, session)  # repeated click returns the stored result
    if data.version != session.version:
        fail("Koncept sa medzitým zmenil. Skontrolujte aktuálny stav a schváľte ho znova.", 409)
    problems = receipt_checks(db, vehicle, session, state)
    if problems:
        fail(problems[0], 409)
    if state["receipts"] and not data.receipts_checked:
        fail("Potvrďte, že ste údaje z bločkov skontrolovali podľa originálov.", 409)
    if not state["trips"]:
        fail("Koncept neobsahuje žiadne jazdy.", 409)
    if state["fingerprint"] != planner.fingerprint(db, vehicle):
        refresh(db, vehicle, session, state)
        store(session, state)
        db.commit()
        fail("Evidencia vozidla sa od úpravy konceptu zmenila (napríklad pribudla jazda alebo tankovanie). "
             "Koncept som prepočítal – skontrolujte ho a schváľte znova.", 409)
    check = deepcopy(state)
    if recalculate(db, vehicle, session, check) or [(t["day"], t["distance"]) for t in check["trips"]] != \
            [(t["day"], t["distance"]) for t in state["trips"]]:
        fail("Koncept už nezodpovedá kontrolám. Skontrolujte upozornenia v prehľade mesiaca.", 409)
    kept = saved_rows(db, vehicle, session, state)[0]
    close_day, close_odo, estimated = closing(db, vehicle, session, state)
    later = after_reading(state, close_day)
    odo = state["start_odo"]
    for _, start, end in sorted([(t.day.isoformat(), t.start_odo, t.end_odo) for t in kept]
                                + [(t["day"], t["start_odo"], t["end_odo"]) for t in state["trips"] if t not in later]):
        if start != odo:
            fail("Jazdy nenadväzujú na tachometer. Skontrolujte upozornenia v prehľade mesiaca.", 409)
        odo = end
    if odo != close_odo:
        fail("Súčet jázd sa nerovná rozdielu tachometra.", 409)
    for receipt in state["receipts"]:
        same = db.scalar(select(Fuel.id).where(Fuel.vehicle_id == vehicle.id, Fuel.day == date.fromisoformat(receipt["day"]),
                         Fuel.liters == D(receipt["liters"]), Fuel.gross == D(receipt["gross"])).limit(1))
        if same and not receipt.get("duplicate_ok"):
            fail(f"Tankovanie z bločku {receipt['id']} už je v evidencii.", 409)
    shortened = None
    following = next_trip(db, vehicle, close_day)
    if state.get("shorten_next") and following and following.start_odo < close_odo < following.end_odo:
        later = db.scalar(select(Closing.month).where(Closing.vehicle_id == vehicle.id).order_by(Closing.month.desc()).limit(1))
        if later and month_of(following.day) <= later:
            fail(f"Jazda {sk_day(following.day)} je v uzavretom mesiaci, nedá sa skrátiť.", 409)
        shortened = dict(id=following.id, day=following.day, old_start=following.start_odo, new_start=close_odo)
        following.start_odo = close_odo
    replaced = []
    if state.get("replace_existing"):
        info = month_trips(db, vehicle, session.month, close_day)
        for old in db.scalars(select(Trip).where(Trip.id.in_(info["ids"]))):
            replaced.append(json_value({c.name: getattr(old, c.name) for c in old.__table__.columns}))
            db.delete(old)
        db.flush()
    draft = MonthlyDraft(id=str(uuid4()), vehicle_id=vehicle.id, user_id=user.id, month=session.month,
                         fingerprint=state["fingerprint"], payload=json_value(dict(
                             source="assistant", session_id=session.id, start_odo=state["start_odo"], end_odo=close_odo,
                             reading=dict(day=state.get("end_day"), odo=state["end_odo"], estimated=estimated),
                             rows=state["trips"], receipts=state["receipts"], warnings=[])))
    db.add(draft)
    db.flush()
    fuels, trips = [], []
    for fuel in saved_rows(db, vehicle, session, state)[1]:
        if fuel.odo is None and f"kniha-t{fuel.id}" in state.get("fuel_slots", {}):
            fuel.odo = slot_reading(kept, state["trips"], fuel.day.isoformat(), state["fuel_slots"][f"kniha-t{fuel.id}"])
    for receipt in state["receipts"]:
        note = "Bloček zo sprievodcu" + (f" · {receipt['file_name']}" if receipt.get("file_name") else " · zadané ručne")
        odo = receipt.get("odo")
        if odo is None:
            odo = slot_reading(kept, state["trips"], receipt["day"], receipt.get("slot"))
            note += " · tachometer na doklade neuvedený" + (", doplnený podľa poradia jázd" if odo is not None else "")
        fuel = Fuel(vehicle_id=vehicle.id, day=date.fromisoformat(receipt["day"]), odo=odo,
                    liters=D(receipt["liters"]), gross=D(receipt["gross"]), vat=D(receipt.get("vat") or default_vat(receipt["day"])),
                    station=(receipt.get("station") or "")[:150], clock="", note=note, measured=None, draft_id=draft.id)
        db.add(fuel)
        fuels.append(fuel)
    for trip in state["trips"]:
        flags = ["Odhad z mesačného sprievodcu"]
        flags.append("dátum potvrdený používateľom" if trip["day_confirmed"] else "dátum odhadnutý")
        flags.append("km potvrdené používateľom" if trip["km_confirmed"] else "km dopočítané z tachometra")
        row = Trip(vehicle_id=vehicle.id, day=date.fromisoformat(trip["day"]), start_odo=trip["start_odo"],
                   end_odo=trip["end_odo"], origin=trip["origin"][:150], destination=trip["destination"][:150],
                   purpose=(trip["purpose"] or PURPOSE)[:150], category=trip["category"], note=" · ".join(flags),
                   rate=norm(vehicle, trip["category"]),
                   estimated=True, draft_id=draft.id)
        db.add(row)
        trips.append(row)
    db.flush()
    result = dict(draft_id=draft.id, trip_ids=[t.id for t in trips], fuel_ids=[f.id for f in fuels],
                  year=session.month.year, month=session.month.month)
    draft.result = result
    session.result = result
    session.status = "saved"
    say(state, "assistant", f"Výkaz je uložený: {len(trips)} {plural(len(trips), 'jazda', 'jazdy', 'jázd')} a {len(fuels)} "
        f"{plural(len(fuels), 'tankovanie', 'tankovania', 'tankovaní')}"
        + (f", nahradených {len(replaced)} skôr uložených odhadov" if replaced else "") + ". Môžete stiahnuť PDF alebo XLSX.")
    store(session, state, [])
    db.add(Audit(user_id=user.id, vehicle_id=vehicle.id, action="Mesačný sprievodca schválený", data=json_value(dict(
        session_id=session.id, draft_id=draft.id, month=session.month, trips=result["trip_ids"], fuels=result["fuel_ids"],
        replaced_trips=replaced, shortened_trip=shortened,
        model=ai.model_name()))))
    db.commit()
    db.info.pop("assistant", None)  # the month's rows changed
    return view(db, vehicle, session)
