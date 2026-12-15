"""Shared test harness: the real Flask app against a DuckDB stand-in for the Fabric warehouse."""
import io, math, re, sys, threading, time
sys.path.insert(0, str(__import__("pathlib").Path(__file__).resolve().parents[1] / "backend"))
import duckdb
_orig = duckdb.connect
duckdb.connect = lambda *a, **k: _orig(":memory:")          # the app's own metadata DB
import pyodbc
import app as A
import publisher
publisher.RETRY_DELAY_SECONDS = 0.01
publisher.SWAP_CONFLICT_DELAY_SECONDS = 0.01

PASS = FAIL = 0
def check(name, cond, extra=""):
    global PASS, FAIL
    if cond: PASS += 1; print(f"  ok   {name}")
    else:    FAIL += 1; print(f"  FAIL {name} {extra}")

class Wh:
    def __init__(self):
        self.db = _orig(":memory:"); self.lock = threading.RLock()
        for s in ("prd", "stg"): self.db.execute(f"CREATE SCHEMA {s}")
    def connect(self): return Conn(self)
    def q(self, sql, params=()):
        with self.lock: return self.db.execute(sql, list(params)).fetchall()
class Conn:
    def __init__(self, wh): self.wh, self.autocommit, self.in_tx = wh, True, False
    def cursor(self): return Cur(self)
    def commit(self):
        if self.in_tx: self.wh.db.execute("COMMIT"); self.in_tx = False
    def rollback(self):
        if self.in_tx: self.wh.db.execute("ROLLBACK"); self.in_tx = False
    def close(self): self.rollback()
class Cur:
    rowcount = -1
    def __init__(self, conn): self.c, self.res = conn, None
    def execute(self, sql, params=None):
        params, wh = list(params or []), self.c.wh
        if sql.count("?") != len(params): raise ValueError(f"{sql.count('?')} markers, {len(params)} params")
        if len(params) > 2100: raise pyodbc.ProgrammingError("07002", "too many parameters")
        for p in params:
            if isinstance(p, float) and (math.isnan(p) or math.isinf(p)):
                raise pyodbc.ProgrammingError("42000", "[42000] not a valid instance of data type float (8023)")
        with wh.lock:
            if not self.c.autocommit and not self.c.in_tx: wh.db.execute("BEGIN"); self.c.in_tx = True
            self.res = wh.db.execute(re.sub(r"\[(\w+)\]", r'"\1"', sql), params)
            if sql.lstrip().split()[0].upper() in ("INSERT", "DELETE", "UPDATE"):
                self.rowcount = self.res.fetchone()[0]
    def fetchone(self): return self.res.fetchone()
    def fetchall(self): return self.res.fetchall()

WH = Wh(); A._fab_conn = WH.connect
ADMIN = A.BOOTSTRAP_ADMIN
client = A.app.test_client()

def mk(pid, cfg):
    r = client.post("/admin/portals", json={"caller_email": ADMIN, "id": pid, "name": pid, "config": cfg})
    assert r.status_code == 201, r.get_json()
    client.post(f"/portals/{pid}/access", json={"caller_email": ADMIN, "email": ADMIN, "restrict_values": []})
