"""
Regression checks for the upload portal. Runs the real Flask app against an in-memory DuckDB
stand-in for the Fabric warehouse (see harness.py), so it needs no network and touches no real data.

    pip install -r backend/requirements.txt
    python tests/regression.py

It cannot prove real Fabric behaviour — always test a small upload on the real warehouse first.
"""
import io, json, sys, threading, time
from datetime import date, datetime, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from harness import *      # noqa: E402,F401,F403  (WH, A, client, mk, check, ADMIN, publisher, pyodbc)
import openpyxl            # noqa: E402

U1, U2, STRANGER = "u1@arvindfashions.com", "u2@arvindfashions.com", "stranger@arvindfashions.com"
PERIOD = A._period_for_rule({"unit": "month", "cutover_day": 25})
IN = date.fromisoformat(PERIOD["start"]); PREV = IN - timedelta(days=5)


def grant(pid, email, values=()):
    r = client.post(f"/portals/{pid}/access", json={"caller_email": ADMIN, "email": email, "restrict_values": list(values)})
    assert r.status_code == 200, r.get_json()

def up(pid, email, data, name="f.csv"):
    raw = data.encode() if isinstance(data, str) else data
    return client.post("/upload/start", data={"portal_id": pid, "email": email, "file": (io.BytesIO(raw), name)},
                       content_type="multipart/form-data")

def finish(uid, email, timeout=60):
    end = time.time() + timeout
    while time.time() < end:
        j = client.get(f"/upload/status?job_id={uid}&email={email}").get_json()
        if j.get("finished"): return j
        time.sleep(0.02)
    raise TimeoutError

def go(pid, email, data, name="f.csv"):
    r = up(pid, email, data, name); assert r.status_code == 200, r.get_json()
    uid = r.get_json()["upload_id"]
    c = client.post("/upload/commit", json={"upload_id": uid, "email": email}); assert c.status_code == 202, c.get_json()
    return finish(uid, email)

def xlsx(rows, header=("STORE_CODE", "BRAND", "AMOUNT", "BUSINESS_DATE")):
    wb = openpyxl.Workbook(); ws = wb.active; ws.append(list(header))
    for r in rows: ws.append(r)
    b = io.BytesIO(); wb.save(b); return b.getvalue()

COLS = "STORE_CODE VARCHAR, BRAND VARCHAR, AMOUNT DOUBLE, BUSINESS_DATE DATE"
for t in ("T", "D", "A", "TR", "UP", "RK"):
    WH.db.execute(f"CREATE TABLE prd.{t} ({COLS})")
for t in ("T", "TR", "UP", "RK"):
    WH.db.execute(f"CREATE TABLE stg.{t} ({COLS}, UPLOAD_ID VARCHAR, BATCH_NO INTEGER)")
cols = [{"key": "STORE_CODE"}, {"key": "BRAND"}, {"key": "AMOUNT", "numeric": True}, {"key": "BUSINESS_DATE"}]
base = {"columns": cols, "date_column": "BUSINESS_DATE", "date_format": "%Y-%m-%d"}
RP = {"unit": "month", "cutover_day": 25}
mk("tgt-staged", {**base, "target_table": "prd.T", "staging_table": "stg.T", "load_strategy": "replace_period", "restrict_col": "BRAND", "period_rule": RP})
mk("tgt-direct", {**base, "target_table": "prd.D", "load_strategy": "replace_period", "restrict_col": "BRAND", "period_rule": RP})
mk("append-p", {**base, "target_table": "prd.A", "load_strategy": "append"})
mk("trunc-p", {**base, "target_table": "prd.TR", "staging_table": "stg.TR", "load_strategy": "truncate_load"})
mk("trunc-restricted", {**base, "target_table": "prd.TR", "staging_table": "stg.TR", "load_strategy": "truncate_load", "restrict_col": "BRAND"})
mk("upsert-p", {**base, "target_table": "prd.UP", "staging_table": "stg.UP", "load_strategy": "upsert", "key_columns": ["STORE_CODE", "BRAND"]})
mk("rk-p", {**base, "target_table": "prd.RK", "staging_table": "stg.RK", "load_strategy": "replace_keys", "key_columns": ["BUSINESS_DATE"]})
HDR = "STORE_CODE,BRAND,AMOUNT,BUSINESS_DATE\n"
def csv(n, brand="A", day=IN, start=0): return HDR + "".join(f"S{i},{brand},{i}.5,{day.isoformat()}\n" for i in range(start, start + n))
def n(t, w=""): return WH.q(f"SELECT COUNT(*) FROM prd.{t} {w}")[0][0]
def err(r): return (r.get_json() or {}).get("error", "")

print("1. access control")
grant("tgt-staged", U1, ["A"]); grant("append-p", U1); grant("trunc-p", ADMIN)
check("no access row -> cannot upload (portal without restriction column)", up("append-p", STRANGER, csv(2)).status_code in (400, 403))
check("no access row -> cannot upload (restricted portal)", up("tgt-staged", STRANGER, csv(2)).status_code in (400, 403))
check("user with access can upload", up("append-p", U1, csv(2)).status_code == 200)
check("stranger sees no portals", client.get(f"/my-portals?email={STRANGER}").get_json()["portals"] == [])
check("non-admin refused on admin endpoints", client.get(f"/admin/portals?caller_email={U1}").status_code == 403
      and client.get(f"/admin/logs?caller_email={U1}").status_code == 403)

print("2. replace_period")
for pid, t in (("tgt-staged", "T"), ("tgt-direct", "D")):
    WH.db.execute(f"DELETE FROM prd.{t}")
    for r in [("old", "A", 1.0, IN), ("old", "A", 1.0, IN), ("oldB", "B", 5.0, IN), ("prevA", "A", 9.0, PREV)]:
        WH.db.execute(f"INSERT INTO prd.{t} VALUES (?,?,?,?)", list(r))
    j = go(pid, ADMIN, csv(3))
    check(f"{pid}: only brand A in the period replaced", j["state"] == "done" and j["deleted"] == 2 and n(t, "WHERE BRAND='B'") == 1
          and n(t, "WHERE STORE_CODE='prevA'") == 1 and n(t, "WHERE STORE_CODE LIKE 'S%'") == 3, j)
check("rows outside the period rejected", "outside the expected upload period" in err(up("tgt-staged", ADMIN, csv(2, day=date(2020, 1, 5)))))
check("restricted user cannot upload another brand", up("tgt-staged", U1, csv(2, brand="B")).status_code == 400)
check("restricted user can upload own brand", up("tgt-staged", U1, csv(2, brand="A")).status_code == 200)

print("3. BUG: a blank BRAND must never delete other brands' rows")
WH.db.execute("DELETE FROM prd.T")
for b in ("FM", "ARROW", "USPA"): WH.db.execute("INSERT INTO prd.T VALUES (?,?,?,?)", [f"keep-{b}", b, 1.0, IN])
r = up("tgt-staged", ADMIN, HDR + f"S1,,5,{IN}\nS2, ,6,{IN}\n")
check("file with blank BRAND is rejected with a clear message", r.status_code == 400 and "empty BRAND" in err(r), r.get_json())
check("...and the other brands' rows are untouched", n("T") == 3)
check("restricted user cannot slip in blank-BRAND rows", up("tgt-staged", U1, HDR + f"S1,A,5,{IN}\nS2,,6,{IN}\n").status_code == 400)
import load_strategies
class _C:
    rowcount = 0
    def execute(self, *a, **k): raise AssertionError("the delete must not run")
try:
    load_strategies.prepare_target("replace_period", _C(), {"target_table": "prd.T", "date_column": "BUSINESS_DATE", "restrict_col": "BRAND"},
                                   {"start": "2026-01-01", "end": "2026-01-31"}, [])
    check("strategy refuses to delete a period without a brand filter", False)
except ValueError:
    check("strategy refuses to delete a period without a brand filter", True)

print("4. truncate_load / append / upsert / replace_keys")
WH.db.execute("DELETE FROM prd.TR"); WH.db.execute("INSERT INTO prd.TR VALUES ('old','A',1,DATE '2020-01-01')")
j = go("trunc-p", ADMIN, csv(4)); check("truncate replaced everything", j["state"] == "done" and n("TR") == 4 and j["deleted"] == 1, j)
grant("trunc-restricted", U2, ["A"])
r = up("trunc-restricted", U2, csv(2)); check("brand-restricted user blocked from a truncate", r.status_code == 400 and "entire table" in err(r))
go("append-p", ADMIN, csv(3)); go("append-p", ADMIN, csv(3)); check("append twice = 6 new rows", n("A", "WHERE STORE_CODE LIKE 'S%' AND BRAND='A'") >= 6)
go("upsert-p", ADMIN, HDR + f"1,FM,1,{IN}\n1,ARROW,2,{IN}\n"); go("upsert-p", ADMIN, HDR + f"1,FM,9,{IN}\n2,FM,3,{IN}\n")
check("upsert replaces the match, adds the new key, keeps the rest",
      sorted(WH.q("SELECT STORE_CODE, BRAND, AMOUNT FROM prd.UP")) == [("1", "ARROW", 2.0), ("1", "FM", 9.0), ("2", "FM", 3.0)], WH.q("SELECT * FROM prd.UP"))
check("upsert rejects a repeated key", "only once" in err(up("upsert-p", ADMIN, HDR + f"1,FM,1,{IN}\n1,FM,2,{IN}\n")))
go("rk-p", ADMIN, csv(3)); go("rk-p", ADMIN, csv(3))
check("replace_keys: re-upload replaces the date, no doubling", n("RK") == 3)

print("5. file reading")
check("UTF-8 BOM on the first header", up("append-p", ADMIN, "﻿" + csv(1)).status_code == 200)
r = up("append-p", ADMIN, csv(1).replace(",", ";")); check("semicolon CSV -> clear message", r.status_code == 400 and "column" in err(r).lower(), err(r))
r = up("append-p", ADMIN, ("STORE_CODE,BRAND,AMOUNT,BUSINESS_DATE\n1,caf\xe9,1," + str(IN) + "\n").encode("latin-1"))
check("non-UTF-8 CSV -> clear message", r.status_code == 400 and "UTF-8" in err(r), err(r))
check("quoted comma + trailing blank lines", up("append-p", ADMIN, HDR + f'1,"A,B",1,{IN}\n\n\n').get_json()["row_count"] == 1)
check("extra columns ignored", up("append-p", ADMIN, f"STORE_CODE,BRAND,AMOUNT,BUSINESS_DATE,EXTRA\n1,A,1,{IN},z\n").status_code == 200)
check("headers: spaces/case/odd characters", up("append-p", ADMIN, f"Store Code,brand,Amount,Business-Date\n1,A,1,{IN}\n").status_code == 200)
print("   BUG: blank Excel rows must not be loaded")
r = up("append-p", ADMIN, xlsx([["1", "A", 1.0, IN], [None] * 4, [None] * 4, ["2", "A", 2, IN], [None] * 4]), "f.xlsx")
check("blank rows inside/after the data are dropped", r.status_code == 200 and r.get_json()["row_count"] == 2, r.get_json())
print("   BUG: a damaged file gives a clean message")
r = up("append-p", ADMIN, b"not a real xlsx", "f.xlsx")
check("renamed/corrupt .xlsx -> 400 with advice, not a 500", r.status_code == 400 and "Couldn't read" in err(r), (r.status_code, err(r)))
check("zero-byte file refused", up("append-p", ADMIN, b"", "f.csv").status_code == 400)
check("header-only file refused", up("append-p", ADMIN, HDR).status_code == 400)
check("unsupported type refused", up("append-p", ADMIN, "x", "f.pdf").status_code == 400)
check("missing columns named", "Missing required column" in err(up("append-p", ADMIN, "A,B\n1,2\n")))
check("NaN / tiny / blank numbers load as NULL, not a failed insert",
      go("append-p", ADMIN, HDR + f"S1,A,,{IN}\nS2,A,nan,{IN}\nS3,A,1e-320,{IN}\n")["state"] == "done")
go("append-p", ADMIN, xlsx([["S9", "A", 1, IN]]), "special.xlsx")
j = go("append-p", ADMIN, HDR + f"SQ,A,1,{IN}\n"); check("loads cleanly", j["state"] == "done")

print("6. dates")
for label, cell, ok in [("ISO", str(IN), True), ("ISO with a time", f"{IN} 00:00:00", True), ("dd-mm-yyyy", IN.strftime("%d-%m-%Y"), False),
                        ("Excel serial as text", "46113", False)]:
    r = up("append-p", ADMIN, HDR + f"S1,A,5,{cell}\n")
    check(f"date as {label}: {'accepted' if ok else 'rejected'}", (r.status_code == 200) == ok, err(r))
r = up("append-p", ADMIN, HDR + f"S1,A,5,{IN.strftime('%d-%m-%Y')}\n")
check("rejection names the first bad value and the expected format", "'" + IN.strftime("%d-%m-%Y") + "'" in err(r) and "should look like" in err(r), err(r))
check("real Excel date cell accepted", up("append-p", ADMIN, xlsx([["S1", "A", 5, IN]]), "f.xlsx").status_code == 200)

print("7. concurrency, sessions, restart")
gate = threading.Event(); real_pub = publisher.publish
def slow(connect, staged, progress=None, set_state=None):
    gate.wait(10); return real_pub(connect, staged, progress, set_state)
publisher.publish = slow
u1 = up("append-p", ADMIN, csv(2)).get_json()["upload_id"]; client.post("/upload/commit", json={"upload_id": u1, "email": ADMIN})
check("a second upload to a busy portal is refused up front (409)", up("append-p", ADMIN, csv(2)).status_code == 409)
gate.set(); publisher.publish = real_pub; finish(u1, ADMIN)
check("lock released after the job", A._busy_view("append-p") is None)
uid = up("append-p", ADMIN, csv(2)).get_json()["upload_id"]
check("another user cannot commit someone else's upload", client.post("/upload/commit", json={"upload_id": uid, "email": U1}).status_code == 403)
check("unknown upload id -> 404", client.post("/upload/commit", json={"upload_id": "nope", "email": ADMIN}).status_code == 404)
a = client.post("/upload/commit", json={"upload_id": uid, "email": ADMIN}); b = client.post("/upload/commit", json={"upload_id": uid, "email": ADMIN})
check("double-clicking Confirm starts one job", a.status_code == 202 and b.status_code in (404, 409)); finish(uid, ADMIN)
check("job status hidden from other users", client.get(f"/upload/status?job_id={uid}&email={STRANGER}").status_code in (403, 404))
A.get_con().execute("INSERT INTO upload_jobs (id, portal_id, email, filename, mode, state) VALUES ('orph','tgt-staged','a@b.c','f','staged','staging')")
A._sweep_interrupted_jobs(); j = A._get_job("orph")
check("restart marks an interrupted job failed, live untouched", j["state"] == "failed" and j["live_changed"] == "no", j)

print("8. staged publishing faults")
publisher.SWAP_CONFLICT_DELAY_SECONDS = 0.01
MSG = "[42000] Snapshot isolation transaction aborted due to update conflict"
state = {"fail": 0}; real = Cur.execute
def execute(self, sql, params=None):
    if state["fail"] > 0 and sql.startswith("DELETE FROM stg.TR") and "BATCH_NO" not in sql and not self.c.autocommit:
        state["fail"] -= 1; raise pyodbc.ProgrammingError("42000", MSG)
    return real(self, sql, params)
Cur.execute = execute
WH.db.execute("DELETE FROM prd.TR"); WH.db.execute("INSERT INTO prd.TR VALUES ('OLD','A',1,DATE '2020-01-01')")
state["fail"] = 2; j = go("trunc-p", ADMIN, csv(5))
check("two update conflicts are retried, file loaded once", j["state"] == "done" and n("TR") == 5 and n("TR", "WHERE STORE_CODE='OLD'") == 0, j)
WH.db.execute("DELETE FROM prd.TR"); WH.db.execute("INSERT INTO prd.TR VALUES ('OLD','A',1,DATE '2020-01-01')")
state["fail"] = 99; j = go("trunc-p", ADMIN, csv(5))
check("a conflict that never clears fails safely", j["state"] == "failed" and j["live_changed"] == "no" and WH.q("SELECT STORE_CODE FROM prd.TR") == [("OLD",)], j)
Cur.execute = real
check("staging left empty", WH.q("SELECT COUNT(*) FROM stg.TR")[0][0] == 0)
check("batches respect the parameter cap", publisher.batch_rows_for(4) == 500 and publisher.batch_rows_for(40) * 40 <= 2000)

print("9. admin and validation")
def post(cfg, pid="t-new"): return client.post("/admin/portals", json={"caller_email": ADMIN, "id": pid, "name": "n", "config": cfg})
good = {**base, "target_table": "prd.A", "load_strategy": "append"}
check("create portal", post(good).status_code == 201)
check("reserved id, path tricks, SQL in names all refused",
      post(good, "admin").status_code == 400 and post(good, "../x").status_code == 400
      and post({**good, "target_table": "prd.A; DROP TABLE x"}, "t1").status_code == 400
      and post({**good, "columns": [{"key": "A]; DROP--"}]}, "t2").status_code == 400)
check("strategy rules enforced", post({**good, "load_strategy": "replace_period"}, "t3").status_code == 400
      and post({**good, "load_strategy": "upsert"}, "t4").status_code == 400
      and post({**good, "load_strategy": "nuke"}, "t5").status_code == 400)
check("staging table must differ from target", post({**good, "staging_table": "prd.A"}, "t6").status_code == 400)
check("deactivated portal can't be uploaded to", client.put("/admin/portals/t-new", json={"caller_email": ADMIN, "name": "x", "config": good, "is_active": False}).status_code == 200
      and up("t-new", ADMIN, csv(1)).status_code in (400, 404))
check("sample templates download", client.get("/portals/tgt-staged/sample-template?format=csv").status_code == 200
      and client.get("/portals/tgt-staged/sample-template?format=xlsx").data[:2] == b"PK")
check("admin add/remove", client.post("/admin/admins", json={"caller_email": ADMIN, "email": "new@arvindfashions.com"}).status_code in (200, 201)
      and client.delete(f"/admin/admins?caller_email={ADMIN}&email=new@arvindfashions.com").status_code == 200)

import harness as _h
print(f"\n{_h.PASS} passed, {_h.FAIL} failed")
sys.exit(1 if _h.FAIL else 0)
