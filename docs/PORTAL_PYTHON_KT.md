# KT — "Python logic for this portal"

How a portal's own Python code works, where it runs, how to write it, test it and ship it.
Read `docs/KT.md` first for the overall system; this document covers only the per-portal Python.

---

## 1. What it is and when to use it

Every portal has a built-in **load strategy** (replace period, truncate & load, append, update-or-add,
replace-by-value) that decides how a clean file is applied to its table. That covers most portals with
no code.

A **portal Python file** is for everything the built-in logic can't express:

| You need to… | Use |
|---|---|
| Read a file the app can't read (multi-sheet `.xlsb`, odd layouts) | `read_file` |
| Clean values, apply a business rule, drop/merge rows, reject a bad file with a clear message | `prepare` |
| Apply the file to the table with your own SQL instead of the strategy | `before_insert` |

Examples in this repo: the two COGS portals use `read_file`. The other five portals have no file.

## 2. Where the code lives

```
backend/portals/<portal-id>.py
```

- The file name must equal the **portal id** exactly (lowercase letters, digits, `-`, `_`; max 63 chars).
  Portal `cogs-master-upload` → `backend/portals/cogs-master-upload.py`.
- A file whose name starts with `_` (like `_example_hooks.py`) is never loaded for a real portal.
- The Admin console shows the expected path under **"Python logic for this portal"** on each portal,
  with a "Python hook" badge when the file exists.
- **Code is never entered in the browser.** It ships through git, is reviewed like any code, and
  nothing a user or a stolen admin login can submit is ever executed. Keep it that way.
- Shared helper modules go next to `app.py` in `backend/` (like `cogs_workbook.py`) and are imported
  by name, e.g. `import cogs_workbook`.

## 3. Where it runs in an upload

```
User picks a file
   │
   ▼  POST /upload/start
 [access check]  →  [read_file hook?] ──yes──► DataFrame from your code
   │                      │ no
   │                      ▼
   │              built-in reader (.xlsx / .csv; headers upper-cased,
   │              anything but A–Z 0–9 _ becomes "_")
   ▼
 [prepare hook]   ← your clean-up / business rules / rejections
   ▼
 built-in validation: required columns, dates, numbers, period rule, brand permissions,
 key checks (blank/duplicate keys for upsert)
   ▼
 "ready to confirm" screen (the file now waits in memory, 30 min)
   │
   ▼  user confirms → POST /upload/commit → background job
 stage rows → verify count → ONE transaction:
      [before_insert hook?] ──yes──► your SQL   (REPLACES the strategy's delete/truncate)
                              no ──► strategy's delete / truncate
      INSERT … SELECT from staging → delete staged rows → COMMIT
```

Key points:
- `read_file` and `prepare` run during **validation** (nothing in Fabric has been touched). A problem
  there rejects the file with your message and costs nothing.
- `before_insert` runs at **commit**, inside the swap transaction when the portal uses a staging table.
- If a portal has `before_insert`, the strategy's own delete/truncate is **skipped entirely**; your SQL is
  responsible for whatever must be removed before the new rows go in.

## 4. The three functions

All optional. Define only the ones you need.

### 4.1 `read_file(file_storage, ctx)` → DataFrame
- `file_storage` is the uploaded file (a Werkzeug `FileStorage`: `.filename`, `.stream`, `.read()`,
  `.save(path)`).
- Return a **DataFrame whose column names are already UPPER_CASE** and match the portal's configured
  column keys (the built-in reader is bypassed, so header cleanup is yours to do).
- `ctx` here has: `portal_id`, `config`, `email`, `filename`.
- Raise `ValueError("message for the user")` to reject the file — the message is shown as-is.
- Remember file reading happens inside a web request: heavy reads (the COGS workbook takes ~2 minutes)
  make the user wait on the upload page. Stream rows, don't load everything twice.

### 4.2 `prepare(df, ctx)` → DataFrame
- `df` is the parsed file (from `read_file` or the built-in reader), headers upper-cased.
- Edit and return it (returning `None` after editing in place also works).
- Raise `ValueError("message")` to reject the whole file.
- Runs **before** the built-in checks, so what you return is what gets validated: it must still have every
  configured column, with dates parseable and numbers numeric (or blank).
- `ctx`: `portal_id`, `config`, `email`, `filename`, `period`, `restrict_values`, `table`.

### 4.3 `before_insert(cursor, ctx)` → int
- `cursor` is an open Fabric cursor. With a staging table it is **inside the swap transaction**, so your
  statements commit or roll back together with the load.
- Return the **number of existing rows you removed** (shown to the user as "N existing rows replaced").
- Use `DELETE`, not `TRUNCATE`, when the portal is staged (TRUNCATE inside a transaction isn't something to
  rely on in Fabric).
- `ctx`: as above, plus `brands` (the values of the restriction column present in the file).
- Never put file values into the SQL string. Pass them as `?` parameters. Table and column names come
  from `ctx["table"]` / config, which are validated on save.

## 5. `ctx` reference

| Key | Available in | Meaning |
|---|---|---|
| `portal_id` | all | The portal's id |
| `config` | all | The saved config (target table, columns, strategy, …) |
| `email` | all | Uploader's address |
| `filename` | all | Uploaded file name |
| `period` | prepare, before_insert | `{key, label, start, end}` from the portal's period rule, or `None` |
| `restrict_values` | prepare, before_insert | The uploader's permitted values for the restriction column; `None` = unrestricted |
| `table` | prepare, before_insert | Target table |
| `brands` | before_insert | Restriction-column values present in the file |

## 6. Worked examples

### 6.1 Existing: COGS portals (`read_file`)
`backend/portals/cogs-master-upload.py` (the Monthly COGS file is identical):

```python
import cogs_workbook

def read_file(file_storage, ctx):
    return cogs_workbook.read_upload(file_storage, ctx)
```

`backend/cogs_workbook.py` does the work: finds the header row on every sheet by name, takes PER_PC
(rebuilding it from Amount ÷ Qty when blank), drops blank/negative rows, reads the month and year from the
file name, and returns `SL, MATERIAL, PER_PC, MONTH, LOAD_RUN_DATE`. The portals then use only the columns
they define (`MATERIAL`, `PER_PC`, and for the monthly one `LOAD_RUN_DATE`).

### 6.2 Business rule + clear rejection (`prepare`)
```python
def prepare(df, ctx):
    df["STORE_CODE"] = df["STORE_CODE"].astype(str).str.strip()

    dupes = df["STORE_CODE"][df["STORE_CODE"].duplicated()].unique()
    if len(dupes):
        raise ValueError(f"Duplicate store code(s) in file: {', '.join(dupes[:5])}")
    return df
```

### 6.3 One row per key (the open COGS question)
```python
def prepare(df, ctx):
    df["PER_PC"] = df["PER_PC"].astype(float)
    # keep one row per MATERIAL: the highest price (change the rule as agreed)
    return df.sort_values("PER_PC").drop_duplicates("MATERIAL", keep="last")
```
(Placing this in a COGS portal's file would also need `read_file`; define both functions in that file.)

### 6.4 Custom delete (`before_insert`)
```python
def before_insert(cursor, ctx):
    cursor.execute(f"DELETE FROM {ctx['table']} WHERE [REGION] = ?", ["NORTH"])
    return max(cursor.rowcount or 0, 0)
```

## 7. Rules and pitfalls

- **Return type matters.** `read_file` must return a DataFrame, `prepare` a DataFrame (or `None`),
  `before_insert` an int.
- **Column names are your contract.** After your code, the DataFrame must contain every key listed under
  "Columns the user's file must contain" in the portal config, in upper-case. Missing → "Missing required
  column(s)".
- **Strings stay strings.** Keep codes like `0123` as text; numeric columns are converted by the app. A
  portal's `numeric` tick means "send as a number", so leave it off for columns that are `varchar` in
  Fabric (e.g. `PER_PC` in the monthly COGS table).
- **Dates:** return real dates or text that matches the portal's `date_format`.
- **Errors:** a `ValueError` is shown to the user as a clean message (HTTP 400). Any other exception is an
  unexpected error: the user sees its raw text (HTTP 500) and the server log gets a traceback headed
  "Upload validate failed". A hook file that fails to import also produces an error like "Portal hook
  file <name> failed to load". Raise `ValueError` for anything a user can fix.
- **No secrets, no network, no side effects** in a hook. It runs inside the web server with the app's
  privileges.
- **Keep SQL parameterised** (`?`), never f-string file values into SQL.
- **One portal, one file.** Two portals that need the same logic import a shared module (as the COGS ones do).
- **Reloading:** a hook is re-read when its file changes on disk, but always restart the service after a
  deploy so the whole app is consistent.
- **Name mismatch = silently no hook.** If the file name doesn't match the portal id exactly, the portal
  just uses its built-in logic. Check the "Python hook" badge in Admin console → Portals.

## 8. Testing a hook before it goes near Fabric

1. **Unit test the function** with a small DataFrame (no server needed):
   ```python
   import sys; sys.path.insert(0, "backend")
   import importlib.util, pandas as pd
   spec = importlib.util.spec_from_file_location("h", "backend/portals/my-portal.py")
   h = importlib.util.module_from_spec(spec); spec.loader.exec_module(h)
   df = pd.DataFrame({"STORE_CODE": [" 1", "1"], "AMOUNT": [1, 2]})
   print(h.prepare(df, {"config": {}}))      # or expect a ValueError
   ```
2. **Run it through the real app against a stand-in warehouse** (a DuckDB database with a fake Fabric
   connection) — create a portal with the same id, upload a file via the Flask test client, and check the
   table. This is how the COGS portals were verified, including with the real 761,812-row workbook.
3. **Real Fabric:** upload a small file (a few hundred rows) to the live portal before the full file.

## 9. Shipping a portal Python file

1. Create the portal in Admin console (the id decides the file name).
2. Write `backend/portals/<portal-id>.py` (and any helper module in `backend/`).
3. Add any new library to `backend/requirements.txt` and install it on the VM:
   `/home/appuser/upload-portal/env/bin/pip install <package>` (the COGS workbook needs `pyxlsb`).
4. Commit and push.
5. On the VM: `cd /home/appuser/upload-portal && git pull && sudo systemctl restart upload-portal-api`.
6. Confirm the "Python hook" badge shows on the portal, then run a small test upload.

## 10. Checklist for a new portal Python file

- [ ] File name equals the portal id; helper imports resolve
- [ ] Only the functions needed are defined; each returns the right type
- [ ] Output has every configured column, upper-case
- [ ] Rejections use `ValueError` with a message a business user can act on
- [ ] SQL (if any) uses `?` parameters and `DELETE`, not `TRUNCATE`
- [ ] Unit-tested, and run once through the stand-in warehouse
- [ ] Dependencies added to `requirements.txt` and installed on the VM
- [ ] Small real upload checked in Fabric before the full file

## 11. Where the code is

| Piece | File |
|---|---|
| Hook discovery, loading, calling | `backend/portal_hooks.py` |
| Where `read_file` / `prepare` are called | `backend/app.py`, `/upload/start` |
| Where `before_insert` is called | `backend/publisher.py` (`swap` and the direct path) |
| Example to copy | `backend/portals/_example_hooks.py` |
| Real example | `backend/portals/cogs-master-upload.py`, `backend/cogs_workbook.py` |
