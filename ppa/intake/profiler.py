"""First-pass file profiler, run at upload time (deterministic, no model calls).

Gives the Files panel something useful immediately: sheets, hidden flags, used range, a unit
hint and a rule-based sheet classification. The full profiler (header rows, period axis,
actual-vs-estimate, subtotal rows) is built in Sprint 1 Step 4 on top of this.
"""
from __future__ import annotations

import re

from pathlib import Path

from ppa.intake.classifier import classify_sheet
from ppa.intake.periods import parse_period
from ppa.state.models import FileRecord, SheetProfile

UNIT_PATTERNS: list[tuple[str, str]] = [
    (r"\b(?:rs\.?|inr|₹)?\s*(?:in\s+)?lakhs?\b|\blacs?\b", "INR_lakh"),
    (r"\b(?:rs\.?|inr|₹)?\s*(?:in\s+)?crores?\b|\bcr\.?\b", "INR_crore"),
    (r"\b(?:inr|rs\.?|₹)\s*(?:in\s+)?(?:mn|million|millions)\b", "INR_mn"),
    (r"\busd\s*(?:in\s+)?(?:mn|million|millions)\b|\$\s*(?:mn|million)\b", "USD_mn"),
    (r"(?<![\d,.])'?000s?'?(?![\d,.])|\bthousands?\b", "thousand"),
]

PERIOD_RE = re.compile(r"\b(?:FY\s?'?\d{2,4}|CY\s?\d{2,4}|20\d{2}(?:-\d{2})?|Q[1-4]\s?FY?\d{2,4})\s*[AEFP]?\b",
                       re.IGNORECASE)


def kind_of(name: str) -> str:
    ext = Path(name).suffix.lower()
    return {".xlsx": "excel", ".xlsm": "excel", ".xls": "excel", ".csv": "csv",
            ".pdf": "pdf", ".docx": "word", ".htm": "html", ".html": "html"}.get(ext, "other")


def detect_unit(texts: list[str]) -> str | None:
    """Same rules as the table reader (ppa.intake.units), so the Files panel and the figures agree."""
    from ppa.intake import units
    return units.detect_unit([t for t in texts if t and not _is_number(t)])


def _is_number(t: str) -> bool:
    try:
        float(t.replace(",", ""))
        return True
    except ValueError:
        return False


def profile_file(path: Path, record: FileRecord) -> FileRecord:
    try:
        if record.kind == "excel" and path.suffix.lower() in (".xlsx", ".xlsm"):
            record.sheets = _profile_xlsx(path)
        elif record.kind == "excel":
            record.sheets = _profile_xls(path)
        elif record.kind == "csv":
            record.sheets = [_profile_rows(path.stem, _csv_rows(path), hidden=False, used=None)]
        elif record.kind == "pdf":
            from pypdf import PdfReader
            record.pages = len(PdfReader(str(path)).pages)
    except Exception as exc:  # profile errors are shown in the UI, never fatal to the upload
        record.profile_error = f"{type(exc).__name__}: {exc}"
    return record


def _profile_xlsx(path: Path) -> list[SheetProfile]:
    from openpyxl import load_workbook
    wb = load_workbook(path, read_only=True, data_only=True)
    out = []
    try:
        for ws in wb.worksheets:
            rows = []
            for i, row in enumerate(ws.iter_rows(values_only=True)):
                if i >= 60:
                    break
                rows.append([("" if v is None else str(v)) for v in row[:30]])
            out.append(_profile_rows(ws.title, rows, hidden=ws.sheet_state != "visible",
                                     used=ws.calculate_dimension() if hasattr(ws, "calculate_dimension") else None))
    finally:
        wb.close()
    return out


def _profile_xls(path: Path) -> list[SheetProfile]:
    import xlrd
    book = xlrd.open_workbook(str(path), on_demand=True)
    out = []
    for i in range(book.nsheets):
        sh = book.sheet_by_index(i)
        rows = [[str(sh.cell_value(r, c)) for c in range(min(sh.ncols, 30))] for r in range(min(sh.nrows, 60))]
        out.append(_profile_rows(sh.name, rows, hidden=bool(sh.visibility), used=f"{sh.nrows}x{sh.ncols}"))
    return out


def _csv_rows(path: Path) -> list[list[str]]:
    import csv
    with path.open(encoding="utf-8-sig", errors="replace", newline="") as fh:
        return [row[:30] for _, row in zip(range(60), csv.reader(fh))]


def _profile_rows(name: str, rows: list[list[str]], hidden: bool, used: str | None) -> SheetProfile:
    texts = [c for r in rows for c in r if c]
    first_col = [r[0] for r in rows if r and r[0]]
    cls, conf = classify_sheet(name, first_col, texts)
    periods: list[str] = []
    # periods are read where periods are printed: the heading rows above the first line of figures, and the first
    # column (periods down the rows). A year in a data cell ("customer since 2004", "contract ends 2027") is a value.
    def number(c) -> bool:
        return bool(re.fullmatch(r"\s*\(?-?[\d,]+(?:\.\d+)?\)?\s*", c or ""))
    first_data = next((i for i, r in enumerate(rows) if r and r[0] and not number(r[0])
                       and sum(1 for c in r[1:] if number(c)) >= 2), len(rows))
    texts_for_periods = [c for r in rows[:first_data] for c in r if c] + [r[0] for r in rows[first_data:] if r and r[0]]
    for t in texts_for_periods:
        if re.fullmatch(r"\s*-?[\d,]+\.\d+\s*", t):
            continue                      # a figure such as 2014.6, not a year
        p = parse_period(t) if len(t) <= 25 and PERIOD_RE.search(t) else None
        if p is not None:
            lab = f"FY{p.fy % 100:02d}{p.kind or ''}"
            if lab not in periods:
                periods.append(lab)
    return SheetProfile(name=name, hidden=hidden, used_range=used, classification=cls,
                        classification_confidence=conf, unit_hint=detect_unit(texts[:200]),
                        periods=periods[:20])
