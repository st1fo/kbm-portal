import hashlib
import json
from uuid import uuid4
from datetime import date, timedelta
from decimal import Decimal
from zipfile import BadZipFile

from fastapi import Depends, FastAPI, File, HTTPException, Query, Response, UploadFile
from fastapi.encoders import jsonable_encoder
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from openpyxl.utils.exceptions import InvalidFileException
from sqlalchemy import delete, func, select, text
from sqlalchemy.exc import IntegrityError

from . import assistant, distances, exports, fill, fuel_invoice, importer, planner, purge
from .assistant import today
from .auth import administrator, current_user, db_session
from .db import (FuelInvoice, Access, AssistantFile, AssistantSession, Audit, Batch, Closing, Destination, Fuel, Holiday,
                 MonthlyDraft, Reading, Trip, User, Vehicle)
from .ledger import events, ledger, month_of, months, next_month, overview, report, rounded
from .schemas import DestinationIn, FuelIn, MonthOp, TripIn, UserIn, VehicleIn, VehicleDelete, MonthlyPlanIn, MonthlyApproval

app = FastAPI(title="Kniha jázd", docs_url=None, redoc_url=None, openapi_url=None)
app.include_router(assistant.router)
app.include_router(purge.router)
Db = Depends(db_session)
Member = Depends(current_user)
Admin = Depends(administrator)

def json_value(data):
    return jsonable_encoder(data, custom_encoder={Decimal: str})

@app.middleware("http")
async def protect_writes(request, call_next):
    from urllib.parse import urlsplit
    origin=request.headers.get("origin")
    if request.method in {"POST","PUT","DELETE","PATCH"} and (request.headers.get("sec-fetch-site") in {"cross-site","same-site"} or (origin and urlsplit(origin).netloc != request.headers.get("host"))):
        return JSONResponse({"detail":"Požiadavka musí pochádzať z aplikácie."},status_code=403)
    response = await call_next(request)
    response.headers["Cache-Control"] = "no-store"
    return response

@app.exception_handler(RequestValidationError)
async def invalid_request(request, error):
    messages = [item["msg"].removeprefix("Value error, ") for item in error.errors() if item["type"] == "value_error"]
    return JSONResponse({"detail":messages[0] if messages else "Skontrolujte povinné polia, formát dátumu a rozsah čísel."}, status_code=422)

@app.exception_handler(IntegrityError)
async def conflicting_record(request, error):
    return JSONResponse({"detail":"Záznam už existuje alebo sa nedá uložiť pre konflikt údajov."}, status_code=409)

def fail(message, code=422):
    raise HTTPException(code, message)

def audit(db,user,action,vehicle=None,**data):
    db.add(Audit(user_id=user.id, vehicle_id=vehicle, action=action, data=json_value(data)))

def serialized(row):
    return {c.name:getattr(row,c.name) for c in row.__table__.columns}

def vehicle_for(db,user,identifier,lock=False):
    query = select(Vehicle).where(Vehicle.id == identifier)
    if lock:
        query = query.with_for_update()
    vehicle = db.scalar(query)
    if not vehicle or (not user.admin and not db.get(Access,(user.id,identifier))):
        fail("Vozidlo nie je dostupné.",404)
    return vehicle

def check_open(db,vehicle,day):
    closed = db.scalar(select(func.max(Closing.month)).where(Closing.vehicle_id == vehicle.id))
    if (closed and month_of(day) <= closed) or (vehicle.imported_lock and day <= vehicle.imported_lock):
        fail("Obdobie je uzavreté. Záznam je chránený.",409)

def check_day(db,vehicle,day):
    check_open(db,vehicle,day)
    if day < vehicle.start_date:
        fail("Dátum predchádza začiatku evidencie vozidla.")
    if day > today():   # záznam s dátumom v budúcnosti by zablokoval všetky ďalšie jazdy vozidla
        fail("Dátum je v budúcnosti.")

def row_for(db,model,vehicle,identifier):
    row = db.get(model,identifier)
    if not row or row.vehicle_id != vehicle.id:
        fail("Záznam sa nenašiel.",404)
    return row

@app.get("/api/health")
def health(db=Db):
    db.execute(text("SELECT 1"))
    return {"stav":"ok"}

@app.post("/api/login")
def sign_in():
    raise HTTPException(410, 'Použite spoločné prihlásenie na hlavnej stránke KBM.')

@app.get("/api/me")
def me(user=Member):
    return {"id":user.id,"username":user.username,"name":getattr(user,"display_name",user.username),"admin":user.admin}

def visible_vehicles(db,user):
    query = select(Vehicle).order_by(Vehicle.registration)
    if not user.admin:
        query = query.join(Access).where(Access.user_id == user.id)
    return list(db.scalars(query))

@app.get("/api/vehicles")
def vehicles(db=Db,user=Member):
    return json_value([serialized(v) for v in visible_vehicles(db,user)])

@app.get("/api/overview")
def vehicles_overview(year: int=Query(ge=1900,le=9998),db=Db,user=Member):
    return json_value(overview(db,visible_vehicles(db,user),year))

@app.post("/api/vehicles")
@app.put("/api/vehicles/{identifier}")
def save_vehicle(data: VehicleIn, identifier: int | None = None, db=Db,user=Admin):
    values = data.model_dump()
    values["registration"] = values["registration"].upper()
    if identifier is None:
        vehicle = Vehicle(**values)
        db.add(vehicle)
        db.flush()
        before = None
    else:
        vehicle = vehicle_for(db,user,identifier,True)
        before = serialized(vehicle)
        # these only steer how free days are filled, so they may change even in a closed period
        free = {"city_limit", "long_trip_chance", "city_spread", "city_share"}
        locked = any(getattr(vehicle, key) != value for key, value in values.items() if key not in free)
        if locked and db.scalar(select(Closing).where(Closing.vehicle_id == identifier).limit(1)):
            fail("Nastavenia vozidla možno meniť po otvorení jeho uzávierok.",409)
        if locked and vehicle.imported_lock and vehicle.imported_lock >= vehicle.start_date:
            fail("Najprv otvorte uzávierku prenesenú z Excelu.",409)
        rows = events(db,vehicle)
        if rows and (values["initial_odo"] != vehicle.initial_odo or values["start_date"] > rows[0].day):
            fail("Existujúce záznamy by prestali nadväzovať na začiatok evidencie.")
        for key,value in values.items():
            setattr(vehicle,key,value)
    audit(db,user,"Vozidlo uložené",vehicle.id,before=before,after=serialized(vehicle))
    db.commit()
    return json_value(serialized(vehicle))

VEHICLE_DATA = (("trips", Trip), ("fuel", Fuel), ("destinations", Destination), ("closings", Closing),
                ("drafts", MonthlyDraft), ("assistant", AssistantSession))

def vehicle_usage(db, identifier):
    return {name: db.scalar(select(func.count()).select_from(model).where(model.vehicle_id == identifier)) or 0
            for name, model in VEHICLE_DATA}

@app.get("/api/vehicles/{identifier}/usage")
def usage(identifier: int, db=Db, user=Admin):
    vehicle_for(db, user, identifier)
    return vehicle_usage(db, identifier)

@app.delete("/api/vehicles/{identifier}")
def delete_vehicle(identifier: int, data: VehicleDelete, db=Db, user=Admin):
    """Natrvalo zmaže vozidlo so všetkými jazdami, tankovaniami, cieľmi, uzávierkami, návrhmi, bločkami a históriou."""
    vehicle = vehicle_for(db, user, identifier, True)
    if data.registration.upper() != vehicle.registration.upper():
        fail("Pre potvrdenie zadajte presne EČV vozidla.")
    counts = vehicle_usage(db, identifier)
    run = lambda statement: db.execute(statement.execution_options(synchronize_session=False))
    sessions = select(AssistantSession.id).where(AssistantSession.vehicle_id == identifier)
    run(delete(AssistantFile).where(AssistantFile.session_id.in_(sessions)))
    # jazdy a tankovania odkazujú na mesačné návrhy, preto idú prvé
    for model in (AssistantSession, Trip, Fuel, MonthlyDraft, Destination, Holiday, Reading, Closing, Batch, Access, Audit):
        run(delete(model).where(model.vehicle_id == identifier))
    run(delete(Vehicle).where(Vehicle.id == identifier))
    audit(db, user, "Vozidlo zmazané", None, registration=vehicle.registration, name=vehicle.name, counts=counts)
    db.commit()
    return {"ok": True, "counts": counts}

@app.get("/api/vehicles/{identifier}/records")
def records(identifier: int, year: int=Query(ge=1900,le=9998), month: int=Query(ge=1,le=12),db=Db,user=Member):
    vehicle = vehicle_for(db,user,identifier)
    return json_value(months(db,vehicle,year)[month-1])

@app.get("/api/vehicles/{identifier}/month")
def month_sheet(identifier: int, year: int=Query(ge=1900,le=9998), month: int=Query(ge=1,le=12), db=Db, user=Member):
    return json_value(fill.month_view(db,vehicle_for(db,user,identifier),year,month))

@app.post("/api/vehicles/{identifier}/month")
def month_edit(identifier: int, data: MonthOp, db=Db, user=Member):
    """One edit in Vyplniť mesiac, then the touched sections are recalculated (Excel FillCounter)."""
    vehicle = vehicle_for(db,user,identifier,True)
    days = [data.day]
    if data.action != "estimate":
        if data.day is None:
            fail("Chýba deň.")
        check_day(db,vehicle,data.day)
    fuel = row_for(db,Fuel,vehicle,data.id) if data.id and data.action == "fuelodo" else None
    trip = row_for(db,Trip,vehicle,data.id) if data.id and not fuel else None
    if trip:
        check_open(db,vehicle,trip.day)
        days.append(trip.day)
    before = serialized(trip or fuel) if trip or fuel else None
    if data.action == "trip":
        place = data.destination or "Mesto"
        city = distances.is_city(place)
        length = data.km or (None if city else assistant.known_km(db,vehicle,{},place))
        if length is None and not city:
            fail(f"Pri cieli „{place}“ zadajte aj km, zatiaľ ich nepoznám.")
        if length is None:   # Mesto bez km = voľný deň, km dopočíta prepočet
            if trip:
                db.delete(trip)
        else:
            category = "mesto" if city else "mimo mesto"
            if trip is None:
                trip = Trip(vehicle_id=vehicle.id,origin=distances.HOME,purpose=assistant.PURPOSE,note="")
                db.add(trip)
            trip.day,trip.destination,trip.category,trip.estimated = data.day,place,category,False
            trip.start_odo,trip.end_odo = fill.PARKED,fill.PARKED+length
            trip.rate = vehicle.city_rate if city else vehicle.outside_rate
    elif data.action == "delete":
        if not trip:
            fail("Vyberte jazdu.")
        db.delete(trip)
        if trip.estimated:   # odhad: zmizne iba tento riadok, ostatné jazdy sa neprepočítajú (inak by sa deň znova vyplnil)
            days = []
    elif data.action == "dayoff":   # ako sviatok v Exceli: voľný deň bez jazdy, prepočet ho preskočí
        holiday = db.get(Holiday,(vehicle.id,data.day))
        if holiday:
            db.delete(holiday)
        else:
            db.add(Holiday(vehicle_id=vehicle.id,day=data.day))
    elif data.action == "fuelodo":   # tachometer z bločku: pevný bod medzi úsekmi
        if not fuel:
            fail("Vyberte tankovanie.")
        check_open(db,vehicle,fuel.day)
        if data.odo is not None and data.odo < vehicle.initial_odo:
            fail("Tachometer je nižší ako na začiatku evidencie.")
        fuel.odo = data.odo
        days = fill.refuel_days(fuel.day)
    elif data.action == "reading":
        reading = db.get(Reading,(vehicle.id,data.day))
        if data.odo is None and reading:
            db.delete(reading)
        elif data.odo is not None:
            if data.odo < vehicle.initial_odo:
                fail("Tachometer je nižší ako na začiatku evidencie.")
            reading = reading or Reading(vehicle_id=vehicle.id,day=data.day)
            reading.odo = data.odo
            db.add(reading)
    db.flush()
    if data.action == "refill":   # po úprave tankovania: pred 11:00 je pevný bod na konci predošlého dňa
        days = fill.refuel_days(data.day)
    fill.recalc(db,vehicle,days,estimate=data.action == "estimate")
    audit(db,user,"Mesiac upravený",vehicle.id,op=data.action,day=data.day,before=before,
          destination=data.destination,km=data.km,odo=data.odo)
    db.commit()
    return {"ok":True}

@app.get("/api/vehicles/{identifier}/odometer")
def odometer(identifier: int, day: date, db=Db,user=Member):
    vehicle = vehicle_for(db,user,identifier)
    rows = [r for r in events(db,vehicle) if isinstance(r,Trip) and r.day <= day]
    return {"odo":rows[-1].end_odo if rows else vehicle.initial_odo,
            "vat":23 if day.year >= 2025 else 20}

def save_trip_row(db,user,vehicle,data,identifier):
    values = data.model_dump(exclude={"refuel"})
    row = row_for(db,Trip,vehicle,identifier) if identifier else None
    before = serialized(row) if row else None
    if row:
        check_open(db,vehicle,row.day)
    check_day(db,vehicle,data.day)
    trips = [r for r in events(db,vehicle) if isinstance(r,Trip) and r.id != identifier]
    prior = [r for r in trips if (r.day,r.end_odo) < (data.day,data.end_odo)]
    subsequent = [r for r in trips if (r.day,r.end_odo) >= (data.day,data.end_odo)]
    start = prior[-1].end_odo if prior else vehicle.initial_odo
    if data.start_odo is not None and data.start_odo != start:
        if data.start_odo > start and not subsequent:
            fail(f"Kniha jázd končí na {start} km, chýba {data.start_odo - start} km. Najprv doplňte jazdy za chýbajúce dni: "
                 f"otvorte Vyplniť mesiac pre mesiac po poslednej jazde a dnešný stav {data.start_odo} km zadajte ako "
                 "tachometer na konci s dátumom „Odčítané dňa“.")
        fail(f"Počiatočný tachometer musí nadväzovať na {start} km.")
    if data.end_odo <= start or (subsequent and data.end_odo >= subsequent[0].end_odo):
        if subsequent:
            fail(f"Koncový tachometer musí byť viac ako {start} km a menej ako {subsequent[0].end_odo} km, "
                 f"kde končí nasledujúca jazda ({subsequent[0].day:%d.%m.}). Väčší rozdiel zapíšte ako novú jazdu "
                 "alebo najprv upravte nasledujúce jazdy.")
        fail(f"Koncový tachometer musí byť viac ako {start} km (koniec predchádzajúcej jazdy).")
    values.update(start_odo=start,rate=data.rate or (vehicle.city_rate if data.category == "mesto" else vehicle.outside_rate))
    if row:
        for key,value in values.items():
            setattr(row,key,value)
    else:
        row = Trip(vehicle_id=vehicle.id,**values)
        db.add(row)
    db.flush()
    recalculate_trips(db,vehicle)
    audit(db,user,"Jazda uložená",vehicle.id,before=before,after=serialized(row))
    return row

def recalculate_trips(db,vehicle):
    previous = vehicle.initial_odo
    for trip in [r for r in events(db,vehicle) if isinstance(r,Trip)]:
        if trip.end_odo <= previous:
            fail("Zmena narúša poradie tachometra v nasledujúcich jazdách.")
        if trip.start_odo != previous:
            check_open(db,vehicle,trip.day)
            trip.start_odo = previous
        previous = trip.end_odo

@app.post("/api/vehicles/{vehicle_id}/trips")
@app.put("/api/vehicles/{vehicle_id}/trips/{identifier}")
def save_trip(vehicle_id: int,data: TripIn,identifier: int | None=None,db=Db,user=Member):
    vehicle = vehicle_for(db,user,vehicle_id,True)
    refuel = data.refuel
    if refuel is None:
        row = save_trip_row(db,user,vehicle,data,identifier)
        db.commit()
        return {"id":row.id}
    # Tankovanie cestou: jazda tam po tankovanie, tankovanie s tachometrom, jazda späť (spotreba sa delí správne).
    if refuel.odo >= data.end_odo or (data.start_odo is not None and refuel.odo <= data.start_odo):
        fail("Tachometer pri tankovaní musí byť medzi začiatkom a koncom jazdy.")
    if refuel.fuel_id is not None:
        fuel = row_for(db,Fuel,vehicle,refuel.fuel_id)
        check_open(db,vehicle,fuel.day)
        if fuel.day != data.day:
            fail("Vybrané tankovanie je z iného dňa ako jazda.")
    elif refuel.liters > vehicle.capacity:
        fail("Objem tankovania presahuje kapacitu nádrže.")
    row = save_trip_row(db,user,vehicle,data.model_copy(update={"end_odo":refuel.odo,"refuel":None}),identifier)
    save_trip_row(db,user,vehicle,data.model_copy(update={"start_odo":refuel.odo,"origin":data.destination,
        "destination":data.origin,"refuel":None}),None)
    if refuel.fuel_id is not None:
        before = serialized(fuel)
        fuel.odo = refuel.odo
    else:
        before = None
        fuel = Fuel(vehicle_id=vehicle.id,day=data.day,odo=refuel.odo,liters=refuel.liters,gross=rounded(refuel.gross),
                    vat=Decimal(23 if data.day.year >= 2025 else 20),station=refuel.station,clock="",note="Tankovanie cestou")
        db.add(fuel)
    db.flush()
    audit(db,user,"Tankovanie uložené",vehicle.id,before=before,after=serialized(fuel))
    db.commit()
    return {"id":row.id}

@app.post("/api/vehicles/{vehicle_id}/fuel")
@app.put("/api/vehicles/{vehicle_id}/fuel/{identifier}")
def save_fuel(vehicle_id: int,data: FuelIn,identifier: int | None=None,db=Db,user=Member):
    vehicle = vehicle_for(db,user,vehicle_id,True)
    row = row_for(db,Fuel,vehicle,identifier) if identifier else None
    before = serialized(row) if row else None
    if row:
        check_open(db,vehicle,row.day)
    check_day(db,vehicle,data.day)
    if (data.odo is not None and data.odo < vehicle.initial_odo) or (data.measured is not None and data.measured > vehicle.capacity):
        fail("Tachometer alebo stav nádrže je mimo rozsahu.")
    if data.liters > vehicle.capacity:
        fail("Objem tankovania presahuje kapacitu nádrže.")
    values = data.model_dump(exclude={"unit_price","clock"})
    values["clock"] = data.clock.isoformat() if data.clock else ""
    values["gross"] = rounded(data.gross if data.gross is not None else data.unit_price * data.liters)
    if values["gross"] <= 0:
        fail("Celková suma musí byť aspoň 0,01 €.")
    duplicate = db.scalar(select(Fuel).where(Fuel.vehicle_id == vehicle_id,Fuel.day == data.day,
        Fuel.odo.is_(None) if data.odo is None else Fuel.odo == data.odo,Fuel.liters == data.liters,Fuel.gross == values["gross"],
        Fuel.clock == values["clock"],Fuel.station == values["station"],Fuel.id != (identifier or 0)).limit(1))
    if duplicate:
        fail("Rovnaké tankovanie je už uložené.",409)
    if row:
        for key,value in values.items():
            setattr(row,key,value)
    else:
        row = Fuel(vehicle_id=vehicle.id,**values)
        db.add(row)
    db.flush()
    audit(db,user,"Tankovanie uložené",vehicle.id,before=before,after=serialized(row))
    db.commit()
    return {"id":row.id}

@app.delete("/api/vehicles/{vehicle_id}/{kind}/{identifier}")
def remove(vehicle_id: int,kind: str,identifier: int,db=Db,user=Member):
    models = {"trips":Trip,"fuel":Fuel,"destinations":Destination}
    model = models.get(kind)
    if model is None:
        fail("Typ záznamu sa nenašiel.",404)
    vehicle = vehicle_for(db,user,vehicle_id,True)
    row = row_for(db,model,vehicle,identifier)
    if model is not Destination:
        check_open(db,vehicle,row.day)
    audit(db,user,{"trips":"Jazda odstránená","fuel":"Tankovanie odstránené","destinations":"Cieľ odstránený"}[kind],
          vehicle.id,before=serialized(row))
    db.delete(row)
    if model is Trip:
        db.flush()
        recalculate_trips(db,vehicle)
    db.commit()
    return {"ok":True}

@app.get("/api/vehicles/{vehicle_id}/destinations")
def destinations(vehicle_id: int,db=Db,user=Member):
    vehicle_for(db,user,vehicle_id)
    return [serialized(r) for r in db.scalars(select(Destination).where(
        Destination.vehicle_id == vehicle_id).order_by(Destination.name))]

@app.post("/api/vehicles/{vehicle_id}/destinations")
@app.put("/api/vehicles/{vehicle_id}/destinations/{identifier}")
def save_destination(vehicle_id: int,data: DestinationIn,identifier: int | None=None,db=Db,user=Member):
    vehicle = vehicle_for(db,user,vehicle_id,True)
    values = data.model_dump()
    before = None
    if identifier is None:
        row = Destination(vehicle_id=vehicle.id,**values)
        db.add(row)
    else:
        row = row_for(db,Destination,vehicle,identifier)
        before = serialized(row)
        for key,value in values.items():
            setattr(row,key,value)
    db.flush()
    audit(db,user,"Cieľ uložený",vehicle.id,before=before,after=serialized(row))
    db.commit()
    return serialized(row)

@app.get("/api/vehicles/{identifier}/reports")
def reports(identifier: int,year: int=Query(ge=1900,le=9998),db=Db,user=Member):
    vehicle = vehicle_for(db,user,identifier)
    return json_value(months(db,vehicle,year))

@app.post("/api/vehicles/{identifier}/close")
def close(identifier: int,month: date,db=Db,user=Admin):
    vehicle = vehicle_for(db,user,identifier,True)
    month = month_of(month)
    check_open(db,vehicle,next_month(month)-timedelta(days=1))  # a month locked only partly can still be closed
    if month >= month_of(today()) or next_month(month) <= vehicle.start_date:
        fail("Uzavrieť možno iba skončený mesiac od začiatku evidencie.")
    last = db.scalar(select(func.max(Closing.month)).where(Closing.vehicle_id == identifier))
    # A lock imported from Excel may fall mid-month; that month stays open after the lock day and can be closed.
    lock = vehicle.imported_lock
    lock_next = (next_month(month_of(lock)) if lock and next_month(lock) == lock + timedelta(days=1) else month_of(lock)) if lock else None
    starts = [value for value in (next_month(last) if last else None, lock_next) if value]
    current = max(month_of(vehicle.start_date), *starts) if starts else month_of(vehicle.start_date)
    rows = ledger(db,vehicle)
    # a closed month is frozen: keep the trips' rates from refuel to refuel, not the norm stored when they were entered
    rates = {r["id"]: r["rate"] for r in rows if r["type"] == "trip" and r["rate"] > 0 and r["day"] < next_month(month).isoformat()}
    for trip in db.scalars(select(Trip).where(Trip.id.in_(rates))):
        trip.rate = rates[trip.id]
    while current <= month:
        snapshot = json_value(report(vehicle,rows,current))
        db.add(Closing(vehicle_id=identifier,month=current,snapshot=snapshot))
        audit(db,user,"Mesiac uzavretý",identifier,month=current,snapshot=snapshot)
        current = next_month(current)
    db.commit()
    return {"ok":True}

@app.post("/api/vehicles/{identifier}/reopen")
def reopen(identifier: int,month: date,db=Db,user=Admin):
    """Reopens the month and every later closed one (closings are cumulative), including a lock imported from Excel."""
    vehicle = vehicle_for(db,user,identifier,True)
    month = month_of(month)
    later = list(db.scalars(select(Closing).where(Closing.vehicle_id == identifier,Closing.month >= month)))
    locked = bool(vehicle.imported_lock and vehicle.imported_lock >= month)
    if not later and not locked:
        fail("Mesiac nie je uzavretý.",409)
    for closing in later:
        db.delete(closing)
    if locked:
        vehicle.imported_lock = month - timedelta(days=1) if month > month_of(vehicle.start_date) else None
    audit(db,user,"Obdobie otvorené",identifier,month=month,reopened=[c.month.isoformat() for c in later])
    db.commit()
    return {"ok":True,"reopened":len(later) or 1}

def annual(reports):
    first,last = reports[0],reports[-1]
    totals = {key:sum(Decimal(str(row[key])) for row in reports) for key in exports.REPORT
              if key not in {"month","opening_odo","closing_odo","opening_liters","closing_liters",
                  "opening_net","closing_net","average","gross_per_liter"}}
    totals.update(month="Spolu",opening_odo=first["opening_odo"],closing_odo=last["closing_odo"],
                  opening_liters=first["opening_liters"],closing_liters=last["closing_liters"],
                  opening_net=first["opening_net"],closing_net=last["closing_net"])
    totals["average"] = rounded(totals["consumption"]*100/totals["distance"]) if totals["distance"] else 0
    totals["gross_per_liter"] = rounded(totals["gross"]/totals["purchased"],"0.0001") if totals["purchased"] else 0
    return totals

@app.get("/api/vehicles/{identifier}/export")
def export(identifier: int,year: int=Query(ge=1900,le=9998),month: int | None=Query(None,ge=1,le=12),
           format: str="xlsx",kind: str="report",signed: str | None=None,inline: bool=False,db=Db,user=Member):
    # dátum pri podpise: bez parametra dnešok, prázdny = voľná linka na ručné vypísanie
    if signed is None: signed_day = today()
    elif not signed.strip(): signed_day = None
    else:
        try: signed_day = date.fromisoformat(signed.strip())
        except ValueError: fail("Dátum podpisu má formát RRRR-MM-DD.")
        if not 1900 <= signed_day.year <= 9998: fail("Dátum podpisu má formát RRRR-MM-DD.")
    vehicle = vehicle_for(db,user,identifier)
    results = months(db,vehicle,year)
    selected = [results[month-1]] if month else results
    rows = [row for value in selected for row in value["rows"]]
    purchases = [row for row in rows if row["type"] == "fuel"]
    context = dict(vehicle=vehicle, year=year, month=month, months=selected, rows=rows, fuels=purchases,
                   report=selected[0] if month else annual(selected), author=getattr(user, "display_name", user.username),
                   day=signed_day, place=distances.HOME)
    period = f"{year}-{month:02}" if month else str(year)
    if format == "pdf" and kind == "report":
        data, mime = exports.pdf(context),"application/pdf"
    elif format == "xlsx" and kind in ("report", "trips", "fuel"):
        data,mime = exports.xlsx(context, kind),"application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
    else:
        fail("Nepodporovaný formát exportu.")
    kind_name = {"report": "vykaz", "trips": "jazdy", "fuel": "tankovanie"}[kind]
    plate = "".join(char for char in vehicle.registration if char.isascii() and (char.isalnum() or char in "-_"))
    filename = f"{kind_name}-{plate or 'vozidlo'}-{period}.{format}"
    # inline = náhľad PDF priamo v stránke, inak stiahnutie
    disposition = "inline" if inline and format == "pdf" else "attachment"
    return Response(data,media_type=mime,headers={"Content-Disposition":f'{disposition}; filename="{filename}"'})

@app.get("/api/users")
def users(db=Db,user=Admin):
    from .auth import sync_directory
    people = sync_directory(db)   # iba účty s prístupom ku Knihe jázd podľa portálu
    access = list(db.scalars(select(Access)))
    return [{"id":r.id,"username":r.username,"name":(people or {}).get(r.username,{}).get("name",r.username),"admin":r.admin,"active":r.active,
             "vehicle_ids":[a.vehicle_id for a in access if a.user_id == r.id]}
            for r in db.scalars(select(User).order_by(User.username)) if people is None or r.username in people]

@app.post("/api/users")
@app.put("/api/users/{identifier}")
def save_user(data: UserIn,identifier: int | None=None,db=Db,user=Admin):
    if identifier is None: fail("Účty sa pridávajú v portáli KBM (Správa používateľov).",409)
    existing=db.get(User,identifier)
    if existing and (data.username != existing.username or data.admin != existing.admin or data.password): fail("Identitu, rolu a heslo spravuje spoločný portál.",409)
    if identifier == user.id and (not data.admin or not data.active):
        fail("Vlastný účet správcu musí zostať aktívny.")
    access = set(data.vehicle_ids)
    if access and set(db.scalars(select(Vehicle.id).where(Vehicle.id.in_(access)))) != access:
        fail("Zvolené vozidlo neexistuje.")
    values = data.model_dump(exclude={"password","vehicle_ids"})
    values["username"] = data.username.lower()
    row = existing
    if not row:
        fail("Používateľ sa nenašiel.",404)
    for key,value in values.items():
        setattr(row,key,value)
    db.execute(delete(Access).where(Access.user_id == row.id))
    db.add_all(Access(user_id=row.id,vehicle_id=vehicle_id) for vehicle_id in access)
    audit(db,user,"Používateľ uložený",account=row.id,**values,vehicle_ids=sorted(access))
    db.commit()
    return {"id":row.id}

@app.get("/api/audit")
def audit_log(db=Db,user=Admin):
    return json_value([serialized(r) for r in db.scalars(select(Audit).order_by(Audit.id.desc()).limit(200))])

@app.post("/api/fuel-invoices")
def fuel_invoice_import(file: UploadFile=File(),apply: bool=False,expected_digest: str | None=None,db=Db,user=Admin):
    """Súhrnná faktúra z tankovacích kariet: náhľad (apply=false), potom zápis tankovaní ku vozidlám podľa ŠPZ."""
    content = file.file.read(10_000_001)
    if len(content) > 10_000_000:
        fail("Súbor presahuje 10 MB.")
    try:
        parsed = fuel_invoice.check(db,fuel_invoice.parse(content))
    except fuel_invoice.InvoiceError as error:
        fail(str(error))
    if not apply:
        return parsed
    if expected_digest != parsed["digest"]:
        fail("Súbor sa zmenil. Nahrajte faktúru znova.",409)
    if not parsed["write"]:
        fail("Z tejto faktúry už nie je čo zapísať.",409)
    by_vehicle = {}
    for card in parsed["cards"]:
        for row in card["rows"]:
            if not row["write"]:
                continue
            vehicle = vehicle_for(db,user,card["vehicle"]["id"],True)
            fuel = Fuel(vehicle_id=vehicle.id,day=date.fromisoformat(row["day"]),odo=row["odo"],liters=row["liters"],
                        gross=row["gross"],vat=row["rate"],station=row["station"][:150],clock=row["clock"],
                        note=fuel_invoice.note(parsed,row),measured=None)
            db.add(fuel)
            by_vehicle.setdefault(vehicle.id,[]).append(row["voucher"])
    known = db.get(FuelInvoice,parsed["number"])
    if known:   # doplnenie skôr preskočených riadkov (napr. vozidlo pribudlo až potom)
        known.written += parsed["write"]; known.skipped = parsed["skip"]
    else:
        db.add(FuelInvoice(number=parsed["number"],supplier=parsed["supplier"],
                           issued=date.fromisoformat(parsed["issued"]) if parsed["issued"] else None,total=parsed["total"],
                           written=parsed["write"],skipped=parsed["skip"],imported_by=getattr(user,"display_name",None) or user.username))
    db.flush()
    for vehicle_id,vouchers in by_vehicle.items():
        audit(db,user,"Tankovania z faktúry",vehicle_id,invoice=parsed["number"],vouchers=vouchers)
    skipped = [{"plate":card["plate"],"day":row["day"],"liters":row["liters"],"gross":row["gross"],"reason":row["reason"]}
               for card in parsed["cards"] for row in card["rows"] if not row["write"]]
    audit(db,user,"Faktúra z tankovacích kariet",None,invoice=parsed["number"],written=parsed["write"],skipped=skipped)
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        fail(f"Faktúra {parsed['number']} už bola zapísaná.",409)
    return {"number":parsed["number"],"written":parsed["write"],"vehicles":len(by_vehicle),"skipped":skipped}

@app.post("/api/import")
def workbook_import(file: UploadFile=File(),apply: bool=False,expected_digest: str | None=None,db=Db,user=Admin):
    if not (file.filename or "").lower().endswith(".xlsm"):
        fail("Vyberte súbor XLSM.")
    content = file.file.read(8_000_001)
    if len(content) > 8_000_000:
        fail("Súbor presahuje 8 MB.")
    try:
        parsed = importer.parse(content)
    except (ValueError,TypeError,KeyError,BadZipFile,InvalidFileException,ArithmeticError,OverflowError):
        fail("Zošit sa nedá načítať. Skontrolujte pôvodnú šablónu a uložené nastavenia.")
    fingerprint = parsed["digest"]
    existing = db.get(Batch,fingerprint)
    duplicate = db.scalar(select(Vehicle.id).where(Vehicle.registration == parsed["vehicle"]["registration"]))
    if apply:
        if expected_digest != fingerprint:
            fail("Súbor sa zmenil. Znova vytvorte náhľad.",409)
        if existing or duplicate:
            fail("Zošit alebo vozidlo už bolo importované. Existujúce dáta zostali zachované.",409)
        vehicle = Vehicle(**parsed["vehicle"])
        db.add(vehicle)
        db.flush()
        for model,key in ((Trip,"trips"),(Fuel,"purchases"),(Destination,"destinations")):
            db.add_all(model(vehicle_id=vehicle.id,**row) for row in parsed[key])
        db.add_all(Holiday(vehicle_id=vehicle.id,day=day) for day in parsed["holidays"])
        db.add(Batch(digest=fingerprint,vehicle_id=vehicle.id,warnings=parsed["warnings"]))
        audit(db,user,"Excel importovaný",vehicle.id,digest=fingerprint,warnings=parsed["warnings"])
        db.commit()
        return {"vehicle_id":vehicle.id}
    return json_value({**parsed,"duplicate":bool(existing or duplicate)})

@app.post("/api/vehicles/{identifier}/monthly-drafts")
def propose_month(identifier: int, data: MonthlyPlanIn, db=Db, user=Member):
    vehicle = vehicle_for(db, user, identifier, True)
    try:
        payload = planner.build_plan(db, vehicle, data, today())
    except planner.PlanError as error:
        fail(str(error), 409)
    payload['input'] = json_value(data.model_dump())
    draft = MonthlyDraft(id=str(uuid4()), vehicle_id=identifier, user_id=user.id, month=data.month,
                         fingerprint=planner.fingerprint(db, vehicle), payload=payload)
    db.add(draft)
    db.commit()
    return {"draft_id": draft.id, **payload}

@app.post("/api/vehicles/{identifier}/monthly-drafts/{draft_id}/approve")
def approve_month(identifier: int, draft_id: str, data: MonthlyApproval, db=Db, user=Member):
    vehicle = vehicle_for(db, user, identifier, True)
    draft = db.scalar(select(MonthlyDraft).where(MonthlyDraft.id == draft_id,
        MonthlyDraft.vehicle_id == identifier).with_for_update())
    if not draft or (draft.user_id != user.id and not user.admin):
        fail("Návrh sa nenašiel.", 404)
    if (draft.payload or {}).get("source") == "assistant":
        fail("Tento návrh bol uložený cez mesačného sprievodcu a nedá sa schváliť znova.", 409)
    reviewed = json_value([row.model_dump() for row in data.rows])
    approval_hash = hashlib.sha256(json.dumps(reviewed, sort_keys=True).encode()).hexdigest()
    if draft.result:
        if draft.result.get('approval_hash') != approval_hash:
            fail("Návrh už bol uložený s inými údajmi.", 409)
        return draft.result
    if draft.fingerprint != planner.fingerprint(db, vehicle):
        fail("Evidencia sa od vytvorenia návrhu zmenila. Vytvorte a skontrolujte nový návrh.", 409)
    try:
        planner.validate_review(db, vehicle, draft, data.rows, today())
    except planner.PlanError as error:
        fail(str(error), 409)
    records = []
    for values in data.rows:
        fields = values.model_dump(exclude={"refuel"})
        fields['rate'] = values.rate or (vehicle.city_rate if values.category == 'mesto' else vehicle.outside_rate)
        trip = Trip(vehicle_id=identifier, estimated=True, draft_id=draft.id, **fields)
        db.add(trip)
        records.append(trip)
    db.flush()
    draft.result = dict(trip_ids=[row.id for row in records], count=len(records), approval_hash=approval_hash)
    audit(db, user, "Mesačný návrh schválený", identifier, draft_id=draft.id,
          input=draft.payload['input'], proposed=draft.payload['rows'], reviewed=reviewed,
          warnings=draft.payload['warnings'], trip_ids=draft.result['trip_ids'])
    db.commit()
    return draft.result

@app.post("/api/demo")
def seed_demo(db=Db, user=Admin):
    # Serialize repeated clicks in PostgreSQL, while keeping all changes in one transaction.
    db.scalar(select(User).where(User.id == user.id).with_for_update())
    registration = 'DEMO-KJ-01'
    vehicle = db.scalar(select(Vehicle).where(Vehicle.registration == registration))
    if vehicle:
        marker = db.scalar(select(Audit.id).where(Audit.vehicle_id == vehicle.id,
                           Audit.action == 'Demo dáta vytvorené').limit(1))
        if not marker:
            fail("EČV DEMO-KJ-01 už existuje v inej evidencii.", 409)
        target = next_month(vehicle.start_date)
        return dict(vehicle_id=vehicle.id, year=target.year, month=target.month,
                    start_odo=12240, end_odo=13280, existing=True)
    month = month_of(today())
    previous = month_of(month - timedelta(days=1))
    history = month_of(previous - timedelta(days=1))
    vehicle = Vehicle(name='DEMO · Mesačná evidencia', registration=registration,
        responsible='Testovacie údaje', kind='osobné', fuel_type='benzín', start_date=history,
        initial_odo=12000, capacity=60, initial_liters=50, initial_net=Decimal('65.00'),
        city_rate=Decimal('8'), outside_rate=Decimal('6'), city_limit=60)
    db.add(vehicle)
    db.flush()
    for name, origin, km in [('Košice','Spišská Nová Ves',45),('Prešov','Spišská Nová Ves',40),
                             ('Poprad','Spišská Nová Ves',25),('Mesto','Spišská Nová Ves',10)]:
        db.add(Destination(vehicle_id=vehicle.id, name=name, origin=origin, distance=km,
                           note='DEMO · Orientačná vzdialenosť na testovanie.'))
    odo = 12000
    for day, destination, km, category in [(3,'Košice',90,'mimo mesto'),
            (10,'Mesto',20,'mesto'),(17,'Prešov',80,'mimo mesto'),(24,'Poprad',50,'mimo mesto')]:
        db.add(Trip(vehicle_id=vehicle.id, day=history.replace(day=day), start_odo=odo, end_odo=odo+km,
                    origin='Spišská Nová Ves', destination=destination, category=category,
                    purpose='DEMO · Návšteva zákazníka', note='DEMO · Testovacia jazda',
                    rate=vehicle.city_rate if category == 'mesto' else vehicle.outside_rate))
        odo += km
    for day, reading, liters, gross in [(12,12720,'30','49.20'),(26,13280,'35','57.75')]:
        db.add(Fuel(vehicle_id=vehicle.id, day=previous.replace(day=day), odo=reading,
                    liters=Decimal(liters), gross=Decimal(gross), vat=Decimal('23'),
                    station='DEMO čerpacia stanica', clock='17:00:00', note='DEMO · Fiktívny doklad'))
    audit(db, user, 'Demo dáta vytvorené', vehicle.id, history=history, proposal_month=previous)
    db.commit()
    return dict(vehicle_id=vehicle.id, year=previous.year, month=previous.month,
                start_odo=12240, end_odo=13280, existing=False)
