"""Vyplniť mesiac podľa Excelu (FillCounter). Spúšťa sa samostatne: python -m unittest tests.test_fill"""
import os
import random
import unittest
from datetime import date, timedelta
from tempfile import TemporaryDirectory
from types import SimpleNamespace

from alembic import command
from alembic.config import Config

sandbox = TemporaryDirectory()
os.environ["DATABASE_URL"] = f"sqlite:///{sandbox.name}/fill.sqlite"
os.environ["COOKIE_SECURE"] = "0"

from fastapi import HTTPException  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from app import fill, portal_sso  # noqa: E402
from app.main import app  # noqa: E402
from pathlib import Path  # noqa: E402


def stub_identity(request):
    slug = request.cookies.get("kbm_portal_session")
    if not slug:
        raise HTTPException(401, "Prihláste sa.")
    return {"slug": slug, "admin": True, "name": slug, "apps": ["vehicle-logbook"]}


VEHICLE = {"name": "Test", "start_date": "2024-01-01", "initial_odo": 100, "initial_liters": 50, "initial_net": 0,
           "capacity": 60, "city_rate": 10, "outside_rate": 10, "city_limit": 60}


class FillTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        config = Config(str(Path(__file__).resolve().parents[1] / "alembic.ini"))
        command.upgrade(config, "head")
        command.check(config)
        portal_sso.portal_identity = stub_identity

    def setUp(self):
        self.client = TestClient(app, cookies={"kbm_portal_session": "tester"})
        self.addCleanup(self.client.close)

    def ok(self, response, status=200):
        self.assertEqual(response.status_code, status, response.text)
        return response.json()

    def vehicle(self, plate):
        data = self.ok(self.client.post("/api/vehicles", json={**VEHICLE, "registration": plate}))
        return f"/api/vehicles/{data['id']}"

    def fuel(self, path, day, odo, clock="18:00"):
        self.ok(self.client.post(path + "/fuel", json={"day": day, "odo": odo, "liters": "30", "gross": "50",
                                                       "vat": "20", "clock": clock}))
        self.edit(path, action="refill", day=day)   # obrazovka mesiaca po uložení tankovania
        self.recalc(path, day, odo)

    def recalc(self, path, day, odo, status=200):
        """Tlačidlo Prepočítať pri úseku, ktorý končí tachometrom `odo` v deň `day`."""
        return self.edit(path, status, action="recalc", day=day, odo=odo)

    def edit(self, path, status=200, **op):
        return self.ok(self.client.post(path + "/month", json=op), status)

    def sheet(self, path, month=1):
        return self.ok(self.client.get(path + "/month", params={"year": 2024, "month": month}))

    def trips(self, sheet):
        return [r for d in sheet["days"] for r in d["rows"] if r["type"] == "trip"]

    def test_free_days_fill_the_section_exactly(self):
        path = self.vehicle("FILL-1")
        self.edit(path, action="trip", day="2024-01-02", destination="KBM / SNV", km=195)
        self.fuel(path, "2024-01-05", 400)   # 1.–5. 1.: 300 km, 195 pevných, 105 na voľné dni 1., 3., 4., 5.
        sheet = self.sheet(path)
        trips = [t for t in self.trips(sheet) if t["day"] <= "2024-01-05"]
        self.assertEqual(sum(t["distance"] for t in trips), 300)
        self.assertEqual((trips[0]["start_odo"], trips[-1]["end_odo"]), (100, 400))
        self.assertEqual([t["distance"] for t in trips if not t["estimated"]], [195])
        self.assertTrue(all(t["estimated"] for t in trips if t["day"] != "2024-01-02"))
        first = sheet["sections"][0]
        self.assertEqual((first["budget"], first["planned_km"], first["problem"]), (300, 300, None))
        # pevná jazda sa zmení: ostatné jazdy si km nechajú, iba sa nadviaže tachometer; nanovo až po Prepočítať
        estimates = [(t["day"], t["distance"]) for t in trips if t["estimated"]]
        trip = next(t for t in trips if not t["estimated"])
        self.edit(path, action="trip", id=trip["id"], day="2024-01-02", destination="KBM / SNV", km=250)
        sheet = self.sheet(path)
        trips = [t for t in self.trips(sheet) if t["day"] <= "2024-01-05"]
        self.assertEqual([(t["day"], t["distance"]) for t in trips if t["estimated"]], estimates)
        self.assertEqual((trips[0]["start_odo"], trips[-1]["end_odo"]), (100, 400))   # jazda 5. 1. ostane pred tankovaním
        self.assertEqual(len(trips), 5)
        self.assertIn("o 55 km viac", sheet["sections"][0]["problem"])
        self.assertTrue(sheet["sections"][0]["recalc"])
        self.recalc(path, "2024-01-05", 400)
        trips = [t for t in self.trips(self.sheet(path)) if t["day"] <= "2024-01-05"]
        self.assertEqual((sum(t["distance"] for t in trips), trips[-1]["end_odo"]), (300, 400))
        self.recalc(path, "2024-01-05", 401, status=422)   # taký úsek nie je

    def test_problems_are_named(self):
        path = self.vehicle("FILL-2")
        self.edit(path, action="trip", day="2024-01-02", destination="Košice", km=500)
        self.fuel(path, "2024-01-03", 400)
        self.assertIn("o 200 km viac", self.sheet(path)["sections"][0]["problem"])
        self.assertFalse(self.sheet(path)["sections"][0]["recalc"])   # prepočet to neopraví, tlačidlo sa neukáže
        self.edit(path, action="reading", day="2024-01-10", odo=350)   # nižší ako tankovanie 3. 1.
        problems = [s["problem"] for s in self.sheet(path)["sections"]]
        self.assertTrue(any(p and "je nižší ako" in p for p in problems), problems)

    def test_fuel_odometer_is_fixed_in_the_month(self):
        path = self.vehicle("FILL-6")
        self.fuel(path, "2024-01-05", 400)
        self.fuel(path, "2024-01-10", 350)   # preklep: nižší ako 5. 1.
        self.assertTrue(any(s["problem"] and "je nižší ako" in s["problem"] for s in self.sheet(path)["sections"]))
        refuel = next(r for d in self.sheet(path)["days"] for r in d["rows"] if r["type"] == "fuel" and r["odo"] == 350)
        self.edit(path, action="fuelodo", id=refuel["id"], day="2024-01-10", odo=650)
        self.recalc(path, "2024-01-10", 650)
        sheet = self.sheet(path)
        self.assertEqual([s["problem"] for s in sheet["sections"] if not s["open"]], [None, None])
        trips = [t for t in self.trips(sheet) if "2024-01-05" < t["day"] <= "2024-01-10"]
        self.assertEqual((sum(t["distance"] for t in trips), trips[-1]["end_odo"]), (250, 650))
        self.edit(path, 404, action="fuelodo", id=999999, day="2024-01-10", odo=700)

    def test_estimated_trip_can_be_deleted_alone(self):
        path = self.vehicle("FILL-9")
        self.fuel(path, "2024-01-10", 400)
        key = lambda sheet: [(t["id"], t["day"], t["start_odo"], t["end_odo"], t["destination"]) for t in self.trips(sheet)]
        before = key(self.sheet(path))
        victim = before[1]
        self.edit(path, action="delete", id=victim[0], day=victim[1])
        # ostatné jazdy si km nechajú, iba sa nadviaže tachometer
        after = key(self.sheet(path))
        self.assertEqual([(t[0], t[3] - t[2]) for t in after], [(t[0], t[3] - t[2]) for t in before if t != victim])
        self.assertEqual(after[0][2], 100)
        self.assertTrue(all(a[3] == b[2] for a, b in zip(after, after[1:])))

    def test_reading_day_belongs_to_its_section(self):
        path = self.vehicle("FILL-7")
        self.edit(path, action="reading", day="2024-01-05", odo=300)   # koniec piatku: jazdy 5. 1. patria do úseku
        for _ in range(2):   # opakovaný prepočet nesmie pridávať jazdy
            self.recalc(path, "2024-01-05", 300)
        sheet = self.sheet(path)
        trips = [t for t in self.trips(sheet) if t["day"] <= "2024-01-05"]
        self.assertEqual(len([t for t in trips if t["day"] == "2024-01-05"]), 1)
        self.assertEqual((sum(t["distance"] for t in trips), trips[-1]["end_odo"]), (200, 300))
        self.assertIsNone(sheet["sections"][0]["problem"])

    def test_refuel_before_eleven_counts_the_day_before(self):
        path = self.vehicle("FILL-3")
        self.fuel(path, "2024-01-04", 250, clock="08:30")   # koniec 3. 1. = 250
        sheet = self.sheet(path)
        upto = [t for t in self.trips(sheet) if t["day"] <= "2024-01-03"]
        self.assertEqual(upto[-1]["end_odo"], 250)
        self.assertFalse([t for t in self.trips(sheet) if t["day"] == "2024-01-04"])   # otvorený úsek sa sám nedopĺňa

    def test_trip_is_dragged_across_the_refuel_of_its_day(self):
        path = self.vehicle("FILL-20")
        self.fuel(path, "2024-01-05", 400)
        self.edit(path, action="trip", day="2024-01-05", destination="Košice", km=90)
        self.edit(path, action="trip", day="2024-01-05", destination="Martin", km=30)
        day = lambda: next(d for d in self.sheet(path)["days"] if d["day"] == "2024-01-05")["rows"]
        order = lambda: [r["destination"] if r["type"] == "trip" else "tankovanie" for r in day()]
        refuel = next(r for r in day() if r["type"] == "fuel")["id"]
        trip = lambda name: next(r for r in day() if r.get("destination") == name)["id"]
        self.edit(path, action="move", id=trip("Košice"), fuel=refuel, before=True, day="2024-01-05")
        self.assertEqual(order()[-3:], ["Košice", "tankovanie", "Martin"])
        self.assertEqual(next(r for r in day() if r.get("destination") == "Košice")["end_odo"], 400)   # končí na tach. tankovania
        self.edit(path, action="move", id=trip("Košice"), fuel=refuel, before=False, day="2024-01-05")
        self.assertEqual(order()[-3:], ["tankovanie", "Košice", "Martin"])   # hneď za tankovaním
        rows = [r for r in day() if r["type"] == "trip"][-2:]
        self.assertEqual([(r["start_odo"], r["end_odo"]) for r in rows], [(400, 490), (490, 520)])
        self.edit(path, 422, action="move", id=trip("Košice"), fuel=None, day="2024-01-05")

    def test_zero_km_means_no_trip_that_day(self):
        path = self.vehicle("FILL-10")
        self.fuel(path, "2024-01-05", 400)
        trip = next(t for t in self.trips(self.sheet(path)) if t["day"] == "2024-01-03")
        self.edit(path, action="trip", id=trip["id"], day="2024-01-03", destination="Mesto", km=0)
        self.edit(path, action="trip", day="2024-01-04", destination="", km=0)   # aj nový riadok s 0
        self.recalc(path, "2024-01-05", 400)
        sheet = self.sheet(path)
        days = {d["day"]: d for d in sheet["days"]}
        for day in ("2024-01-03", "2024-01-04"):
            self.assertTrue(days[day]["holiday"])
            self.assertFalse([r for r in days[day]["rows"] if r["type"] == "trip"])   # ani Prepočítať ich nevyplní
        self.assertEqual(sum(t["distance"] for t in self.trips(sheet) if t["day"] <= "2024-01-05"), 300)
        # omylom 0: jazda sa dá do dňa znova pridať a deň už nie je „bez jazdy“
        self.edit(path, action="trip", day="2024-01-04", destination="Mesto", km=34)
        day = next(d for d in self.sheet(path)["days"] if d["day"] == "2024-01-04")
        self.assertFalse(day["holiday"])
        self.assertEqual([r["distance"] for r in day["rows"] if r["type"] == "trip"], [34])

    def test_refuel_shows_km_still_needed_by_litres(self):
        path = self.vehicle("FILL-11")   # nádrž 60 l, plná po každom tankovaní, norma 10 l/100 km
        self.ok(self.client.post(path + "/fuel", json={"day": "2024-01-02", "liters": "10", "gross": "20", "vat": "20"}))
        self.ok(self.client.post(path + "/fuel", json={"day": "2024-01-10", "liters": "40", "gross": "80", "vat": "20"}))
        self.edit(path, action="trip", day="2024-01-08", destination="Mesto", km=34)
        refuel = next(r for d in self.sheet(path)["days"] for r in d["rows"] if r["type"] == "fuel" and r["day"] == "2024-01-10")
        self.assertEqual((refuel["needed_km"], refuel["missing_km"]), (400, 366))   # 40 l ≈ 400 km, 34 zadaných

    def test_day_off_and_unknown_destination(self):
        path = self.vehicle("FILL-4")
        self.edit(path, action="dayoff", day="2024-01-02")
        self.fuel(path, "2024-01-03", 160)
        days = {d["day"]: d for d in self.sheet(path)["days"]}
        self.assertTrue(days["2024-01-02"]["holiday"])
        self.assertFalse([r for r in days["2024-01-02"]["rows"] if r["type"] == "trip"])
        self.assertIn("zadajte aj km", self.edit(path, 422, action="trip", day="2024-01-03", destination="Neznáme miesto XY")["detail"])

    def test_distribute_matches_excel_rules(self):
        vehicle = SimpleNamespace(city_limit=60, long_trip_chance=0.1, city_spread=0.3, city_share=0.7)
        places = [SimpleNamespace(name="Bratislava", distance=200), SimpleNamespace(name="Martin", distance=32)]
        days = [date(2024, 1, d) for d in range(1, 11)]
        for seed in range(30):
            plan = fill.distribute(vehicle, days, 900, places, random.Random(seed))
            self.assertEqual(sum(p[2] for p in plan.values()), 900)
            self.assertTrue(all(p[2] <= 60 for p in plan.values() if p[1] == "mesto"), plan)

    def test_long_trip_leaves_the_other_days_some_km(self):
        # odhad do dnes (19 dní × 30 km): dlhá jazda nesmie zobrať všetko a nechať koniec úseku bez jázd
        vehicle = SimpleNamespace(city_limit=60, long_trip_chance=1, city_spread=0.3, city_share=0.7)
        places = [SimpleNamespace(name="SNV", distance=190), SimpleNamespace(name="Martin", distance=32)]
        days = [date(2024, 1, 1) + timedelta(days=d) for d in range(19)]
        for seed in range(30):
            plan = fill.distribute(vehicle, days, 570, places, random.Random(seed))
            self.assertEqual(sum(p[2] for p in plan.values()), 570)
            self.assertEqual(len(plan), 19, plan)


if __name__ == "__main__":
    unittest.main()
