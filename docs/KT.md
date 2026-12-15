# Upload Portal — Knowledge Transfer

How the portal works, how to run and change it, and what to do when something goes wrong.
The README has the reference detail (endpoints, Apache/systemd config); this document is the
"how we work with it" guide.

---

## 1. What it is

A web portal where business users upload a monthly file (Excel or CSV) and the data lands in a
Microsoft Fabric Warehouse table — replacing the manual, ticket-driven upload.

Three layers:

| Layer | Who | What |
|---|---|---|
| 1. Upload | Business users | Pick a portal, download the sample template, upload a file, confirm |
| 2. Portal setup | Admins only | Create/edit portals (target table, columns, load rule, optional Python logic) in the Admin console |
| 3. Data | — | Rows land in Fabric tables, via a staging table and one atomic swap |

Live at `https://automationafl.arvindfashions.com/uploadUI`.

## 2. Architecture

```
Browser (React + Vite, Microsoft login via MSAL)
   |  /uploadportal-api/*
Apache reverse proxy  ->  Flask API (gunicorn, 1 worker, 16 threads, port 5003)
                              |                         |
                        DuckDB file                Fabric Warehouse
                     data/app.duckdb               (pyodbc, ODBC Driver 18)
                  (metadata only, see below)
```

- **DuckDB holds only metadata:** admins, portals and their config, who may use which portal, the
  audit log, and upload jobs. No uploaded data is ever kept locally.
- **One gunicorn worker, on purpose.** DuckDB allows one process on the file, and the per-portal
  "one upload at a time" lock lives in that process. Do not raise `--workers`.
- **Uploaded files are parsed in memory.** A validated file waits up to 30 minutes for the user to
  confirm; the actual load runs on a background thread and the page polls `/upload/status`.

## 3. Repository map

```
backend/
  app.py              Flask app: every endpoint, file parsing/validation, period rule, upload jobs
  load_strategies.py  The 5 load strategies (how a file is applied to a table)
  publisher.py        Sends rows to Fabric: staging, verify, atomic swap, retries
  portal_config.py    Validates every portal config an admin saves (blocks SQL in names)
  portal_hooks.py     Finds and runs a portal's own Python file
  cogs_workbook.py    COGS workbook reader (.xlsb/.xlsx) used by the two COGS portals
  portals/            One optional Python file per portal: <portal-id>.py
    _example_hooks.py   Template (never loaded)
  requirements.txt
frontend/src/
  AuthWrapper.jsx, routing.js        Login, routes, deep links
  UploadPortalHome.jsx, UploadPortal.jsx   The user-facing pages
  AdminConsole.jsx + Admin*Tab.jsx   Admin console (Users | Admins | Portals | Activity Log)
  adminApi.js, ChipInput.jsx, *.css
docs/KT.md            This file
README.md             Reference: endpoints, staging, hooks, Apache/systemd
.env.example          Fabric connection variables
```

Not committed (see `.gitignore`): `.env`, `data/`, `frontend/node_modules/`, `frontend/dist/`.

## 4. Key concepts

### 4.1 A portal is configuration
Each portal is a row in DuckDB (`portals` table) with a JSON config:

| Setting | Meaning |
|---|---|
| `target_table` | Live Fabric table, `schema.Table` |
| `staging_table` | Optional. Where uploads land first (strongly recommended) |
| `load_strategy` | How the file is applied (see 4.2) |
| `columns` | The file's required columns: key (UPPER_CASE, = file header and Fabric column), label, numeric flag, example, description |
| `date_column`, `date_format` | Parsed as dates; give a format for text dates like `01-08-2026` |
| `period_rule` | e.g. `{unit: month, cutover_day: 25}`: before the 25th only the current month, from the 25th the next month |
| `restrict_col` | Column (usually `BRAND`) used to limit users to certain values |
| `key_columns` | For Update-or-add / Replace-by-value: the columns that identify a row |
| `audit_columns` | Names of columns to stamp on every row: `file_name`, `run_date`, `load_run_date` |

### 4.2 Load strategies

| Strategy | What it does | Typical use |
|---|---|---|
| `replace_period` | Deletes the period's rows (and the brands in the file), then inserts | Monthly targets |
| `truncate_load` | Empties the table, then inserts. Blocked for brand-restricted users | Store / COGS master |
| `append` | Inserts only. Uploading the same file twice doubles the rows | Sales, history tables |
| `upsert` ("Update or add") | Replaces rows whose key columns match; adds the rest. File may not repeat a key | Store status master |
| `replace_keys` ("Replace by value") | Deletes every row whose key value appears in the file (e.g. a month), then inserts | Monthly loads that may be re-run |

### 4.3 Safe loading (staged publishing)
With a `staging_table`, the live table is touched by **one transaction only**, so it holds either
the old data or the new data, never half, never blank:

1. **Stage:** all rows go into the staging table, in batches of up to 1,000 rows over 4 parallel
   connections (`STAGE_WORKERS`). Each row carries `UPLOAD_ID` and `BATCH_NO`. A dropped connection
   retries that one batch.
2. **Verify:** staged row count must equal the file's row count.
3. **Swap:** one transaction does the strategy's delete, `INSERT ... SELECT` from staging, deletes
   the staged rows, commits. If Fabric aborts it with an *update conflict*, it is retried up to 5
   times (nothing was applied, so retrying is safe).
4. If anything fails, staged rows are discarded and the result card says whether the live table
   changed (`no` / `yes` / `unknown`).

Without a staging table ("Direct" mode) rows are deleted and inserted straight into the live table;
a dropped connection can leave it partly loaded. Use staging for every real portal.

### 4.4 Python hooks
Custom logic per portal lives in `backend/portals/<portal-id>.py` and ships through git (never typed
into the browser). All three functions are optional:

- `read_file(file_storage, ctx)` — parse a file the app can't read itself (COGS `.xlsb`)
- `prepare(df, ctx)` — clean/validate after reading; raise `ValueError("msg")` to reject the file
- `before_insert(cursor, ctx)` — replace the strategy's delete/truncate with custom SQL

### 4.5 Access
- **Admins** (the `admins` table; first admin is the bootstrap address in `app.py`) see everything
  and manage portals, users and admins.
- **Users** are granted per portal in Admin console → Users, optionally restricted to values of
  `restrict_col` (e.g. only brand `FM`).
- Every upload requires an access row for that portal (or admin).
- **Known limit:** login happens in the browser (Microsoft/MSAL). The backend trusts the email the
  browser sends and does not verify the token. Keep the API reachable only on the internal network,
  or add server-side token validation.

## 5. Live portals

| Portal id | Target table | Strategy | Notes |
|---|---|---|---|
| `monthly-store-target-upload` | `prd.DIM_MNL_XSTORE_SALES_TARGET_MASTER` | replace_period | 25th cutover, brand-restricted, staged |
| `store-ltl-status-upload` | `prd.DIM_MNL_LTL_STATUS_MASTER` | upsert (STORE_CODE + BRAND) | |
| `op-target-upload` | `prd.DIM_MNL_OP_TARGET_MASTER` | append | ~337k rows/file |
| FM Store Master Upload | `prd.DIM_MNL_T_FM_STORE_MASTER` | *confirm in Admin console* (recommended: truncate_load) | |
| FM Style Master Upload | `prd.DIM_MNL_T_FM_STYLE_MASTER` | *confirm in Admin console* (recommended: upsert on STYLE_CODE) | |
| `cogs-master-upload` | `prd.FACT_MNL_COGS_MASTER` | truncate_load | Python hook reads the workbook; staging `stg.UPL_FACT_MNL_COGS_MASTER` |
| `monthly-cogs-upload` | `prd.FACT_MNL_MONTHLY_COGS_MASTER` | append | Python hook; staging `stg.UPL_FACT_MNL_MONTHLY_COGS_MASTER`; `PER_PC` is text in this table |

(The two FM portals' ids and exact settings are in Admin console → Portals — this table shows what was
recommended when they were set up, so check it against the console.)

**COGS workbook rules** (`cogs_workbook.py`, same as the standalone `cogs.py`): per sheet, find the
header row by name; PER_PC from "Per PC", rebuilt as Amount/Qty if blank; drop blank materials,
repeated headers, unusable or negative values; month and year come from the file name
(`Cogs Master Nov'26 F.xlsb` -> `2026-11-01`). The file name must contain the month and year.
Reading the 32 MB workbook takes about 2 minutes before the confirm screen appears.

**Open item:** the COGS workbook has materials that appear on several sheets with different prices
(≈86k materials, mostly because the "Design Article" sheet holds `1.00` placeholders). Both COGS
tables currently hold those duplicates as-is. A deduplication rule has not been decided.

## 6. Day-to-day procedures

### 6.1 Deploying a change (VM: `/home/appuser/upload-portal`)

Backend-only change:
```bash
cd /home/appuser/upload-portal && git pull && sudo systemctl restart upload-portal-api
```
Frontend change as well:
```bash
cd /home/appuser/upload-portal && git checkout frontend/package-lock.json && git pull
cd frontend && npm run build && sudo systemctl restart upload-portal-api
```
New Python dependency: `env/bin/pip install <package>` (also add it to `backend/requirements.txt`).
After deploying a frontend change users hard-refresh (Ctrl+Shift+R).
Verify: `git log --oneline -1` and `systemctl is-active upload-portal-api`.

### 6.2 Adding a portal
1. **Fabric:** the live table must exist (create it first).
2. **Admin console → Portals → + New portal:** name, id, target table, strategy, columns, date and
   audit settings, staging table name. Save.
3. **Safe loading → Check in Fabric → Create staging table** (copies the live table's column types
   and adds `UPLOAD_ID`, `BATCH_NO`). Re-check until "ready to use". If the app's login can't create
   tables, run the shown `CREATE TABLE` as someone with rights. Never reuse an existing pipeline's
   staging table: give the staging table a unique name (we use a `UPL_` prefix).
4. **Users tab:** add who may use it (no restriction for truncate portals).
5. **Python hook (optional):** add `backend/portals/<portal-id>.py`, commit, push, deploy (6.1).
6. **Test** with a small file first (a few hundred rows), check the table, then run the real file.

Portals can also be created through the admin API (used for the COGS portals):
`POST /admin/portals` with `caller_email`, `id`, `name`, `config` — run from the VM against
`http://127.0.0.1:5003`.

### 6.3 Making a code change safely
1. Branch `three-phase-upload-portal` (active work branch; `main` is the PR target).
2. Change the code. Keep identifier checks in `portal_config.py` strict: table and column names are
   interpolated into SQL.
3. Test against a stand-in warehouse before touching Fabric (see 8).
4. Commit, push, deploy (6.1).

### 6.4 Configuration
`.env` in the repo root on the VM: `FABRIC_DB_HOST`, `FABRIC_DB_PORT`, `FABRIC_DB_NAME`,
`FABRIC_DB_USER`, `FABRIC_DB_PASS`. Optional: `STAGE_WORKERS` (default 4; `1` = one connection).
Frontend `frontend/.env` (build time): `VITE_AZURE_CLIENT_ID`, `VITE_AZURE_TENANT_ID`,
`VITE_REDIRECT_PATH=/uploadUI`.

### 6.5 Backups
The only local state is `data/app.duckdb` (portals, users, admins, logs, jobs). Copy it regularly,
e.g. `cp data/app.duckdb data/app.duckdb.bak` while the service is stopped. Everything else is in git
and in Fabric.

## 7. Troubleshooting

| Symptom | Cause / action |
|---|---|
| Upload card: "staging table … doesn't exist or this login can't use it" | Create it (6.2 step 3) |
| "staging table … is missing a column" | Check in Fabric lists them; add or recreate the staging table |
| "Snapshot isolation transaction aborted due to update conflict" | Fabric collision; the app retries 5 times. If it persists, something else writes to the staging table |
| "Another upload to this portal is in progress" | One upload per portal at a time; wait, then Confirm again |
| "You do not have access to this portal" | Add the user in Admin console → Users |
| Error 8023 / "not a valid instance of data type float" | A NaN or tiny number reached SQL; these now load as NULL. If it recurs, check the file |
| "Couldn't find the month and year in the file name" (COGS) | Name like `Cogs Master Nov'26 F.xlsb` |
| New option (strategy, `.xlsb`) missing in the UI | Backend not restarted, or frontend not rebuilt / browser cached |
| `git pull` blocked by `package-lock.json` | `git checkout frontend/package-lock.json`, then pull |
| `DROP`/`ALTER` on a staging table fails with "does not exist or no permission" | Your SQL session uses a different warehouse or login than the app; check `FABRIC_DB_NAME` |
| Service won't start | `sudo journalctl -u upload-portal-api -n 100`; check `.env` and that nothing else holds `data/app.duckdb` |

Where to look: `sudo journalctl -u upload-portal-api -f` (server log), Admin console → Activity Log
(uploads, failures, admin changes), the `upload_jobs` table in DuckDB (job history).

## 8. Testing

There is no automated test suite in the repo yet. Changes so far were verified with scripts that run
the real Flask app against a DuckDB stand-in for Fabric (with a strict cursor that rejects wrong
parameter counts, NaN, and more than 2,100 parameters) and fault injection (dropped connections,
update conflicts, mid-load failures). What those scripts cover: every strategy, staged and direct
loads, access control, admin endpoints, validation, concurrency, restart recovery, the COGS workbook
end to end. **They cannot prove real Fabric behaviour** — always do a small test upload to a real
table first.

## 9. Limits and known gaps

- Backend does not verify the Microsoft token (see 4.5).
- A very large file (COGS: 761,812 rows) takes a long time to stage (Fabric commits every insert);
  loading via `COPY INTO` from file storage would be much faster but is not built.
- `append` portals double data if the same file is uploaded twice; use `replace_keys` where re-runs
  are likely.
- Restricted users: the restriction works on one column (brand). Multi-column restriction is not
  supported.
- Duplicate-material rule for COGS is undecided (section 5).
- Sample templates are generated from the portal's columns; they don't reflect hook-based inputs
  (the COGS portals take the workbook, not the template).

## 10. Quick reference

| Task | Command / place |
|---|---|
| Deploy backend | `cd /home/appuser/upload-portal && git pull && sudo systemctl restart upload-portal-api` |
| Service status | `systemctl is-active upload-portal-api` |
| Logs | `sudo journalctl -u upload-portal-api -f` |
| API port | `127.0.0.1:5003` (Apache proxies `/uploadportal-api/`) |
| App database | `data/app.duckdb` |
| Portal Python | `backend/portals/<portal-id>.py` |
| Admin console | Upload Portal → "Admin console" button (admins only) |
