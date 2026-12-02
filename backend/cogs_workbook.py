"""
COGS master workbook -> flat table (Sl, Material, PER_PC, MONTH, LOAD_RUN_DATE).

The same rules as the standalone cogs.py script, so the portals can take the
monthly workbook itself (.xlsb / .xlsx / .xlsm, one sheet per brand group):

1. The header row is found by name on every sheet ("Material", "Per PC", and
   optionally "Qty" and "Amount"), so differently laid-out sheets all work.
2. PER_PC is the "Per PC" column. When that cell is blank or an Excel error,
   it is rebuilt as Amount / Qty.
3. Rows are dropped for: blank Material; repeated header rows; no usable
   PER_PC (nothing to rebuild it from, or Qty = 0); a negative Qty, Amount
   or PER_PC. Every drop is counted and logged.
4. Sl restarts at 1 for every sheet and runs without gaps.
5. MONTH and the year come from the file name ("...Nov'26..." -> NOV, 2026);
   LOAD_RUN_DATE is the 1st of that month, e.g. 2026-11-01.
6. PER_PC is rounded to 2 decimals.

Used by the hook files of the COGS portals (backend/portals/).
"""
import os
import re
import tempfile
from decimal import Decimal, ROUND_HALF_UP

import pandas as pd

MONTHS = ('JAN', 'FEB', 'MAR', 'APR', 'MAY', 'JUN', 'JUL', 'AUG', 'SEP', 'OCT', 'NOV', 'DEC')
MONTH_RE = re.compile(
    r"\b(jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)[a-z]*[\s_\-'‘’`.]*(\d{2,4})?", re.I)
COLUMNS = ['SL', 'MATERIAL', 'PER_PC', 'MONTH', 'LOAD_RUN_DATE']


def month_year_from_name(filename: str):
    """'Cogs Master Nov'26 F.xlsb' -> ('NOV', 2026); (None, None) if not found."""
    stem = os.path.splitext(os.path.basename(filename or ''))[0]
    m = MONTH_RE.search(stem)
    if not m or not m.group(2):
        return None, None
    year = int(m.group(2))
    if year < 100:
        year += 2000
    return m.group(1).upper(), year


def _num(v):
    if v is None or isinstance(v, bool):
        return None
    if isinstance(v, (int, float)):
        return float(v)
    s = str(v).strip().replace(',', '')
    if not s:
        return None
    try:
        return float(s)
    except ValueError:
        return None


def _r2(x: float) -> str:
    return str(Decimal(repr(x)).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP))


def _norm(h):
    return re.sub(r'[^a-z0-9]', '', str(h).lower()) if h is not None else ''


def _sheets(path: str):
    ext = os.path.splitext(path)[1].lower()
    if ext == '.xlsb':
        try:
            import pyxlsb
        except ImportError:
            raise ValueError("This server can't read .xlsb files yet (pyxlsb is not installed). "
                             "Ask an administrator to run: pip install pyxlsb") from None
        wb = pyxlsb.open_workbook(path)
        for name in wb.sheets:
            with wb.get_sheet(name) as sh:
                yield name, ([c.v for c in row] for row in sh.rows())
    else:
        import openpyxl
        wb = openpyxl.load_workbook(path, read_only=True, data_only=True)
        try:
            for name in wb.sheetnames:
                yield name, (list(r) for r in wb[name].iter_rows(values_only=True))
        finally:
            wb.close()


def _find_header(rows, lookahead=25):
    for _ in range(lookahead):
        try:
            row = next(rows)
        except StopIteration:
            return None
        hdr = [_norm(v) for v in row]
        if 'material' in hdr and 'perpc' in hdr:
            return {'material': hdr.index('material'), 'perpc': hdr.index('perpc'),
                    'qty': hdr.index('qty') if 'qty' in hdr else None,
                    'amount': hdr.index('amount') if 'amount' in hdr else None}
    return None


def flatten(path: str, month: str, year: int):
    """Flatten the workbook at `path`. Returns (DataFrame with COLUMNS, summary)
    where summary is {'sheets': {name: {'kept', 'dropped', 'rebuilt', 'reasons'}}}."""
    run_date = f"{year}-{MONTHS.index(month) + 1:02d}-01"
    out = {c: [] for c in COLUMNS}
    summary = {}

    for sheet, rows in _sheets(path):
        cm = _find_header(rows)
        if cm is None:
            summary[sheet] = {'kept': 0, 'dropped': 0, 'rebuilt': 0, 'reasons': {}, 'skipped': True}
            continue
        sl = rebuilt = 0
        drops = {}

        def drop(reason):
            drops[reason] = drops.get(reason, 0) + 1

        for row in rows:
            def g(k):
                i = cm[k]
                return row[i] if (i is not None and i < len(row)) else None
            mat_raw = g('material')
            mat = '' if mat_raw is None else str(mat_raw).strip()
            qty, amt, per = _num(g('qty')), _num(g('amount')), _num(g('perpc'))

            if mat == '':
                if per is not None or amt is not None or qty is not None:
                    drop('blank Material')
                continue
            if _norm(mat) == 'material':
                continue
            if per is None:
                if amt is not None and qty not in (None, 0):
                    per = amt / qty
                    rebuilt += 1
                elif qty == 0:
                    drop('Qty = 0 (PER_PC undefined)')
                    continue
                else:
                    drop('no PER_PC and no Amount/Qty to rebuild from')
                    continue
            if per < 0:
                drop('negative PER_PC'); continue
            if qty is not None and qty < 0:
                drop('negative Qty'); continue
            if amt is not None and amt < 0:
                drop('negative Amount'); continue

            sl += 1
            out['SL'].append(str(sl))
            out['MATERIAL'].append(mat)
            out['PER_PC'].append(_r2(per))
            out['MONTH'].append(month)
            out['LOAD_RUN_DATE'].append(run_date)

        summary[sheet] = {'kept': sl, 'dropped': sum(drops.values()), 'rebuilt': rebuilt, 'reasons': drops}

    return pd.DataFrame(out, columns=COLUMNS), {'sheets': summary}


def read_upload(file_storage, ctx: dict):
    """Entry point for a portal's read_file hook: the uploaded workbook ->
    flat DataFrame. Raises ValueError (shown to the user) on a bad file."""
    filename = (file_storage.filename or '').strip()
    ext = os.path.splitext(filename)[1].lower()
    if ext not in ('.xlsb', '.xlsx', '.xlsm'):
        raise ValueError("Upload the COGS master workbook (.xlsb, .xlsx or .xlsm).")
    month, year = month_year_from_name(filename)
    if not month:
        raise ValueError(
            "Couldn't find the month and year in the file name. Name the file like "
            "\"Cogs Master Nov'26 F.xlsb\" so the month can be read from it.")

    # The readers want a path; spool the upload to a temp file.
    fd, tmp = tempfile.mkstemp(suffix=ext)
    try:
        with os.fdopen(fd, 'wb') as fh:
            file_storage.save(fh)
        df, summary = flatten(tmp, month, year)
    finally:
        try:
            os.remove(tmp)
        except OSError:
            pass

    for name, s in summary['sheets'].items():
        if s.get('skipped'):
            print(f"COGS upload {filename}: sheet '{name}' skipped - no Material / Per PC header", flush=True)
        else:
            print(f"COGS upload {filename}: sheet '{name}' kept {s['kept']:,}, dropped {s['dropped']:,} "
                  f"{s['reasons'] or ''}, PER_PC rebuilt {s['rebuilt']:,}", flush=True)
    if df.empty:
        raise ValueError("No usable rows were found. Each sheet needs a header row with Material and Per PC.")
    return df
