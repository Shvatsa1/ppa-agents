"""Read an employee table: header row, one record per row, names kept off any model call."""
from __future__ import annotations

import csv
import re
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any

from openpyxl.utils import get_column_letter

from ppa.agents.contributory_assets.columns import (
    basis_from_header, header_is_usable, match_headers, redacted_columns, synonyms,
)
from ppa.intake.classifier import classify_sheet
from ppa.intake.tables import parse_number

MAX_ROWS = 20000
MAX_COLS = 40
HEADER_SCAN = 25

# A designation word keeps "Senior Manager" in the sample. Two plain capitalised words are a name.
_DESIGNATION_WORD = re.compile(
    r"\b(senior|junior|manager|engineer|analyst|director|lead|head|executive|officer|associate|"
    r"intern|consultant|specialist|developer|accountant|partner|president|vice|vp|avp|svp|"
    r"assistant|supervisor|coordinator|controller|counsel|architect|designer|scientist|"
    r"trainee|apprentice|staff|grade|band|level)\b",
    re.I,
)
_PERSON = re.compile(r"^[A-Z][a-z]+(?: [A-Z][a-z]+){1,2}$")
_EMAIL = re.compile(r"\S+@\S+")
_NAME_HEADER = re.compile(r"\b(employee name|staff name|full name|^name$|e-?mail|phone|mobile)\b", re.I)


def load_grids(path: Path) -> list[dict]:
    """Visible sheets as {sheet, grid, hidden}. CSV is one sheet. Uses the same readers as intake."""
    ext = path.suffix.lower()
    if ext in (".xlsx", ".xlsm"):
        from openpyxl import load_workbook
        wb = load_workbook(path, data_only=True, read_only=False)
        out = []
        try:
            for ws in wb.worksheets:
                if ws.sheet_state != "visible":
                    continue
                grid = [list(r) for r in ws.iter_rows(
                    min_row=1, max_row=min(ws.max_row or 1, MAX_ROWS),
                    max_col=min(ws.max_column or 1, MAX_COLS), values_only=True)]
                out.append({"sheet": ws.title, "grid": grid})
        finally:
            wb.close()
        return out
    if ext == ".xls":
        import xlrd
        book = xlrd.open_workbook(str(path))
        out = []
        for sh in book.sheets():
            if sh.visibility:
                continue
            grid = [[sh.cell_value(r, c) for c in range(min(sh.ncols, MAX_COLS))]
                    for r in range(min(sh.nrows, MAX_ROWS))]
            out.append({"sheet": sh.name, "grid": grid})
        return out
    if ext == ".csv":
        with path.open(encoding="utf-8-sig", errors="replace", newline="") as fh:
            grid = [row[:MAX_COLS] for _, row in zip(range(MAX_ROWS), csv.reader(fh))]
        return [{"sheet": path.stem, "grid": grid}]
    return []


def _text(v: Any) -> str:
    if v is None:
        return ""
    if isinstance(v, float) and v.is_integer():
        return str(int(v))
    return str(v).strip()


def _row_headers(grid: list[list], r: int) -> list[str]:
    return [_text(c) for c in grid[r]]


def scan_header(grid: list[list]) -> dict | None:
    """Best header row in the first 25 rows. `usable` is false when designation/grade or pay is missing."""
    words = synonyms()
    best = None
    for r in range(min(HEADER_SCAN, len(grid))):
        headers = _row_headers(grid, r)
        if not any(headers):
            continue
        matched = match_headers(headers, words)
        if not matched:
            continue
        usable = header_is_usable(matched)
        score = len(matched) + (5 if usable else 0)
        if best is None or score > best["score"]:
            best = {"row": r, "matched": matched, "usable": usable, "score": score, "headers": headers}
    return best


def classify_grid(sheet: str, grid: list[list]) -> str:
    first = [_text(r[0]) for r in grid[:40] if r and _text(r[0])]
    texts = [_text(c) for r in grid[:40] for c in r[:12] if _text(c)]
    kind, _conf = classify_sheet(sheet, first, texts)
    return kind


def parse_date(value: Any) -> date | None:
    """A date cell. An ambiguous numeric string is day-month-year, which is how these files are written."""
    if value is None or value == "":
        return None
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        n = float(value)
        if 20_000 <= n <= 80_000:
            return date(1899, 12, 30) + timedelta(days=int(n))
        return None
    text = _text(value)
    if not text:
        return None
    for fmt in ("%Y-%m-%d", "%d-%m-%Y", "%d/%m/%Y", "%d-%b-%Y", "%d-%b-%y", "%d %b %Y"):
        try:
            return datetime.strptime(text[:11].strip(), fmt).date()
        except ValueError:
            continue
    m = re.fullmatch(r"(\d{1,2})[./](\d{1,2})[./](\d{2,4})", text)
    if not m:
        return None
    a, b, y = int(m.group(1)), int(m.group(2)), int(m.group(3))
    if y < 100:
        y += 2000 if y < 70 else 1900
    if a > 12:                      # 31/03/2024 can only be day-month-year
        day, month = a, b
    elif b > 12:                    # 03/31/2024 can only be month-day-year
        day, month = b, a
    else:
        day, month = a, b           # both plausible: these files are day-month-year
    try:
        return date(y, month, day)
    except ValueError:
        return None


def looks_like_person(value: str) -> bool:
    text = (value or "").strip()
    if not text or _EMAIL.search(text) or any(ch.isdigit() for ch in text):
        return False
    if _DESIGNATION_WORD.search(text):
        return False
    return bool(_PERSON.match(text))


def redact_sample(grid: list[list], header_row: int, matched: dict[str, int], n: int = 5) -> list[str]:
    """Header plus sample rows. Identifier columns and person-name cells are blank. Column letters stay."""
    headers = _row_headers(grid, header_row)
    redacted = redacted_columns(matched)
    name_cols = set()
    for i, h in enumerate(headers):
        if _NAME_HEADER.search(normalise_header(h)):
            name_cols.add(i)

    def cell(r: int, c: int, header: bool) -> str:
        if c in redacted or c in name_cols:
            return "" if not header else "(omitted)"
        raw = _text(grid[r][c]) if c < len(grid[r]) else ""
        if not header and looks_like_person(raw):
            return ""
        return raw.replace("|", "/")

    lines = []
    width = max((len(r) for r in grid[header_row:header_row + 1 + n]), default=0)
    head = [f"{get_column_letter(c + 1)}:{cell(header_row, c, True) or '—'}" for c in range(width)]
    lines.append(f"row {header_row + 1} | " + " | ".join(head))
    last = min(len(grid), header_row + 1 + n)
    for r in range(header_row + 1, last):
        if not any(_text(c) for c in grid[r]):
            continue
        vals = [cell(r, c, False) for c in range(width)]
        lines.append(f"row {r + 1} | " + " | ".join(vals))
    return lines


def normalise_header(header: str) -> str:
    return re.sub(r"\s+", " ", (header or "").strip().lower())


def column_letter_map(header_row: int, width: int) -> dict[str, int]:
    return {get_column_letter(c + 1): c for c in range(width)}


def records_from_grid(grid: list[list], header_row: int, matched: dict[str, int]) -> list[dict]:
    """One dict per data row. Pay is still the number printed in the cell."""
    headers = _row_headers(grid, header_row)
    pay_field = next((f for f in ("annual_pay", "monthly_pay", "pay") if f in matched), None)
    basis = basis_from_header(headers[matched[pay_field]]) if pay_field else None
    rows = []
    for r in range(header_row + 1, len(grid)):
        raw = grid[r]
        if not any(_text(c) for c in raw):
            continue
        rec = {"excel_row": r + 1}
        for field, col in matched.items():
            val = raw[col] if col < len(raw) else None
            if field in ("annual_pay", "monthly_pay", "pay", "headcount"):
                rec[field] = parse_number(val)
            elif field in ("joining_date", "exit_date"):
                rec[field] = parse_date(val)
            else:
                text = _text(val)
                rec[field] = text or None
        rec["pay_basis_header"] = basis
        rec["pay_field"] = pay_field
        rows.append(rec)
    return rows


def mostly_names(values: list[str]) -> bool:
    cleaned = [v for v in values if v]
    if len(cleaned) < 4:
        return False
    return sum(1 for v in cleaned if looks_like_person(v)) / len(cleaned) >= 0.5
