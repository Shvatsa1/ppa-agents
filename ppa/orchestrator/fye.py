"""Fiscal year-end from uploaded historic statements.

A typed `--fye` is left as it is. Otherwise a day and month that the period
headings actually show (a date, or "year ended 31 March 2024") is stored.
"FY24" alone does not name a day, so it is not a year-end.
"""
from __future__ import annotations

import re
from collections import Counter
from datetime import date, datetime
from pathlib import Path

from ppa.state.models import DealState

_MONTHS = {
    "jan": 1, "feb": 2, "mar": 3, "apr": 4, "may": 5, "jun": 6,
    "jul": 7, "aug": 8, "sep": 9, "oct": 10, "nov": 11, "dec": 12,
}
_MON = (
    r"jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may|jun(?:e)?|"
    r"jul(?:y)?|aug(?:ust)?|sep(?:t(?:ember)?)?|oct(?:ober)?|nov(?:ember)?|dec(?:ember)?"
)
_DAY_MONTH = re.compile(
    rf"\b(\d{{1,2}})(?:st|nd|rd|th)?[\s\-/,]+({_MON})[a-z]*[\s,\-/]+(20\d{{2}})\b", re.I)
_MONTH_DAY = re.compile(
    rf"\b({_MON})[a-z]*[\s\-/,]+(\d{{1,2}})(?:st|nd|rd|th)?[\s,\-/]+(20\d{{2}})\b", re.I)
_DMY = re.compile(r"\b(\d{1,2})[./-](\d{1,2})[./-](20\d{2})\b")
_YMD = re.compile(r"\b(20\d{2})-(\d{2})-(\d{2})\b")
_ROLES = {"client_data", "other"}
# A statement heading names the year-end: "for the year ended 31st March, 2025", "Year Ended March 31, 2025".
# "As at" is left out: equity statements also show opening dates ("As at April 01, 2024").
# Interim results ("half year ended 30 September", "quarter ended ...") never name it. "Period ended" may be
# either, so it counts only when nothing else shows the year-end.
_ENDED = re.compile(r"(?<!half )(?<!half-)\b(?:year|twelve months|12 months)\s+ended\b[\s:,-]*(.{0,40})", re.I)
_PERIOD_ENDED = re.compile(r"\bperiod\s+ended\b[\s:,-]*(.{0,40})", re.I)
_PDF_PAGE_CAP = 400      # an annual report's statements sit past page 100; stop at the first page that names one


def year_end_from_uploads(state: DealState) -> str | None:
    """MM-DD from the uploaded financials' own period headings. None when none show one, or they differ.

    Two kinds of evidence, the stronger one deciding:
    1. a statement heading that names the year-end ("for the year ended March 31, 2025"), in a document
       or a workbook;
    2. a row of period dates heading a table's columns (31-Mar-2024, 31-Mar-2025).
    A lone date elsewhere (a draft date on a cover sheet, a board meeting date) is neither, and never counts.
    """
    from ppa.state import store
    folder = store.upload_dir(state.deal.id)
    ended: list[str] = []
    headers: list[str] = []
    weak: list[str] = []
    for record in state.files:
        if record.role not in _ROLES:
            continue
        path = folder / record.name
        if not path.exists():
            continue
        if record.kind == "excel" and path.suffix.lower() in (".xlsx", ".xlsm"):
            e, h = _workbook_evidence(path)
            ended.extend(e)
            headers.extend(h)
        elif record.kind in ("pdf", "word"):
            strong, period = _document_evidence(path)
            ended.extend(strong)
            weak.extend(period)
    for found in (ended, headers, weak):
        if found:
            # an interim filing beside the annual reports can show its own date: most documents decide, a tie asks
            top = Counter(found).most_common(2)
            return top[0][0] if len(top) == 1 or top[0][1] > top[1][1] else None
    return None


def year_ends_in_workbook(path: Path) -> list[str]:
    """Year-ends a workbook's headings show: "year ended" text first, else rows of period dates."""
    ended, headers = _workbook_evidence(path)
    return ended or headers


def _workbook_evidence(path: Path) -> tuple[list[str], list[str]]:
    from openpyxl import load_workbook
    wb = load_workbook(path, read_only=True, data_only=False)
    try:
        visible = [ws for ws in wb.worksheets if ws.sheet_state == "visible"]
        ended, headers = _from_sheets(visible)
        if ended or headers:
            return ended, headers
        return _from_sheets([ws for ws in wb.worksheets if ws not in visible])
    finally:
        wb.close()


def year_ends_in_document(path: Path) -> list[str]:
    """Year-ends named by "year ended <date>" headings, else by "period ended <date>"."""
    strong, weak = _document_evidence(path)
    return strong or weak


def _document_evidence(path: Path) -> tuple[list[str], list[str]]:
    """(from "year ended", from "period ended"), each from the first page that has one."""
    weak: list[str] = []
    try:
        if path.suffix.lower() == ".pdf":
            # pdfium reads a page's text in milliseconds; pdfplumber took minutes to reach the statements
            import pypdfium2 as pdfium
            from ppa.intake.pdf_cache import PDFIUM_LOCK
            with PDFIUM_LOCK:
                doc = pdfium.PdfDocument(str(path))
                try:
                    for i in range(min(len(doc), _PDF_PAGE_CAP)):
                        text = doc[i].get_textpage().get_text_range().replace("\r\n", "\n")
                        found = _most_frequent(_ENDED, text)
                        if found:
                            return found, weak
                        weak = weak or _most_frequent(_PERIOD_ENDED, text)
                finally:
                    doc.close()
            return [], weak
        from ppa.intake.doc_text import pages_of
        for _, text in pages_of(path, allow_ocr=False):
            found = _most_frequent(_ENDED, text)
            if found:
                return found, weak
            weak = weak or _most_frequent(_PERIOD_ENDED, text)
    except Exception:
        return [], weak
    return [], weak


def year_ends_in_text(text: str) -> list[str]:
    """The most frequent MM-DD after "year ended" in this text, else after "period ended", or []."""
    return _most_frequent(_ENDED, text) or _most_frequent(_PERIOD_ENDED, text)


def _most_frequent(pattern: re.Pattern, text: str) -> list[str]:
    counts: dict[str, int] = {}
    for match in pattern.finditer(text):
        mmdd = _mmdd(match.group(1))
        if mmdd:
            counts[mmdd] = counts.get(mmdd, 0) + 1
    if not counts:
        return []
    return [max(counts, key=counts.get)]


def _from_sheets(sheets) -> tuple[list[str], list[str]]:
    """(from "year ended" text, from period headers). A period header is two or more period dates along one
    row (periods across columns) or down one column (periods down rows), each a date cell or a cell that is
    only a date. Prose that happens to contain a date, or a single date on its own, is not one."""
    ended: list[str] = []
    headers: list[str] = []
    for ws in sheets:
        by_col: dict[int, list[str]] = {}
        lines: list[list[str]] = []
        for row in ws.iter_rows(max_row=40, max_col=30, values_only=True):
            row_dates = []
            for c, value in enumerate(row):
                if isinstance(value, str):
                    ended.extend(m for m in year_ends_in_text(value) if m not in ended)
                if _is_period_cell(value):
                    mmdd = _mmdd(value)
                    if mmdd:
                        row_dates.append(mmdd)
                        by_col.setdefault(c, []).append(mmdd)
            lines.append(row_dates)
        for dates in lines + list(by_col.values()):
            if len(dates) >= 2 and len(set(dates)) == 1 and dates[0] not in headers:
                headers.append(dates[0])
    return ended, headers


def _is_period_cell(value) -> bool:
    """A date cell, or a short cell that is only a date ("31-Mar-2025", "March 31, 2025")."""
    if isinstance(value, (date, datetime)):
        return True
    if not isinstance(value, str) or len(value.strip()) > 25:
        return False
    rest = _DAY_MONTH.sub("", value)
    rest = _MONTH_DAY.sub("", rest)
    rest = _DMY.sub("", _YMD.sub("", rest))
    return rest.strip(" ,.-/()") in ("", "as at", "as on", "as of")


def _mmdd(value) -> str | None:
    if isinstance(value, datetime):
        value = value.date()
    if isinstance(value, date):
        return _pack(value.month, value.day)
    if not isinstance(value, str):
        return None
    text = value.strip()
    if not text or len(text) > 160:
        return None
    match = _DAY_MONTH.search(text)
    if match:
        return _pack(_MONTHS[match.group(2).lower()[:3]], int(match.group(1)))
    match = _MONTH_DAY.search(text)
    if match:
        return _pack(_MONTHS[match.group(1).lower()[:3]], int(match.group(2)))
    match = _YMD.search(text)
    if match:
        return _pack(int(match.group(2)), int(match.group(3)))
    match = _DMY.search(text)
    if match:
        first, second = int(match.group(1)), int(match.group(2))
        if first > 12:
            day, month = first, second
        elif second > 12:
            day, month = second, first
        else:
            day, month = first, second
        return _pack(month, day)
    return None


def _pack(month: int, day: int) -> str | None:
    if not 1 <= month <= 12:
        return None
    try:
        datetime(2024, month, day)
    except ValueError:
        return None
    return f"{month:02d}-{day:02d}"
