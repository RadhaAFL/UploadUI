"""
Reader for the "USPA & FM Store Master" workbook (.xlsb / .xlsx / .xlsm).

The workbook has several sheets with different layouts; the portal loads the one called
"Sheet1" (USPA + FM stores together). If the file has only one sheet, that sheet is used.

What it does to the sheet:
  * header names become the table's column names (X Store -> X_STORE, Mall / HS -> MALL_HS, ...);
    the sheet's misspelt "Territoty" becomes TERRITORY
  * empty trailing columns and completely blank rows are dropped
  * Date of Opening: Excel serial numbers (e.g. 43281) become real dates
  * Area: "-" (and other non-numbers) become empty
  * X Store keeps text codes (RRCU0007) and writes numbers without ".0" (3115)
  * ARM Name: a stray number (0) is treated as empty
  * text is trimmed
"""
import os
import re
import tempfile
from datetime import date, datetime, timedelta

import pandas as pd

import cogs_workbook

SHEET = 'Sheet1'
REQUIRED = ['X_STORE', 'BRAND']
RENAME = {'TERRITOTY': 'TERRITORY'}          # spelling fix for the sheet's header
_EXCEL_EPOCH = datetime(1899, 12, 30)


def _col(h):
    return re.sub(r'[^A-Z0-9_]+', '_', str(h).strip().upper()).strip('_')


def _clean(v):
    if v is None or (isinstance(v, float) and v != v):
        return None
    if isinstance(v, str):
        v = v.strip()
        return v or None
    return v


def _store(v):
    v = _clean(v)
    if isinstance(v, float) and v == int(v):
        return str(int(v))
    return None if v is None else str(v)


def _date(v):
    v = _clean(v)
    if v is None:
        return None
    if isinstance(v, (int, float)):
        return (_EXCEL_EPOCH + timedelta(days=float(v))).date() if v > 0 else None
    if isinstance(v, datetime):
        return v.date()
    if isinstance(v, date):
        return v
    d = pd.to_datetime(v, errors='coerce')
    return None if pd.isna(d) else d.date()


def _area(v):
    v = _clean(v)
    if v is None:
        return None
    try:
        return float(str(v).replace(',', ''))
    except ValueError:
        return None


def _as_text(v):
    v = _clean(v)
    if isinstance(v, float) and v == int(v):
        return str(int(v))
    return None if v is None else str(v)


def _pick_rows(path):
    """(sheet name, all its rows) for the sheet to load. Rows are materialised because the
    workbook reader closes a sheet as soon as it moves on to the next one."""
    names = []
    for name, rows in cogs_workbook._sheets(path):
        names.append(name)
        if name.strip().lower() == SHEET.lower():
            return name, list(rows)
    if len(names) == 1:                      # no "Sheet1", but only one sheet: unambiguous
        for name, rows in cogs_workbook._sheets(path):
            return name, list(rows)
    raise ValueError(f'The workbook has no sheet called "{SHEET}" (it has: {", ".join(names)}). '
                     'Rename the sheet to load, or upload a file with only that sheet.')


def read_file_at(path):
    sheet_name, rows = _pick_rows(path)
    rows = iter(rows)
    header = next(rows, None)
    if not header or not any(h not in (None, '') for h in header):
        raise ValueError(f'Sheet "{sheet_name}" is empty.')
    names = [RENAME.get(_col(h), _col(h)) if h not in (None, '') else '' for h in header]
    keep = [i for i, n in enumerate(names) if n]
    missing = [c for c in REQUIRED if c not in names]
    if missing:
        raise ValueError(f'Sheet "{sheet_name}" is missing the column(s): {", ".join(missing)}. '
                         'The first row must hold the column headings.')
    cols = [names[i] for i in keep]
    if len(set(cols)) != len(cols):
        dup = sorted({c for c in cols if cols.count(c) > 1})
        raise ValueError(f'Sheet "{sheet_name}" repeats the column heading(s): {", ".join(dup)}.')

    data = []
    for row in rows:
        row = list(row) + [None] * (len(header) - len(row))
        vals = [row[i] for i in keep]
        if all(_clean(v) is None for v in vals):
            continue
        data.append(vals)
    df = pd.DataFrame(data, columns=cols, dtype=object)

    for c in cols:
        if c == 'X_STORE':
            df[c] = df[c].map(_store)
        elif c == 'DATE_OF_OPENING':
            df[c] = df[c].map(_date)
        elif c == 'AREA':
            df[c] = df[c].map(_area)
        elif c == 'ARM_NAME':
            df[c] = df[c].map(lambda v: _clean(v) if isinstance(_clean(v), str) else None)
        else:
            df[c] = df[c].map(_as_text)
    return df, sheet_name


def read_upload(file_storage, ctx):
    """Entry point for the portal's read_file hook."""
    filename = (file_storage.filename or '').strip()
    ext = os.path.splitext(filename)[1].lower()
    if ext not in ('.xlsb', '.xlsx', '.xlsm'):
        raise ValueError('Upload the Store Master workbook (.xlsb, .xlsx or .xlsm).')
    fd, tmp = tempfile.mkstemp(suffix=ext)
    try:
        with os.fdopen(fd, 'wb') as fh:
            file_storage.save(fh)
        df, sheet = read_file_at(tmp)
    finally:
        try:
            os.remove(tmp)
        except OSError:
            pass
    print(f'Store master upload {filename}: sheet "{sheet}", {len(df):,} rows', flush=True)
    if df.empty:
        raise ValueError(f'Sheet "{sheet}" has no data rows.')
    return df
