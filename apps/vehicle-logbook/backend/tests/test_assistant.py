"""Monthly wizard with a simulated OpenRouter.

Run from apps/vehicle-logbook/backend:  python -m pytest tests/test_assistant.py -q
Portal SSO is replaced by a stub identity (cookie value = username); nothing calls the real AI.
"""
import io
import json
import os
import unittest
from copy import deepcopy
from datetime import date, timedelta
from decimal import Decimal as D
from pathlib import Path
from tempfile import TemporaryDirectory

from alembic import command
from alembic.config import Config
from openpyxl import load_workbook

sandbox = TemporaryDirectory()
os.environ.setdefault("DATABASE_URL", f"sqlite:///{sandbox.name}/assistant.sqlite")
os.environ["COOKIE_SECURE"] = "0"

from fastapi.testclient import TestClient  # noqa: E402

from app import ai, portal_sso  # noqa: E402
from app.db import Fuel, Session, Trip, Vehicle  # noqa: E402
from app.main import app  # noqa: E402
from sqlalchemy import select  # noqa: E402

BASE = Path(__file__).resolve().parents[1]
PNG = b"\x89PNG\r\n\x1a\n" + b"\0" * 64
PDF = b"%PDF-1.4\n%fictional receipt\n"


class FakeAI:
    """Stands in for `ai.post`: queued receipt JSON for structured calls, queued assistant messages for the chat."""
    def __init__(self):
        self.receipts, self.chat, self.calls, self.error = [], [], [], None

    def __call__(self, model, messages, timeout, **extra):
        self.calls.append(dict(model=model, messages=deepcopy(messages), **extra))
        if self.error:
            raise self.error
        if "response_format" in extra:
            return {"content": json.dumps(self.receipts.pop(0))}
        return self.chat.pop(0)


FAKE = FakeAI()


def stub_identity(request):
    from fastapi import HTTPException
    slug = request.cookies.get("kbm_portal_session")
    if not slug:
        raise HTTPException(401, "Prihláste sa do portálu KBM.")
    return {"slug": slug, "admin": slug == "maros", "name": "Maroš Sokolák" if slug == "maros" else slug, "apps": ["vehicle-logbook"]}


class AssistantFlowTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        config = Config(str(BASE / "alembic.ini"))
        command.upgrade(config, "head")
        command.check(config)  # ORM models and migrations must match
        portal_sso.portal_identity = stub_identity
        ai.post = FAKE
        os.environ["OPENROUTER_API_KEY"] = "test-key"
        cls.admin = TestClient(app, cookies={"kbm_portal_session": "maros"})
        demo = cls.admin.post("/api/demo").json()
        cls.vehicle = demo["vehicle_id"]
        cls.month = date(demo["year"], demo["month"], 1)

    def setUp(self):
        FAKE.error = None
        FAKE.chat.clear()
        FAKE.receipts.clear()

    def ok(self, response, status=200):
        self.assertEqual(response.status_code, status, response.text)
        return response.json()

    def day(self, number):
        return self.month.replace(day=number).isoformat()

    def open(self, vehicle=None):
        return self.ok(self.admin.post(f"/api/vehicles/{vehicle or self.vehicle}/assistant", json={"month": self.month.isoformat()}))

    def operate(self, sid, *operations, status=200):
        return self.ok(self.admin.post(f"/api/assistant/{sid}/operations", json={"operations": list(operations)}), status)

    def new_vehicle(self, registration, start, odo):
        return self.ok(self.admin.post("/api/vehicles", json={
            "name": registration, "registration": registration, "start_date": start, "initial_odo": odo,
            "capacity": 60, "initial_liters": 30, "city_rate": 7, "outside_rate": 6}))["id"]

    @staticmethod
    def trip(day, destination, km, category="mimo mesto"):
        return {"action": "add_trip", "day": day, "destination": destination, "km": km, "category": category}

    def receipt(self, day=None, liters=None, gross=None, odo=None, unreadable=()):
        return {"day": day, "station": "DEMO pumpa (fiktívna)", "liters": liters, "gross": gross, "currency": "EUR",
                "vat": 23, "odo": odo, "unreadable": list(unreadable)}

    def test_full_month_flow(self):
        draft = self.open()
        sid = draft["id"]
        self.assertEqual((draft["status"], draft["expected_start"]), ("draft", 12240))
        self.assertTrue(draft["assistant"]["configured"])

        # Upload limits and file type checks.
        for name, content in [("blocek1.png", PNG), ("blocek2.pdf", PDF), ("blocek3.png", PNG + b"3")]:
            draft = self.ok(self.admin.post(f"/api/assistant/{sid}/files", files={"file": (name, content)}))
        self.ok(self.admin.post(f"/api/assistant/{sid}/files", files={"file": ("again.png", PNG)}), 409)
        self.ok(self.admin.post(f"/api/assistant/{sid}/files", files={"file": ("x.txt", b"hello")}), 422)
        self.assertEqual([f["status"] for f in draft["files"]], ["pending"] * 3)
        self.assertTrue(draft["receipt_problems"])  # unprocessed uploads block approval

        # The AI reads receipts: one complete, one with an unreadable total, one duplicating the logbook.
        FAKE.receipts += [{"is_receipt": True, "receipts": [self.receipt(self.day(5), 31.4, 51.81, 12410)]},
                          {"is_receipt": True, "receipts": [self.receipt(self.day(20), 40, None, None, ["gross"])]},
                          {"is_receipt": True, "receipts": [self.receipt(self.day(12), 30, 49.2, 12720)]}]
        draft = self.ok(self.admin.post(f"/api/assistant/{sid}/extract"))
        self.assertEqual(FAKE.calls[-1]["response_format"]["json_schema"]["strict"], True)
        receipts = {r["id"]: r for r in draft["receipts"]}
        self.assertEqual(set(receipts), {"B1", "B2", "B3"})
        self.assertEqual((receipts["B2"]["missing"], receipts["B2"]["unreadable"]), (["gross"], ["gross"]))
        self.assertIn("evidencii", receipts["B3"]["duplicate"])
        self.assertEqual(len(draft["receipt_problems"]), 2)
        draft = self.operate(sid, {"action": "update_receipt", "row": "B2", "gross": "64.40"}, {"action": "delete_receipt", "row": "B3"})
        self.assertEqual(draft["receipt_problems"], [])

        # The user enters the closing reading and the trips; every trip is a business trip.
        draft = self.operate(sid, {"action": "set_odometers", "end_odo": 13280},
                             self.trip(self.day(3), "Košice", 170), self.trip(self.day(8), "Poprad", 310),
                             self.trip(self.day(15), "Košice", 280), self.trip(self.day(22), "Mesto", 280, "mesto"))
        self.assertEqual((draft["distance"], draft["planned"]), (1040, 1040))
        self.assertEqual(draft["problems"], [])
        trips = draft["trips"]
        self.assertEqual((trips[0]["start_odo"], trips[-1]["end_odo"]), (12240, 13280))
        self.assertTrue(all(t["km_confirmed"] for t in trips))
        self.assertTrue(draft["can_approve"])
        self.assertIn("Košice", [d["name"] for d in draft["destinations"]])
        # every refuel fills the tank; trips between refuels burn what was refuelled after them
        refuels = [r for r in draft["tank"]["rows"].values() if r["used"] is None]
        self.assertTrue(all(D(r["after"]) == D(draft["tank"]["capacity"]) for r in refuels))

        # A changed km breaks the odometer sum: approval is blocked until it is fixed.
        draft = self.operate(sid, {"action": "update_trip", "row": "J4", "km": 250})
        self.assertTrue(draft["problems"])
        self.assertFalse(draft["can_approve"])
        draft = self.operate(sid, {"action": "update_trip", "row": "J4", "km": 280})
        self.assertTrue(draft["can_approve"])
        self.operate(sid, {"action": "update_trip", "row": "J99", "day": self.day(3)}, status=422)

        # Another employee cannot see the draft.
        self.ok(TestClient(app, cookies={"kbm_portal_session": "zdenko"}).get(f"/api/assistant/{sid}"), 404)

        # Approval: stale version rejected, receipts must be confirmed, then one transaction, then idempotent repeat.
        self.ok(self.admin.post(f"/api/assistant/{sid}/approve", json={"version": draft["version"] - 1}), 409)
        self.ok(self.admin.post(f"/api/assistant/{sid}/approve", json={"version": draft["version"]}), 409)
        saved = self.ok(self.admin.post(f"/api/assistant/{sid}/approve", json={"version": draft["version"], "receipts_checked": True}))
        again = self.ok(self.admin.post(f"/api/assistant/{sid}/approve", json={"version": draft["version"]}))
        self.assertEqual((saved["status"], saved["result"]), ("saved", again["result"]))
        with Session() as db:
            trips = list(db.scalars(select(Trip).where(Trip.draft_id == saved["result"]["draft_id"])))
            fuels = list(db.scalars(select(Fuel).where(Fuel.draft_id == saved["result"]["draft_id"])))
        self.assertEqual({t.purpose for t in trips}, {"Služobná cesta"})
        self.assertEqual(sorted((f.odo is None, str(f.liters)) for f in fuels), [(False, "31.4000000000"), (True, "40.0000000000")])
        self.ok(self.admin.post(f"/api/assistant/{sid}/messages", json={"text": "ešte niečo"}), 409)

        report = self.ok(self.admin.get(f"/api/vehicles/{self.vehicle}/records",
                                        params={"year": self.month.year, "month": self.month.month}))
        self.assertEqual((report["opening_odo"], report["closing_odo"]), (12240, 13280))
        export = self.admin.get(f"/api/vehicles/{self.vehicle}/export",
                                params={"year": self.month.year, "month": self.month.month, "format": "xlsx"})
        self.assertEqual(load_workbook(io.BytesIO(export.content)).sheetnames, ["Mesačný výkaz", "Tankovanie"])
        if Path(os.getenv("PDF_FONT", "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf")).exists():
            export = self.admin.get(f"/api/vehicles/{self.vehicle}/export",
                                    params={"year": self.month.year, "month": self.month.month, "format": "pdf"})
            self.assertTrue(export.content.startswith(b"%PDF"), export.text)

        # The saved month can be redone; the old estimate goes away only on approval.
        self.ok(self.admin.delete(f"/api/assistant/{sid}"))
        draft = self.open()
        self.assertEqual(draft["existing"]["replaceable"], 4)
        self.assertIn("Nahradiť uložený odhad", draft["messages"][-1]["text"])
        draft = self.operate(draft["id"], {"action": "set_replace", "replace": True})
        self.assertTrue(draft["replace_existing"])

    def test_advisor_tries_changes_and_only_advises(self):
        """The chat runs the agent loop: the model calls `vyskusaj`, gets the check of a copy, then writes steps.
        Nothing in the draft changes."""
        vehicle = self.new_vehicle("TEST-ADVICE", self.day(1), 5000)
        with Session() as db:
            db.add(Fuel(vehicle_id=vehicle, day=date.fromisoformat(self.day(10)), odo=None, liters=D("45"),
                        gross=D("70"), vat=D("23"), station="Shell", clock="", note="FleetCor 1, poukážka 1"))
            db.commit()
        sid = self.open(vehicle)["id"]
        draft = self.operate(sid, {"action": "set_odometers", "end_odo": 5900},
                             self.trip(self.day(5), "Martin", 100), self.trip(self.day(20), "Košice", 800))
        self.assertEqual(draft["problems"], [])
        before = draft["trips"]
        FAKE.chat += [
            {"content": "", "tool_calls": [{"id": "c1", "type": "function", "function": {"name": "vyskusaj", "arguments": json.dumps(
                {"changes": [{"action": "update_trip", "row": "J2", "day": self.day(8)}]})}}]},
            {"content": "", "tool_calls": [{"id": "c2", "type": "function", "function": {"name": "vyskusaj", "arguments": '{"changes": "zle"}'}}]},
            {"content": "1. Pred tankovaním 10. 12. chýba asi 450 km – presuňte jazdu Košice na 8."}]
        draft = self.ok(self.admin.post(f"/api/assistant/{sid}/messages", json={"text": "Skontroluj mesiac."}))
        self.assertEqual(draft["messages"][-1]["text"], "1. Pred tankovaním 10. 12. chýba asi 450 km – presuňte jazdu Košice na 8.")
        self.assertEqual(draft["trips"], before)   # advice only
        first = FAKE.calls[-3]["messages"]
        self.assertTrue(first[-1]["content"].startswith("DATA"))
        data = json.loads(first[-1]["content"].split("```json\n", 1)[1].rsplit("\n```", 1)[0])
        window = data["kontrola"]["tankovania"][0]
        self.assertEqual((window["datum"], window["km_od_predosleho"], window["stav"]), (self.day(10), 100, "low"))
        tried = json.loads(FAKE.calls[-2]["messages"][-1]["content"])   # the tool result after moving Košice before the refuel
        self.assertEqual(tried["tankovania"][0]["km_od_predosleho"], 900)
        self.assertIn("chyba", json.loads(FAKE.calls[-1]["messages"][-1]["content"]))
        self.assertEqual(FAKE.calls[-1]["tools"][0]["function"]["name"], "vyskusaj")

    def test_destination_brings_last_km(self):
        """A destination driven before gets the same km as last time; „+“ creates a placeholder without a destination."""
        previous = (self.month - timedelta(days=1)).replace(day=1)
        vehicle = self.new_vehicle("TEST-HIST", previous.isoformat(), 5000)
        with Session() as db:
            for number, start, end, place in ((3, 5000, 5100, "Martin"), (10, 5100, 5196, "Martin"), (17, 5196, 5476, "Košice")):
                db.add(Trip(vehicle_id=vehicle, day=previous.replace(day=number), start_odo=start, end_odo=end,
                            origin="Žilina", destination=place, purpose="", category="mimo mesto", note="", rate=D("6")))
            db.commit()
        draft = self.open(vehicle)
        self.assertEqual({d["name"]: d["km"] for d in draft["destinations"]}, {"Košice": 280, "Martin": 96})
        sid = draft["id"]
        draft = self.operate(sid, {"action": "add_trip", "day": self.day(4), "destination": "Doplňte cieľ"})
        self.assertFalse(draft["trips"][0]["km_confirmed"])
        self.assertTrue(any("nemajú cieľ" in p for p in draft["problems"]))
        draft = self.operate(sid, {"action": "update_trip", "row": "J1", "destination": "Martin"})
        trip = draft["trips"][0]
        self.assertEqual((trip["distance"], trip["km_confirmed"], trip["purpose"]), (96, True, "Služobná cesta"))
        # the inline row sends destination + km together; the type follows the destination
        trip = self.operate(sid, {"action": "update_trip", "row": "J1", "destination": "Mesto", "km": 12})["trips"][0]
        self.assertEqual((trip["category"], trip["distance"]), ("mesto", 12))
        trip = self.operate(sid, {"action": "update_trip", "row": "J1", "destination": "Košice"})["trips"][0]
        self.assertEqual((trip["category"], trip["distance"]), ("mimo mesto", 280))
        # „Mesto“ without km (last trip of the month) is not confirmed, so the odometer fills in the rest
        trip = self.operate(sid, {"action": "update_trip", "row": "J1", "destination": "Mesto", "clear": ["km"]})["trips"][0]
        self.assertEqual((trip["category"], trip["km_confirmed"]), ("mesto", False))

    def test_ai_errors_keep_the_draft(self):
        sid = self.open(self.new_vehicle("TEST-ERR", self.day(1), 1000))["id"]
        FAKE.error = ai.OpenRouterError(429, "limit")
        draft = self.ok(self.admin.post(f"/api/assistant/{sid}/messages", json={"text": "Skontroluj"}))
        self.assertIn("preťažená", draft["error"])
        self.assertEqual([m["role"] for m in draft["messages"][-2:]], ["user", "error"])
        self.ok(self.admin.post(f"/api/assistant/{sid}/files", files={"file": ("b.png", PNG + b"x")}))
        self.assertEqual(self.ok(self.admin.post(f"/api/assistant/{sid}/extract"))["files"][0]["status"], "error")
        FAKE.error = None
        os.environ["OPENROUTER_API_KEY"] = ""
        try:
            draft = self.ok(self.admin.post(f"/api/assistant/{sid}/messages", json={"text": "Ahoj"}))
            self.assertIn("OPENROUTER_API_KEY", draft["error"])
            self.assertFalse(draft["assistant"]["configured"])
        finally:
            os.environ["OPENROUTER_API_KEY"] = "test-key"
        # invalid receipt JSON is reported, not applied
        FAKE.receipts.append({"is_receipt": "áno?", "receipts": 5})
        draft = self.ok(self.admin.post(f"/api/assistant/{sid}/extract"))
        self.assertIn("neplatné údaje", draft["error"])
        self.ok(self.admin.delete(f"/api/assistant/{sid}"))
        self.ok(self.admin.get(f"/api/assistant/{sid}"), 404)

    def test_overloaded_model_falls_back_once(self):
        models = []
        original = ai.post

        def busy(model, messages, timeout, **extra):
            models.append(model)
            if len(models) == 1:
                raise ai.OpenRouterError(503, "busy")
            return {"content": "OK"}
        ai.post = busy
        try:
            self.assertEqual(ai.advise({}, [], "ahoj", lambda changes: {}), "OK")
        finally:
            ai.post = original
        self.assertEqual(models, [ai.model_name(), ai.fallback_model()])

    def test_receipt_schema_is_strict(self):
        schema = ai._strict(ai.ReceiptExtraction.model_json_schema())
        self.assertEqual(schema["required"], list(schema["properties"]))
        self.assertFalse(schema["additionalProperties"])
        fields = schema["$defs"]["ReceiptFields"]
        self.assertFalse(fields["additionalProperties"])
        self.assertEqual(fields["properties"]["odo"], {"type": ["integer", "null"], "description": fields["properties"]["odo"]["description"]})
        self.assertNotIn("default", json.dumps(schema))

    def test_vehicle_start_date(self):
        """No trips or receipts before the start of records; the old monthly-draft approval refuses assistant drafts."""
        vehicle = self.new_vehicle("TEST-START", self.day(15), 1000)
        sid = self.open(vehicle)["id"]
        self.operate(sid, self.trip(self.day(3), "Košice", 600), status=422)
        self.operate(sid, {"action": "add_receipt", "day": self.day(3), "liters": "20", "gross": "33"}, status=422)
        self.ok(self.admin.post(f"/api/assistant/{sid}/files", files={"file": ("early.png", PNG + b"early")}))
        FAKE.receipts.append({"is_receipt": True, "receipts": [self.receipt(self.day(3), 20, 33)]})
        draft = self.ok(self.admin.post(f"/api/assistant/{sid}/extract"))
        self.assertTrue(any("pred začiatkom evidencie" in p for p in draft["receipt_problems"]))
        draft = self.operate(sid, {"action": "delete_receipt", "row": "B1"}, {"action": "set_odometers", "end_odo": 1600},
                             self.trip(self.day(16), "Košice", 600))
        self.assertTrue(draft["can_approve"], draft["problems"])
        saved = self.ok(self.admin.post(f"/api/assistant/{sid}/approve", json={"version": draft["version"]}))
        response = self.admin.post(f"/api/vehicles/{vehicle}/monthly-drafts/{saved['result']['draft_id']}/approve",
                                   json={"reviewed": True, "rows": [{"day": self.day(20), "end_odo": 1100, "category": "mesto"}]})
        self.assertEqual(response.status_code, 409, response.text)

    def test_city_limit_changes_in_locked_vehicle(self):
        """An Excel lock blocks vehicle settings, except the city km limit that only steers the wizard."""
        vehicle = self.new_vehicle("TEST-LOCK", self.day(1), 1000)
        with Session() as db:
            db.get(Vehicle, vehicle).imported_lock = date.fromisoformat(self.day(10))
            db.commit()
        body = {"name": "TEST-LOCK", "registration": "TEST-LOCK", "start_date": self.day(1), "initial_odo": 1000,
                "capacity": 60, "initial_liters": 30, "city_rate": 7, "outside_rate": 6, "city_limit": 35}
        self.assertEqual(self.ok(self.admin.put(f"/api/vehicles/{vehicle}", json=body))["city_limit"], 35)
        self.assertEqual(self.admin.put(f"/api/vehicles/{vehicle}", json={**body, "city_rate": 8}).status_code, 409)

    def test_saved_fuels_and_manual_trips_are_loaded(self):
        """Rows already in the logbook are loaded read-only, counted in the tank, and draft trips fill the km between."""
        vehicle = self.new_vehicle("TEST-MAN1", self.day(1), 5000)
        with Session() as db:
            for number, start, end, place in ((10, 5100, 5200, "Martin"), (20, 5400, 5450, "Ružomberok")):
                db.add(Trip(vehicle_id=vehicle, day=date.fromisoformat(self.day(number)), start_odo=start, end_odo=end,
                            origin="Žilina", destination=place, purpose="Servis", category="mimo mesto", note="", rate=D("6")))
            db.add(Fuel(vehicle_id=vehicle, day=date.fromisoformat(self.day(12)), odo=None, liters=D("40"),
                        gross=D("64.00"), vat=D("23"), station="Shell Žilina", clock="08:00", note="FleetCor 123, poukážka 9"))
            db.commit()
        draft = self.open(vehicle)
        sid = draft["id"]
        self.assertEqual((draft["start_odo"], draft["saved"]["km"], draft["tank"]["purchased"]), (5000, 150, "40.0"))
        self.assertIn("načítal 1 tankovanie", " ".join(m["text"] for m in draft["messages"]))
        draft = self.operate(sid, {"action": "set_odometers", "end_odo": 5600}, self.trip(self.day(5), "Košice", 100),
                             self.trip(self.day(15), "Poprad", 200), self.trip(self.day(25), "Košice", 150))
        self.assertEqual((draft["problems"], draft["planned"]), ([], 600))
        self.assertTrue(draft["can_approve"])
        # The saved fuel's odometer can be filled in from the wizard (logbook endpoint, then „refresh“): it becomes an anchor.
        fuel = draft["saved"]["fuels"][0]
        body = {k: fuel[k] for k in ("day", "liters", "gross", "vat", "station", "note", "measured")}
        self.ok(self.admin.put(f"/api/vehicles/{vehicle}/fuel/{fuel['id']}", json={**body, "odo": 5250, "clock": fuel["clock"]}))
        draft = self.operate(sid, {"action": "refresh"})
        self.assertEqual(draft["saved"]["fuels"][0]["odo"], 5250)
        self.assertTrue(any("nie je žiadna jazda" in p for p in draft["problems"]), draft["problems"])   # 5 200 → 5 250 has no trip
        self.ok(self.admin.put(f"/api/vehicles/{vehicle}/fuel/{fuel['id']}", json={**body, "odo": None, "clock": fuel["clock"]}))
        draft = self.operate(sid, {"action": "refresh"})
        self.assertTrue(draft["can_approve"], draft["problems"])
        saved = self.ok(self.admin.post(f"/api/assistant/{sid}/approve", json={"version": draft["version"]}))
        self.assertEqual(len(saved["result"]["trip_ids"]), 3)
        with Session() as db:
            month = list(db.scalars(select(Trip).where(Trip.vehicle_id == vehicle).order_by(Trip.day, Trip.start_odo)))
        self.assertEqual(sum(1 for t in month if t.draft_id is None), 2)  # manual trips untouched
        for previous, trip in zip(month, month[1:]):
            self.assertEqual(previous.end_odo, trip.start_odo)

    def test_closing_reading_with_date(self):
        """The closing odometer may be read on another day, also in the next month; the opening one follows the logbook."""
        vehicle = self.new_vehicle("TEST-READ", self.day(1), 5000)
        sid = self.open(vehicle)["id"]
        last = (self.month.replace(day=28) + timedelta(days=4)).replace(day=1) - timedelta(days=1)
        read = min(last + timedelta(days=3), date.today())
        draft = self.operate(sid, {"action": "set_odometers", "end_odo": 6000, "end_day": read.isoformat()})
        self.assertEqual(draft["closing"], {"day": read.isoformat(), "odo": 6000, "estimated": False})
        self.assertEqual((draft["distance"], draft["days"][-1]["day"]), (1000, read.isoformat()))
        draft = self.operate(sid, {"action": "set_odometers", "end_day": self.day(20)}, self.trip(self.day(10), "Martin", 1000))
        self.assertTrue(draft["days"][20]["after_reading"] and not draft["days"][19]["after_reading"])
        self.assertEqual(draft["problems"], [])
        self.operate(sid, {"action": "set_odometers", "end_day": "2000-01-01"}, status=422)
        self.operate(sid, {"action": "set_odometers", "start_odo": 4000}, status=422)
        # a trip after the reading day does not block: it continues from the reading and is saved with the month
        draft = self.operate(sid, self.trip(self.day(25), "Martin", 100))
        later = next(t for t in draft["trips"] if t["day"] == self.day(25))
        self.assertEqual((draft["problems"], draft["planned"], later["start_odo"], later["end_odo"]), ([], 1000, 6000, 6100))
        self.assertTrue(draft["can_approve"])
        saved = self.ok(self.admin.post(f"/api/assistant/{sid}/approve", json={"version": draft["version"]}))
        self.assertEqual(len(saved["result"]["trip_ids"]), 2)

    def test_month_end_reading_estimate(self):
        """Read after the month: the month-end odometer is estimated (minus later trips, else by days) and can be typed."""
        vehicle = self.new_vehicle("TEST-MEND", self.day(1), 5000)
        sid = self.open(vehicle)["id"]
        month_end = (self.month.replace(day=28) + timedelta(days=4)).replace(day=1) - timedelta(days=1)
        read = month_end + timedelta(days=3)
        if read > date.today():
            self.skipTest("reading date would be in the future")
        draft = self.operate(sid, {"action": "set_odometers", "end_odo": 6000, "end_day": read.isoformat()})
        days = (read - self.month).days + 1
        self.assertEqual(draft["month_end"], {"day": month_end.isoformat(), "estimated": True, "after_km": None,
                                              "odo": 5000 + round(1000 * month_end.day / days)})
        draft = self.operate(sid, self.trip(self.day(10), "Martin", 950), self.trip((month_end + timedelta(days=2)).isoformat(), "Žilina", 50))
        self.assertEqual((draft["month_end"]["odo"], draft["month_end"]["after_km"]), (5950, 50))
        draft = self.operate(sid, {"action": "set_odometers", "month_end_odo": 5950})
        self.assertEqual((draft["month_end"]["estimated"], draft["problems"]), (False, []))
        draft = self.operate(sid, {"action": "set_odometers", "month_end_odo": 5900})   # pevný bod: km jázd už nesedia
        self.assertTrue(draft["problems"])
        self.operate(sid, {"action": "set_odometers", "month_end_odo": 7000}, status=422)
        draft = self.operate(sid, {"action": "set_odometers", "clear": ["month_end_odo"]})
        self.assertTrue(draft["month_end"]["estimated"])

    def test_shorten_next_trip(self):
        """A later trip that swallowed this month's km can be shortened to start at the closing reading on approval."""
        vehicle = self.new_vehicle("TEST-SHORT", (self.month - timedelta(days=1)).replace(day=1).isoformat(), 9000)
        later = (self.month + timedelta(days=32)).replace(day=2)
        with Session() as db:
            db.add(Trip(vehicle_id=vehicle, day=later, start_odo=9000, end_odo=11000, origin="Žilina", destination="mesto",
                        purpose="", category="mesto", note="", rate=D("7")))
            db.commit()
        sid = self.open(vehicle)["id"]
        draft = self.operate(sid, {"action": "set_odometers", "end_odo": 9600}, self.trip(self.day(10), "Martin", 600))
        self.assertTrue(any("Skrátiť jazdu" in p for p in draft["problems"]), draft["problems"])
        self.assertTrue(draft["next_trip"]["can_shorten"])
        draft = self.operate(sid, {"action": "set_shorten_next", "replace": True})
        self.assertTrue(draft["can_approve"], draft["problems"])
        self.ok(self.admin.post(f"/api/assistant/{sid}/approve", json={"version": draft["version"]}))
        with Session() as db:
            trip = db.scalar(select(Trip).where(Trip.vehicle_id == vehicle, Trip.day == later))
        self.assertEqual((trip.start_odo, trip.end_odo), (9600, 11000))

    def test_reorder_day(self):
        """Dragging rows of a day: trips swap, a refuel without an odometer lands between them and keeps that place."""
        vehicle = self.new_vehicle("TEST-ORDER", (self.month - timedelta(days=1)).replace(day=1).isoformat(), 5000)
        sid = self.open(vehicle)["id"]
        draft = self.operate(sid, {"action": "set_odometers", "end_odo": 5300}, self.trip(self.day(10), "Martin", 100),
                             self.trip(self.day(10), "Košice", 200),
                             {"action": "add_receipt", "day": self.day(10), "liters": "20", "gross": "33"})
        first, second = [t["id"] for t in draft["trips"]]
        self.assertEqual([r for r in draft["tank"]["order"] if r in {first, second, "B1"}], [first, second, "B1"])
        ops = lambda rows: {"action": "reorder", "day": self.day(10), "rows": rows}  # noqa: E731
        self.operate(sid, ops([second, "B1"]), status=422)   # a row is missing
        draft = self.operate(sid, ops([second, "B1", first]))
        trips = {t["id"]: t for t in draft["trips"]}
        self.assertEqual(draft["tank"]["order"], [second, "B1", first])
        self.assertEqual((trips[second]["start_odo"], trips[first]["start_odo"]), (5000, trips[second]["end_odo"]))
        self.assertEqual(draft["tank"]["rows"]["B1"]["km"], 200)
        self.assertNotIn("status", draft["tank"]["rows"]["B1"])   # 20 l cannot fill the tank: no km hint
        draft = self.operate(sid, {"action": "update_receipt", "row": "B1", "liters": "45"})
        hint = draft["tank"]["rows"]["B1"]   # km the window lacks for the norm: burned litres × 100 / norm − km
        self.assertEqual(hint["norm_km"], int(D(hint["burned"]) * 100 / D(6)))
        self.assertEqual(hint["gap"], round(hint["norm_km"] - hint["km"], -1))
        saved = self.ok(self.admin.post(f"/api/assistant/{sid}/approve", json={"version": draft["version"], "receipts_checked": True}))
        self.assertEqual(saved["status"], "saved")
        with Session() as db:
            fuel = db.scalar(select(Fuel).where(Fuel.vehicle_id == vehicle))
        self.assertEqual(fuel.odo, trips[second]["end_odo"])

    def test_drag_trip_before_refuel_with_odometer(self):
        """A refuel with an odometer cannot move, but a trip can be dragged before it: it then belongs to the segment
        that ends at that reading."""
        vehicle = self.new_vehicle("TEST-ANCHOR", (self.month - timedelta(days=1)).replace(day=1).isoformat(), 5000)
        sid = self.open(vehicle)["id"]
        draft = self.operate(sid, {"action": "set_odometers", "end_odo": 5300},
                             {"action": "add_trip", "day": self.day(10), "destination": "Klient A"},
                             {"action": "add_trip", "day": self.day(10), "destination": "Klient B"},
                             {"action": "add_trip", "day": self.day(20), "destination": "Klient C"},
                             {"action": "add_receipt", "day": self.day(10), "liters": "40", "gross": "60", "odo": 5100})
        a, b, _ = [t["id"] for t in draft["trips"]]
        self.assertEqual([r for r in draft["tank"]["order"] if r in {a, b, "B1"}], [a, "B1", b])
        draft = self.operate(sid, {"action": "reorder", "day": self.day(10), "rows": [a, b, "B1"]})
        trips = {t["id"]: t for t in draft["trips"]}
        self.assertEqual([r for r in draft["tank"]["order"] if r in {a, b, "B1"}], [a, b, "B1"])
        self.assertEqual(trips[b]["end_odo"], 5100)
        self.assertEqual(draft["problems"], [])
        draft = self.operate(sid, {"action": "reorder", "day": self.day(10), "rows": [a, "B1", b]})
        self.assertEqual({t["id"]: t for t in draft["trips"]}[b]["start_odo"], 5100)

    def test_current_month_and_cross_site_writes_rejected(self):
        today = date.today().replace(day=1)
        self.ok(self.admin.post(f"/api/vehicles/{self.vehicle}/assistant", json={"month": today.isoformat()}), 409)
        response = self.admin.post(f"/api/vehicles/{self.vehicle}/assistant", json={"month": self.month.isoformat()},
                                   headers={"Origin": "https://evil.example"})
        self.assertEqual(response.status_code, 403)


if __name__ == "__main__":
    unittest.main()
