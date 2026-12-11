import io
import os
import unittest
from datetime import date
from decimal import Decimal
from pathlib import Path
from tempfile import TemporaryDirectory

from alembic import command
from alembic.config import Config
from fastapi.testclient import TestClient
from openpyxl import load_workbook

sandbox = TemporaryDirectory()
os.environ["DATABASE_URL"] = os.environ.get("LOGBOOK_TEST_DATABASE_URL") or f"sqlite:///{sandbox.name}/test.sqlite"
os.environ["COOKIE_SECURE"] = "0"

from app import portal_sso
from app.auth import hash_password
from app.db import Access, Session, User
from app.main import app


def stub_identity(request):
    """Portál nahradený: hodnota cookie = používateľ, správca je iba „tester“."""
    from fastapi import HTTPException
    slug = request.cookies.get("kbm_portal_session")
    if not slug:
        raise HTTPException(401, "Prihláste sa do portálu KBM.")
    return {"slug": slug, "admin": slug == ADMIN["username"], "name": slug, "apps": ["vehicle-logbook"]}


def member(username, *vehicle_ids):
    """Bežný používateľ s prístupom k vozidlám (účty sa inak zakladajú v portáli)."""
    with Session() as db:
        user = User(username=username, password=hash_password("x" * 16), admin=False)
        db.add(user); db.flush()
        db.add_all(Access(user_id=user.id, vehicle_id=v) for v in vehicle_ids)
        db.commit()
    return TestClient(app, cookies={"kbm_portal_session": username})

D = Decimal
ADMIN = {"username":"tester", "password":"only-for-testing"}
VEHICLE = {"name":"Test", "registration":"TEST-1", "start_date":"2024-01-01", "initial_odo":100,
           "initial_liters":20, "initial_net":30, "capacity":60, "city_rate":8, "outside_rate":6}
BASE = Path(__file__).resolve().parents[1]

class LogbookTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        config = Config(str(BASE / "alembic.ini"))
        command.upgrade(config, "head")
        command.check(config)
        portal_sso.portal_identity = stub_identity

    def setUp(self):
        self.client = TestClient(app, cookies={"kbm_portal_session": ADMIN["username"]})
        self.addCleanup(self.client.close)

    def assert_status(self, response, expected=200):
        self.assertEqual(response.status_code,expected,response.text)
        return response.json()

    def add_vehicle(self, suffix):
        vehicle = self.assert_status(self.client.post("/api/vehicles",json={**VEHICLE,"registration":"TEST-"+suffix}))
        return f"/api/vehicles/{vehicle['id']}"

    def trip(self,path,end,start=None,day="2024-01-15"):
        return self.client.post(path+"/trips",json={"day":day,"start_odo":start,"end_odo":end,"category":"mesto"})

    def period(self,path,month=1,year=2024):
        return self.assert_status(self.client.get(path+"/records",params={"year":year,"month":month}))

    def test_trips_and_fuel_recompute(self):
        path = self.add_vehicle("LEDGER")
        self.assert_status(self.trip(path,90),422)
        self.assert_status(self.trip(path,150,99),422)
        first = self.assert_status(self.trip(path,150,100))["id"]
        second = self.assert_status(self.trip(path,200,150,"2024-02-01"))["id"]
        purchase = {"day":"2024-01-15","odo":150,"liters":"44","unit_price":"1.80","vat":"20"}  # 20 l − 4 l + 44 l = plná nádrž
        fuel = self.assert_status(self.client.post(path+"/fuel",json=purchase))["id"]
        self.assert_status(self.client.post(path+"/fuel",json=purchase),409)
        january = self.period(path)
        february = self.period(path,2)
        self.assertEqual(january["distance"],50)
        self.assertEqual(D(january["calculated"]),D("4"))
        self.assertEqual(D(january["purchase_net"]),D("66"))
        self.assertEqual(D(january["closing_liters"]),D("60"))
        self.assertEqual(D(february["opening_liters"]),D("60"))
        self.assertEqual(D(february["closing_liters"]),D("56"))
        self.assert_status(self.client.put(path+f"/trips/{first}",json={
            "day":"2024-01-15","start_odo":100,"end_odo":160,"category":"mesto"}))
        self.assertEqual(self.period(path,2)["rows"][0]["start_odo"],160)
        self.assert_status(self.client.put(path+f"/fuel/{fuel}",json={**purchase,"odo":160,"liters":11}))
        self.assert_status(self.client.delete(path+f"/fuel/{fuel}"))
        self.assert_status(self.client.delete(path+f"/trips/{second}"))
        self.assertEqual(self.period(path,2)["distance"],0)

    def test_full_tank_rates_between_refuels(self):
        path = self.add_vehicle("FULL")   # nádrž 60 l, na začiatku 20 l, norma mesto 8 / mimo 6
        fuel = lambda day, odo, liters: self.assert_status(self.client.post(path+"/fuel",json={
            "day":day,"odo":odo,"liters":liters,"unit_price":"1.50","vat":"20"}))
        fuel("2024-01-05",100,"40")
        self.assert_status(self.trip(path,200,100,"2024-01-10"))
        self.assert_status(self.client.post(path+"/trips",json={"day":"2024-01-11","end_odo":300,"category":"mimo mesto"}))
        fuel("2024-01-12",300,"14")
        self.assert_status(self.client.post(path+"/trips",json={"day":"2024-01-13","end_odo":400,"category":"mimo mesto"}))
        rows = self.period(path)["rows"]
        self.assertEqual([D(r["rate"]) for r in rows if r["type"]=="trip"], [D(8),D(6),D(6)])   # 14 l rozdelené ako normy 8 : 6
        self.assertEqual([round(D(r["end_liters"]),2) for r in rows], [D(60),D(52),D(46),D(60),D(54)])
        self.assertEqual([r["per100_estimate"] for r in rows if r["type"]=="trip"], [False,False,True])
        self.assertEqual([D(r["per100"]) for r in rows[1:4]], [D(8),D(6),D(7)])   # jazdy svoju sadzbu, tankovanie priemer úseku
        self.assertEqual(rows[3]["warnings"], [])
        fuel("2024-01-20",400,"12")   # 12 l na 100 km pri norme 6 = chýbajú jazdy
        rows = self.period(path)["rows"]
        self.assertEqual(D(rows[-1]["per100"]), D(12))
        self.assertIn("nad normou", rows[-1]["warnings"][0])
        self.assertEqual(round(D(rows[-1]["end_liters"]),2), D(60))
        self.assert_status(self.client.post(path+"/close",params={"month":"2024-01-01"}))   # uzavretý mesiac drží sadzby
        self.assertEqual([D(r["rate"]) for r in self.period(path)["rows"] if r["type"]=="trip"], [D(8),D(6),D(12)])

    def test_refuel_during_trip_splits_it(self):
        path = self.add_vehicle("SPLIT")   # nádrž 60 l, začiatok 20 l
        trip = lambda **extra: self.client.post(path+"/trips",json={"day":"2024-01-10","end_odo":400,"category":"mimo mesto",
            "origin":"Žilina","destination":"BA",**extra})   # noqa: E731
        self.assertEqual(trip(refuel={"odo":450,"liters":"30","gross":"45"}).status_code,422)   # mimo jazdy
        self.assert_status(trip(refuel={"odo":220,"liters":"50","gross":"75","station":"OMV/BA"}))
        rows = self.period(path)["rows"]
        self.assertEqual([(r["type"],r["start_odo"] if r["type"]=="trip" else r["odo"],r["end_odo"]) for r in rows],
                         [("trip",100,220),("fuel",220,220),("trip",220,400)])
        self.assertEqual((rows[2]["origin"],rows[2]["destination"]),("BA","Žilina"))
        self.assertEqual(round(D(rows[1]["end_liters"]),2),D(60))   # po tankovaní plná
        self.assertEqual(rows[1]["window_km"],120)                    # cesta späť patrí do ďalšieho úseku
        fuel = self.assert_status(self.client.post(path+"/fuel",json={"day":"2024-01-12","liters":"40","gross":"60","vat":"20"}))
        self.assert_status(self.client.post(path+"/trips",json={"day":"2024-01-12","end_odo":700,"category":"mimo mesto",
            "refuel":{"odo":550,"fuel_id":fuel["id"]}}))   # tankovanie z faktúry dostane tachometer
        rows = self.period(path)["rows"]
        self.assertEqual([(r["type"],r["end_odo"]) for r in rows[3:]],[("trip",550),("fuel",550),("trip",700)])

    def test_closing_permissions_and_snapshots(self):
        path = self.add_vehicle("CLOSE")
        identifier = int(path.rsplit("/",1)[1])
        self.assert_status(self.trip(path,120))
        other_path = self.add_vehicle("PRIVATE")
        with member("employee",identifier) as regular, TestClient(app) as anonymous:
            self.assertEqual(anonymous.get(path+"/records",params={"year":2024,"month":1}).status_code,401)
            self.assertEqual(regular.get(other_path+"/reports",params={"year":2024}).status_code,404)
            self.assertEqual(regular.post(path+"/close",params={"month":"2024-02-01"}).status_code,403)
            self.assert_status(self.client.post(path+"/close",params={"month":"2024-02-01"}))
            self.assertTrue(self.period(path)["closed"])
            self.assertTrue(self.period(path,2)["closed"])
            self.assertEqual(regular.post(path+"/trips",json={"day":"2024-01-20","end_odo":130,"category":"mesto"}).status_code,409)
            self.assertEqual(regular.post(path+"/reopen",params={"month":"2024-01-01"}).status_code,403)
            self.assert_status(self.client.post(path+"/reopen",params={"month":"2024-02-01"}))
            self.assertTrue(self.period(path)["closed"])
            self.assertFalse(self.period(path,2)["closed"])
            self.assert_status(self.client.post(path+"/close",params={"month":"2024-02-01"}))
            self.assert_status(self.client.post(path+"/reopen",params={"month":"2024-01-01"}))  # otvorí aj február
            self.assertFalse(self.period(path)["closed"])
            self.assertFalse(self.period(path,2)["closed"])
            self.assert_status(self.client.post(path+"/reopen",params={"month":"2024-01-01"}),409)
            self.assert_status(self.client.post(path+"/close",params={"month":"2024-01-01"}))

    def test_export_and_formula_injection(self):
        path = self.add_vehicle("EXPORT")
        self.assert_status(self.client.post(path+"/trips",json={
            "day":"2024-01-15","end_odo":120,"category":"mimo mesto","destination":"=1+1"}))
        for month in (1,None):
            for extension in ("pdf","xlsx"):
                query = {"year":2024,"format":extension}
                if month:
                    query["month"] = month
                response = self.client.get(path+"/export",params=query)
                self.assertEqual(response.status_code,200)
                if extension == "pdf":
                    self.assertTrue(response.content.startswith(b"%PDF"))
                else:
                    workbook = load_workbook(io.BytesIO(self.client.get(path+"/export",params={**query,"kind":"trips"}).content),read_only=True)
                    self.assertEqual(workbook["Jazdy"]["C4"].value,"=1+1")
                    self.assertEqual(workbook["Jazdy"]["C4"].data_type,"s")
                    workbook.close()
        # dátum pri podpise: zvolený, prázdny (vypíše sa ručne), neplatný
        def signed_dates(value):
            response = self.client.get(path+"/export",params={"year":2024,"month":1,"format":"xlsx","signed":value})
            self.assertEqual(response.status_code,200)
            workbook = load_workbook(io.BytesIO(response.content),read_only=True)
            found = [cell.value.date() for sheet in workbook.worksheets for row in sheet.iter_rows() for cell in row
                     if hasattr(cell.value,"date") and cell.value.year >= 2025]
            workbook.close()
            return found
        self.assertIn(date(2025,2,3),signed_dates("2025-02-03"))
        self.assertEqual(signed_dates(""),[])
        self.assertEqual(self.client.get(path+"/export",params={"year":2024,"month":1,"format":"pdf","signed":"3.2.2025"}).status_code,422)
        self.assertTrue(self.client.get(path+"/export",params={"year":2024,"month":1,"format":"pdf","signed":""}).content.startswith(b"%PDF"))

    def test_import_original_and_compare_excel(self):
        source = os.environ.get("ORIGINAL_XLSM")
        if not source:
            self.skipTest("Set ORIGINAL_XLSM to the original workbook to verify historical results.")
        data = Path(source).read_bytes()
        file = {"file":("vzor_cesr.xlsm",data)}
        self.assert_status(self.client.post("/api/import",files={"file":("bad.xlsm",b"invalid")}),422)
        preview = self.assert_status(self.client.post("/api/import",files=file))
        self.assertEqual((len(preview["trips"]),len(preview["purchases"]),len(preview["destinations"])),(124,38,59))
        self.assertTrue(any("riadok 269" in warning for warning in preview["warnings"]))
        params = {"apply":True,"expected_digest":preview["digest"]}
        result = self.assert_status(self.client.post("/api/import",params=params,files=file))
        self.assert_status(self.client.post("/api/import",params=params,files=file),409)
        path = f"/api/vehicles/{result['vehicle_id']}"
        original = load_workbook(io.BytesIO(data),read_only=True,data_only=True)
        self.addCleanup(original.close)
        september = self.period(path,9,2026)
        monthly = original["mesačný výkaz"]
        for field,cell in {"distance":"E13","city_km":"I13","purchased":"G21","gross":"K39",
                           "consumption":"G22","opening_liters":"G19","closing_liters":"G20"}.items():
            self.assertAlmostEqual(float(september[field]),float(monthly[cell].value),places=2)
        reports = self.assert_status(self.client.get(path+"/reports",params={"year":2026}))
        annual = original["ročný výkaz"]
        self.assertEqual(sum(r["distance"] for r in reports),annual["E13"].value-1)
        self.assertAlmostEqual(sum(float(r["gross"]) for r in reports),annual["K21"].value,places=2)
        self.assertAlmostEqual(sum(float(r["purchased"]) for r in reports),annual["G21"].value,places=2)
        rows = list(original["cesty"].iter_rows(min_row=2,max_row=268,max_col=22,values_only=True))
        for index in (2,4,7,8):
            selected = [row for row in rows if isinstance(row[21], date) and row[21].month == index]
            self.assertEqual(reports[index-1]["distance"],sum(row[6] for row in selected))
            self.assertAlmostEqual(float(reports[index-1]["closing_liters"]),selected[-1][18],places=2)

    def test_monthly_draft_review_anchors_and_idempotency(self):
        path = self.add_vehicle("MONTHLY")
        for day, odo in ((10,180),(20,250)):
            self.assert_status(self.client.post(path+"/fuel",json={
                "day":f"2024-01-{day}","odo":odo,"liters":5,"gross":9,"vat":20}))
        body = {"month":"2024-01-01","start_odo":100,"end_odo":300,
                "routes":[{"destination":"Klient", "count":4,"approximate_km":50}]}
        preview = self.assert_status(self.client.post(path+"/monthly-drafts",json=body))
        self.assertEqual(sum(row['distance'] for row in preview['rows']),200)
        self.assertEqual(self.period(path)['trip_count'],0)
        self.assertEqual(len(self.period(path)['rows']),2)
        reviewed = {"rows":preview['rows'],"reviewed":True}
        invalid = {**reviewed,"rows":[{**row,"day":"2024-01-31"} for row in preview['rows']]}
        self.assert_status(self.client.post(path+f"/monthly-drafts/{preview['draft_id']}/approve",json=invalid),409)
        self.assertEqual(self.period(path)['trip_count'],0)
        result = self.assert_status(self.client.post(path+f"/monthly-drafts/{preview['draft_id']}/approve",json=reviewed))
        again = self.assert_status(self.client.post(path+f"/monthly-drafts/{preview['draft_id']}/approve",json=reviewed))
        self.assertEqual(result,again)
        report = self.period(path)
        self.assertEqual(report['trip_count'],4)
        self.assertEqual(report['estimated_count'],4)
        self.assertEqual(report['distance'],200)
        self.assertTrue(all(row['source']=='Mesačný odhad' for row in report['rows'] if row['type']=='trip'))
        self.assert_status(self.client.post(path+"/monthly-drafts",json=body),409)
        export = self.client.get(path+'/export',params={'year':2024,'month':1,'format':'xlsx','kind':'trips'})
        workbook = load_workbook(io.BytesIO(export.content),read_only=True)
        sheet=workbook['Jazdy']
        headers=[cell.value for cell in sheet[3]]
        self.assertTrue(str(sheet.cell(4,headers.index('Pôvod záznamu')+1).value).startswith('Mesačný odhad'))
        workbook.close()

    def test_monthly_draft_stale_permissions_and_catalogue(self):
        path = self.add_vehicle('STALE')
        vehicle_id = int(path.rsplit('/',1)[1])
        self.assert_status(self.client.post(path+'/destinations',json={'name':'Košice','distance':50}))
        body = {'month':'2024-01-01','start_odo':100,'end_odo':200,
                'routes':[{'destination':'Košice','count':2}]}
        preview = self.assert_status(self.client.post(path+'/monthly-drafts',json=body))
        self.assertEqual(len(preview['rows']),2)
        self.assertTrue(all(row['approximate_km']==100 for row in preview['rows']))
        with member('draft-user',vehicle_id) as other:
            self.assertEqual(other.post(path+f"/monthly-drafts/{preview['draft_id']}/approve",json={
                'reviewed':True,'rows':preview['rows']}).status_code,404)
            self.assertEqual(other.post('/api/demo').status_code,403)
        self.assert_status(self.client.post(path+'/fuel',json={'day':'2024-01-31','odo':200,'liters':5,'gross':8,'vat':20}))
        self.assert_status(self.client.post(path+f"/monthly-drafts/{preview['draft_id']}/approve",json={
            'reviewed':True,'rows':preview['rows']}),409)
        self.assertEqual(self.period(path)['trip_count'],0)
        unknown={**body,'routes':[{'destination':'Neznámy cieľ'}]}
        self.assert_status(self.client.post(path+'/monthly-drafts',json=unknown),409)
        wrong={**body,'start_odo':110}
        self.assert_status(self.client.post(path+'/monthly-drafts',json=wrong),409)
        self.assert_status(self.client.post(path+'/close',params={'month':'2024-01-01'}))
        self.assert_status(self.client.post(path+'/monthly-drafts',json=body),409)

    def test_demo_can_generate_complete_month(self):
        first = self.assert_status(self.client.post('/api/demo'))
        second = self.assert_status(self.client.post('/api/demo'))
        self.assertEqual(first['vehicle_id'],second['vehicle_id'])
        path=f"/api/vehicles/{first['vehicle_id']}"
        month=f"{first['year']}-{first['month']:02}-01"
        body={'month':month,'start_odo':first['start_odo'],'end_odo':first['end_odo'],
              'routes':[{'destination':'Košice','count':6},{'destination':'Prešov','count':3},
                        {'destination':'Poprad','count':4},{'destination':'Mesto','count':3,'category':'mesto'}]}
        preview=self.assert_status(self.client.post(path+'/monthly-drafts',json=body))
        self.assertEqual(sum(row['distance'] for row in preview['rows']),1040)
        self.assertEqual(len(preview['rows']),16)
        self.assertEqual(preview['rows'],sorted(preview['rows'],key=lambda r:(r['day'],r['end_odo'])))
        self.assert_status(self.client.post(path+f"/monthly-drafts/{preview['draft_id']}/approve",json={
            'rows':preview['rows'],'reviewed':True}))
        report=self.period(path,first['month'],first['year'])
        self.assertEqual(report['distance'],1040)
        self.assertFalse([warning for row in report['rows'] for warning in row['warnings'] if 'Tachometer' in warning])

    def test_delete_vehicle_with_all_data(self):
        from sqlalchemy import func, select
        from app.db import Audit, Closing, Destination, Fuel, MonthlyDraft, Trip, Vehicle
        path = self.add_vehicle("DELETE")
        identifier = int(path.rsplit("/",1)[1])
        keep = self.add_vehicle("KEEP")
        self.assert_status(self.trip(keep,130))
        self.assert_status(self.client.post(path+"/destinations",json={"name":"Košice","distance":50}))
        self.assert_status(self.client.post(path+"/fuel",json={"day":"2024-01-10","odo":180,"liters":5,"gross":9,"vat":20}))
        body = {"month":"2024-01-01","start_odo":100,"end_odo":300,"routes":[{"destination":"Klient","count":2,"approximate_km":100}]}
        preview = self.assert_status(self.client.post(path+"/monthly-drafts",json=body))
        self.assert_status(self.client.post(path+f"/monthly-drafts/{preview['draft_id']}/approve",json={"rows":preview["rows"],"reviewed":True}))
        self.assert_status(self.client.post(path+"/close",params={"month":"2024-01-01"}))
        usage = self.assert_status(self.client.get(path+"/usage"))
        self.assertEqual((usage["trips"],usage["fuel"],usage["destinations"],usage["drafts"]),(2,1,1,1))
        self.assertGreaterEqual(usage["closings"],1)
        with member("deleter",identifier) as regular:
            self.assertEqual(regular.request("DELETE",path,json={"registration":"TEST-DELETE"}).status_code,403)
        self.assert_status(self.client.request("DELETE",path,json={"registration":"TEST-ZLE"}),422)
        result = self.assert_status(self.client.request("DELETE",path,json={"registration":"test-delete"}))
        self.assertEqual(result["counts"]["trips"],2)
        self.assertEqual(self.client.get(path+"/reports",params={"year":2024}).status_code,404)
        with Session() as db:
            for model in (Trip,Fuel,Destination,Closing,MonthlyDraft):
                self.assertEqual(db.scalar(select(func.count()).select_from(model).where(model.vehicle_id == identifier)),0)
            self.assertIsNone(db.get(Vehicle,identifier))
            self.assertEqual(db.scalar(select(func.count()).select_from(Audit).where(Audit.vehicle_id == identifier)),0)
            self.assertTrue(db.scalar(select(Audit).where(Audit.action == "Vozidlo zmazané")))
        self.assertEqual(self.period(keep)["distance"],30)
        # rovnaké EČV možno po zmazaní znova pridať
        self.add_vehicle("DELETE")

    def test_year_overview(self):
        first, second = self.add_vehicle("OV1"), self.add_vehicle("OV2")
        self.assert_status(self.trip(first,150,100))
        self.assert_status(self.client.post(first+"/fuel",json={"day":"2024-01-20","liters":"30","unit_price":"1.50","vat":"20"}))
        self.assert_status(self.trip(first,250,150,"2024-02-10"))
        self.assert_status(self.trip(second,400,100,"2024-03-05"))
        self.assert_status(self.client.post(first+"/close",params={"month":"2024-01-01"}))   # uzavretý mesiac = snímka
        data = self.assert_status(self.client.get("/api/overview",params={"year":2024}))
        ids = [v["id"] for v in self.assert_status(self.client.get("/api/vehicles"))]
        self.assertEqual([v["id"] for v in data["vehicles"]],ids)                          # správca vidí všetky
        row = next(v for v in data["vehicles"] if v["id"] == int(first.rsplit("/",1)[1]))
        months = self.assert_status(self.client.get(first+"/reports",params={"year":2024}))
        for key in ("distance","gross","purchased","consumption","normative","trip_count","estimated_count"):
            self.assertEqual(D(str(row[key])),sum(D(str(m[key])) for m in months),key)
        self.assertEqual((row["distance"],row["refuels"]),(150,1))
        self.assertEqual(D(str(row["average"])),(sum(D(str(m["consumption"])) for m in months)*100/150).quantize(D("0.01")))
        self.assertEqual(D(str(row["norm"])),(sum(D(str(m["normative"])) for m in months)*100/150).quantize(D("0.01")))
        self.assertEqual(row["warnings"],sum(len(r["warnings"]) for m in months for r in m["rows"]))
        total = data["total"]
        self.assertEqual(total["distance"],sum(v["distance"] for v in data["vehicles"]))
        self.assertEqual(D(str(total["per_km"])),(sum(D(str(v["gross"])) for v in data["vehicles"])/total["distance"]).quantize(D("0.001")))
        alone = self.assert_status(member("prehlad",row["id"]).get("/api/overview",params={"year":2024}))
        self.assertEqual([v["id"] for v in alone["vehicles"]],[row["id"]])               # bežný používateľ iba svoje
        self.assertEqual(alone["total"]["distance"],150)
        self.assertEqual(self.assert_status(self.client.get("/api/overview",params={"year":2030}))["total"]["average"],"0")


INVOICE = """Zákaznícke číslo SK10018565 KBM, S.R.O. Súhrnná faktúra
Dátum faktúry 31.01.2024 ŽITNÁ 13
Číslo faktúry E0900000001 010 01 ŽILINA Faktúru vystavil
Číslo inkasa 1 SK FleetCor Slovakia s.r.o.
Prehľad produktov Množstvo Popis Čiastka Sadzba DPH Čiastka
Nafta 70,00 SK základná 91,06 23,00 20,94 112,00
Natural 95 10,00 SK základná 12,20 23,00 2,80 15,00
AdBlue 5,00 SK základná 4,07 23,00 0,93 5,00
Celkom 24,67 132,00
Číslo karty Meno vodiča ŠPZ
7002337219961501714 TEST-FC1
Stav km Dátum Čas Číslo Miesto čerpania Mesto Sieť Produkt Množstvo Zľava Jednotková Čiastka Sadzba DPH Čiastka
0 15.01.2024 08:33 981897 8276 Zilina Hri Žilina Shell Sk Nafta 40,00 -0,02 1,593 52,03 23,00 11,97 64,00
0 20.01.2024 09:16 908249 8276 Zilina Hri Žilina Shell Sk Natural 95 10,00 -0,02 1,600 12,20 23,00 2,80 15,00
0 21.01.2024 09:20 908250 8276 Zilina Hri Žilina Shell Sk AdBlue 5,00 0,00 0,813 4,07 23,00 0,93 5,00
Karta celkom 68,30 15,70 84,00
Číslo karty Meno vodiča ŠPZ
7002337219961538856 ING. JOZEF MILO AB484EM
Stav km Dátum Čas Číslo Miesto čerpania Mesto Sieť Produkt Množstvo Zľava Jednotková Čiastka Sadzba DPH Čiastka
0 19.01.2024 11:56 988759 8269 Zilina Vys Žilina Shell Sk Nafta 30,00 -0,02 1,495 39,03 23,00 8,97 48,00
Karta celkom 39,03 8,97 48,00
Celkom za všetky karty 107,33 24,67 132,00""".splitlines()


class PerRefuelTests(unittest.TestCase):
    def test_average_from_refuel_to_refuel(self):
        from app.ledger import per_refuel
        trip = lambda km, liters: {"type": "trip", "distance": km, "consumed": Decimal(liters), "rate": Decimal(liters * 100 / km)}
        fuel = lambda: {"type": "fuel"}
        rows = [trip(100, 7), trip(100, 9), fuel(), trip(50, 3)]
        per_refuel(rows)
        self.assertEqual([r["per100"] for r in rows], [Decimal("7.00"), Decimal("9.00"), Decimal("8.00"), Decimal("6.00")])
        self.assertEqual([r["per100_estimate"] for r in rows], [False, False, False, True])
        self.assertEqual(rows[2]["window_km"], 200)


class FuelInvoiceParseTests(unittest.TestCase):
    def test_card_continues_on_next_page(self):
        from app import fuel_invoice
        head = ["Číslo karty Meno vodiča ŠPZ", "7002337219961501854 ZA649JX",
                "Stav km Dátum Čas Číslo Miesto čerpania Mesto Sieť Produkt Množstvo Zľava Jednotková Čiastka Sadzba DPH Čiastka"]
        lines = [line for line in INVOICE if not line.startswith("Celkom za všetky karty")] + head + [
            "0 18.09.2026 17:24 077596 Zilina Omv Slovensk Natural 95 35,41 0,00 1,511 53,52 23,00 12,31 65,83",
            "Strana 4 / 4"] + head + ["Karta celkom 53,52 12,31 65,83", "Celkom za všetky karty 160,85 36,98 197,83"]
        original = fuel_invoice.lines_of
        fuel_invoice.lines_of = lambda content: lines
        self.addCleanup(setattr, fuel_invoice, "lines_of", original)
        parsed = fuel_invoice.parse(b"%PDF")
        card = parsed["cards"][-1]
        self.assertEqual((card["plate"], len(card["rows"]), card["total"]), ("ZA649JX", 1, Decimal("65.83")))

    def test_two_invoices_with_foreign_currency(self):
        from app import fuel_invoice
        lines = ["Dátum faktúry 30.11.2026 ŽITNÁ 13", "Číslo faktúry E13085109 010 01 ŽILINA", "FleetCor UK International Management Ltd.",
                 "Číslo karty Meno vodiča ŠPZ", "7002337219961501748 ZA077JB",
                 "Stav km Dátum Čas Číslo Miesto čerpania Mesto Sieť Produkt Množstvo Jednotková Čiastka Sadzba DPH Čiastka Výmenný Čiastka",
                 "Stav km Datum Čas Číslo Místo čerpání Město Síť Produkt Množství Jednotková Částka Sazba DPH Částka Měnový Částka",
                 "0 15.11.2026 14:51 471313 8095 Praha-rozt Shell Int Cz Natural 95 71,95 33,471 2.408,25 21,00 505,73 2.913,98 0,040943 119,31",
                 "Karta celkom 505,73 2.913,98 119,31", "Celkom za všetky karty 505,73 2.913,98 119,31"] + INVOICE
        original = fuel_invoice.lines_of
        fuel_invoice.lines_of = lambda content: lines
        self.addCleanup(setattr, fuel_invoice, "lines_of", original)
        parsed = fuel_invoice.parse(b"%PDF")
        row = parsed["cards"][0]["rows"][0]
        self.assertEqual((row["liters"], row["gross"], row["vat"], row["rate"]), (Decimal("71.95"), Decimal("119.31"), Decimal("20.71"), Decimal("21.00")))
        self.assertEqual(parsed["number"], "E13085109 + E0900000001")
        self.assertEqual(fuel_invoice.note(parsed, row), "FleetCor E13085109, poukážka 471313")
        self.assertEqual(fuel_invoice.note(parsed, parsed["cards"][-1]["rows"][0])[:20], "FleetCor E0900000001")


class FuelInvoiceTests(unittest.TestCase):
    """Súhrnná faktúra FleetCor: rozdelenie podľa ŠPZ, dôvody preskočenia, žiadny dvojitý zápis."""
    setUpClass = LogbookTests.setUpClass
    setUp = LogbookTests.setUp
    assert_status = LogbookTests.assert_status
    period = LogbookTests.period

    def test_fuel_invoice_import(self):
        from app import fuel_invoice
        original = fuel_invoice.lines_of
        fuel_invoice.lines_of = lambda content: INVOICE
        self.addCleanup(setattr, fuel_invoice, "lines_of", original)
        vehicle = self.assert_status(self.client.post("/api/vehicles",json={**VEHICLE,"registration":"TEST FC1","fuel_type":"Nafta"}))
        path = f"/api/vehicles/{vehicle['id']}"
        # tankovanie 15. 1. už bolo zadané z bločku
        self.assert_status(self.client.post(path+"/fuel",json={"day":"2024-01-15","liters":40,"gross":64,"vat":23}))
        pdf = {"file":("faktura.pdf",b"%PDF-1.4 test","application/pdf")}
        self.assert_status(member("vodic",vehicle["id"]).post("/api/fuel-invoices",files=pdf),403)
        preview = self.assert_status(self.client.post("/api/fuel-invoices",files=pdf))
        self.assertEqual((preview["number"],preview["write"],preview["skip"]),("E0900000001",1,3))
        rows = {r["voucher"]:r for c in preview["cards"] for r in c["rows"]}
        self.assertIn("už v knihe",rows["981897"]["reason"])
        self.assertTrue(rows["908249"]["write"])
        self.assertIn("Natural 95",rows["908249"]["warnings"][0])          # benzín do naftového auta
        self.assertIn("Nie je to palivo",rows["908250"]["reason"])
        self.assertEqual(rows["988759"]["reason"],"Vozidlo AB484EM nie je v Knihe jázd.")
        self.assertEqual(preview["cards"][0]["vehicle"]["id"],vehicle["id"])   # „TEST FC1“ = „TEST-FC1“
        self.assert_status(self.client.post("/api/fuel-invoices",files=pdf,params={"apply":True,"expected_digest":"x"}),409)
        result = self.assert_status(self.client.post("/api/fuel-invoices",files=pdf,params={"apply":True,"expected_digest":preview["digest"]}))
        self.assertEqual((result["written"],result["vehicles"],len(result["skipped"])),(1,1,3))
        fuels = [r for r in self.period(path)["rows"] if r["type"] == "fuel"]
        self.assertEqual(len(fuels),2)
        added = next(r for r in fuels if r["day"] == "2024-01-20")
        self.assertEqual((D(str(added["purchased"])),added["note"]),(D(10),"FleetCor E0900000001, poukážka 908249"))
        again = self.assert_status(self.client.post("/api/fuel-invoices",files=pdf))
        self.assertTrue(again["already"]) ; self.assertEqual(again["write"],0)
        self.assert_status(self.client.post("/api/fuel-invoices",files=pdf,params={"apply":True,"expected_digest":preview["digest"]}),409)
        # nesediaci súčet = faktúra sa odmietne
        fuel_invoice.lines_of = lambda content: [l.replace("Karta celkom 39,03 8,97 48,00","Karta celkom 39,03 8,97 49,00") for l in INVOICE]
        self.assertIn("nesedí",self.assert_status(self.client.post("/api/fuel-invoices",files=pdf),422)["detail"])
        self.assert_status(self.client.post("/api/fuel-invoices",files={"file":("x.pdf",b"nie pdf","application/pdf")}),422)
