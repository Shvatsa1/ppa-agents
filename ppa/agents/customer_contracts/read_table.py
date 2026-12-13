"""Read an order-book sheet into rows. Numbers stay as printed. No unit conversion here.

Header words come from config/order_book_columns.yaml. A model is asked only when the customer
column or the amount columns cannot be found; this module applies that answer and still reads
the numbers itself. A total row is kept aside for the 0.5% check and is not a customer.
"""
from __future__ import annotations

import csv
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from pathlib import Path

from openpyxl.utils import get_column_letter

from ppa.agents.customer_contracts.columns import is_total_label, matches, synonyms, type_kept
from ppa.agents.customer_contracts.periods import DateSpan, parse_header_period
from ppa.intake.doc_text import norm
from ppa.intake.tables import parse_number
from ppa.intake.units import detect_unit

_MAX_ROW = 500
_MAX_COL = 40
_VALUE_ROLES = ("period", "open", "amount")


@dataclass
class Column:
    index: int
    letter: str
    header: str
    role: str
    span: DateSpan | None = None
    period_kind: str = "none"          # span | stub | none
    period_unverified: bool = False


@dataclass
class DataRow:
    row: int
    customer: str
    sow: str = ""
    type_label: str = ""
    start: date | None = None
    end: date | None = None
    amounts: dict[str, float] = field(default_factory=dict)
    cells: dict[str, str] = field(default_factory=dict)


@dataclass
class TotalRow:
    row: int
    label: str
    amounts: dict[str, float] = field(default_factory=dict)


@dataclass
class OrderTable:
    file: str
    sheet: str
    header_row: int = 0
    columns: list[Column] = field(default_factory=list)
    rows: list[DataRow] = field(default_factory=list)
    totals: list[TotalRow] = field(default_factory=list)
    captions: list[str] = field(default_factory=list)
    unit: str | None = None
    found: bool = False
    layout: str = "rules"
    dropped_type: list[str] = field(default_factory=list)

    def value_columns(self) -> list[Column]:
        periods = [c for c in self.columns if c.role == "period"]
        if periods:
            return periods
        opens = [c for c in self.columns if c.role == "open"]
        if opens:
            return opens
        return [c for c in self.columns if c.role == "amount"]


def quote_in(quote: str, header) -> bool:
    q = norm(quote or "")
    h = norm("" if header is None else str(header))
    return len(q) >= 2 and q in h


def _text(value) -> str:
    if value is None:
        return ""
    if isinstance(value, datetime):
        return value.date().isoformat()
    if isinstance(value, date):
        return value.isoformat()
    return str(value).strip()


def _classify(text, syn: dict, fye: str) -> tuple[str, DateSpan | None, str]:
    if not _text(text):
        return "other", None, "none"
    span, kind = parse_header_period(text, fye)
    if kind in ("span", "stub"):
        return "period", span, kind
    if is_total_label(text, syn["total_labels"]):
        return "total", None, "none"
    if matches(text, syn["amount_open"]):
        return "open", None, "none"
    if matches(text, syn["amount"]):
        return "amount", None, "none"
    if matches(text, syn["customer"]):
        return "customer", None, "none"
    if matches(text, syn["sow"]):
        return "sow", None, "none"
    if matches(text, syn["type"]):
        return "type", None, "none"
    if matches(text, syn["start"]):
        return "start", None, "none"
    if matches(text, syn["end"]):
        return "end", None, "none"
    return "other", None, "none"


def _find_header(grid: list[list], syn: dict, fye: str) -> int | None:
    best, best_score = None, 0
    for r in range(min(25, len(grid))):
        roles = [_classify(c, syn, fye)[0] for c in grid[r]]
        if "customer" not in roles or not any(role in _VALUE_ROLES for role in roles):
            continue
        score = sum(role != "other" for role in roles)
        if score > best_score:
            best, best_score = r, score
    return best


def _parse_date(value) -> date | None:
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    if isinstance(value, (int, float)) and not isinstance(value, bool) and 30000 < value < 80000:
        return date(1899, 12, 30) + timedelta(days=int(value))
    if not isinstance(value, str):
        return None
    text = value.strip()
    for fmt in ("%Y-%m-%d", "%d-%m-%Y", "%d/%m/%Y", "%d %b %Y", "%d %B %Y", "%b %d, %Y", "%B %d, %Y"):
        try:
            return datetime.strptime(text, fmt).date()
        except ValueError:
            continue
    return None


def _blank(row: list) -> bool:
    return all(_text(c) == "" for c in row)


def _build(grid, file, sheet, fye, header_idx: int, columns: list[Column], layout: str, syn: dict) -> OrderTable:
    captions = [_text(c) for r in grid[:header_idx] for c in r if _text(c)]
    header_bits = [_text(c) for c in grid[header_idx] if _text(c)]
    by_role: dict[str, Column] = {}
    for col in columns:
        by_role.setdefault(col.role, col)
    customer = by_role.get("customer")
    value_cols = [c for c in columns if c.role == "period"]
    if not value_cols:
        value_cols = [c for c in columns if c.role == "open"] or [c for c in columns if c.role == "amount"]
    rows: list[DataRow] = []
    totals: list[TotalRow] = []
    dropped: list[str] = []
    blank_run = 0
    type_col = by_role.get("type")
    for offset, raw in enumerate(grid[header_idx + 1:], start=header_idx + 2):
        if _blank(raw):
            blank_run += 1
            if blank_run >= 8 and (rows or totals):
                break
            continue
        blank_run = 0
        label = _text(raw[customer.index]) if customer and customer.index < len(raw) else ""
        if not label:
            for cell in raw:
                if _text(cell) and parse_number(cell) is None and _parse_date(cell) is None:
                    label = _text(cell)
                    break
        amounts, cells = _amounts(raw, value_cols, offset)
        if is_total_label(label, syn["total_labels"]):
            grand = _total_column_amount(raw, columns)
            if grand is not None and not amounts:
                amounts = {"Total": grand}
            elif grand is not None:
                amounts = dict(amounts)
                amounts["Total"] = grand
            totals.append(TotalRow(offset, label, amounts))
            continue
        if type_col and type_col.index < len(raw) and not type_kept(raw[type_col.index], syn["type_keep"]):
            if label:
                dropped.append(label)
            continue
        if not label or not amounts:
            continue
        rows.append(DataRow(
            row=offset, customer=label,
            sow=_at(raw, by_role.get("sow")),
            type_label=_at(raw, type_col),
            start=_parse_date(raw[by_role["start"].index]) if "start" in by_role and by_role["start"].index < len(raw) else None,
            end=_parse_date(raw[by_role["end"].index]) if "end" in by_role and by_role["end"].index < len(raw) else None,
            amounts=amounts, cells=cells))
    return OrderTable(
        file=file, sheet=sheet, header_row=header_idx + 1, columns=columns, rows=rows, totals=totals,
        captions=captions + header_bits, unit=detect_unit(captions + header_bits), found=True, layout=layout,
        dropped_type=dropped)


def _at(raw: list, col: Column | None) -> str:
    if col is None or col.index >= len(raw):
        return ""
    return _text(raw[col.index])


def _amounts(raw: list, cols: list[Column], row_number: int) -> tuple[dict[str, float], dict[str, str]]:
    amounts, cells = {}, {}
    seen: dict[str, int] = {}
    for col in cols:
        if col.index >= len(raw):
            continue
        number = parse_number(raw[col.index])
        if number is None:
            continue
        key = col.header or col.letter
        seen[key] = seen.get(key, 0) + 1
        if seen[key] > 1:
            key = f"{key} ({col.letter})"
        amounts[key] = number
        cells[key] = f"{col.letter}{row_number}"
    return amounts, cells


def _total_column_amount(raw: list, columns: list[Column]) -> float | None:
    for col in columns:
        if col.role == "total" and col.index < len(raw):
            number = parse_number(raw[col.index])
            if number is not None:
                return number
    return None


def _columns_of(header: list, syn: dict, fye: str) -> list[Column]:
    out = []
    for i, cell in enumerate(header):
        role, span, kind = _classify(cell, syn, fye)
        if role == "other" and not _text(cell):
            continue
        out.append(Column(i, get_column_letter(i + 1), _text(cell), role, span, kind))
    return out


def read_grid(grid: list[list], file: str, sheet: str, fye: str) -> OrderTable:
    """Rules only. `found` is false when the customer column or the amount columns are missing."""
    syn = synonyms()
    width = max((len(r) for r in grid), default=0)
    grid = [list(r) + [None] * (width - len(r)) for r in grid]
    header = _find_header(grid, syn, fye)
    if header is None:
        return OrderTable(file=file, sheet=sheet, found=False)
    columns = _columns_of(grid[header], syn, fye)
    if not any(c.role == "customer" for c in columns) or not any(c.role in _VALUE_ROLES for c in columns):
        return OrderTable(file=file, sheet=sheet, found=False)
    return _build(grid, file, sheet, fye, header, columns, "rules", syn)


def read_with_layout(grid: list[list], file: str, sheet: str, fye: str, header_row: int,
                     customer_column: str, amount_columns: list[tuple[str, str]],
                     sow_column: str | None = None, type_column: str | None = None,
                     start_column: str | None = None, end_column: str | None = None) -> OrderTable:
    """Apply a model's column letters. Periods are parsed from the header; a period the model
    names is used only when that text is in the header cell and the header itself has no period."""
    syn = synonyms()
    width = max((len(r) for r in grid), default=0)
    grid = [list(r) + [None] * (width - len(r)) for r in grid]
    idx = header_row - 1
    if idx < 0 or idx >= len(grid):
        return OrderTable(file=file, sheet=sheet, found=False, layout="model")
    header = grid[idx]
    columns: list[Column] = []

    def add(letter: str | None, role: str, period_quote: str = "") -> None:
        if not letter:
            return
        index = _col_index(letter)
        if index is None or index >= len(header):
            return
        cell = header[index]
        span, kind = parse_header_period(cell, fye)
        unverified = False
        if kind == "none" and period_quote:
            if quote_in(period_quote, cell):
                span, kind = parse_header_period(period_quote, fye)
            else:
                unverified = True
        columns.append(Column(index, letter.strip().upper(), _text(cell), role, span,
                              kind if kind in ("span", "stub") else "none", unverified))

    add(customer_column, "customer")
    add(sow_column, "sow")
    add(type_column, "type")
    add(start_column, "start")
    add(end_column, "end")
    for letter, quote in amount_columns:
        add(letter, "amount", quote)
        if columns and columns[-1].role == "amount" and columns[-1].period_kind in ("span", "stub"):
            columns[-1].role = "period"
    if not any(c.role == "customer" for c in columns) or not any(c.role in _VALUE_ROLES for c in columns):
        return OrderTable(file=file, sheet=sheet, found=False, layout="model")
    table = _build(grid, file, sheet, fye, idx, columns, "model", syn)
    table.layout = "model"
    return table


def _col_index(letter: str) -> int | None:
    text = (letter or "").strip().upper()
    if not text.isalpha() or len(text) > 2:
        return None
    n = 0
    for ch in text:
        n = n * 26 + (ord(ch) - 64)
    return n - 1


def total_mismatches(table: OrderTable, tolerance: float = 0.005) -> list[dict]:
    """The sheet's own total against the sum of the customer rows. Above `tolerance` is a miss."""
    if not table.totals:
        return []
    headers = [c.header or c.letter for c in table.value_columns()]
    sums = {h: 0.0 for h in headers}
    for row in table.rows:
        for key, number in row.amounts.items():
            if key in sums:
                sums[key] += number
    out = []
    data_sum = sum(sums.values())
    for total in table.totals:
        for key, number in total.amounts.items():
            actual = data_sum if key == "Total" else sums.get(key)
            if actual is None:
                continue
            denom = max(abs(number), abs(actual), 1e-9)
            if abs(number - actual) / denom > tolerance:
                out.append({"label": total.label, "column": key, "sheet_total": number,
                            "row_sum": actual, "row": total.row})
    return out


def _trim(grid: list[list]) -> list[list]:
    while grid and _blank(grid[-1]):
        grid.pop()
    return grid[:_MAX_ROW]


def _xlsx_grids(path: Path, only: list[str] | None) -> list[tuple[str, list[list]]]:
    from openpyxl import load_workbook
    wb = load_workbook(path, read_only=True, data_only=False)
    try:
        out = []
        for ws in wb.worksheets:
            if only is not None and ws.title not in only:
                continue
            if getattr(ws, "sheet_state", "visible") != "visible":
                continue
            rows = []
            for i, row in enumerate(ws.iter_rows(max_row=_MAX_ROW, max_col=_MAX_COL, values_only=True)):
                rows.append(list(row))
                if i + 1 >= _MAX_ROW:
                    break
            out.append((ws.title, _trim(rows)))
        return out
    finally:
        wb.close()


def _csv_grid(path: Path) -> list[list]:
    text = path.read_text(encoding="utf-8-sig", errors="replace")
    return _trim([row for row in csv.reader(text.splitlines())])


def sheet_grids(path: Path, only: list[str] | None = None) -> list[tuple[str, list[list]]]:
    """(sheet name, grid) for each visible sheet. `only` limits which sheets."""
    ext = path.suffix.lower()
    if ext == ".csv":
        return [(path.stem, _csv_grid(path))]
    if ext == ".xls":
        return _xls_grids(path, only)
    return _xlsx_grids(path, only)


def _xls_grids(path: Path, only: list[str] | None) -> list[tuple[str, list[list]]]:
    import xlrd
    book = xlrd.open_workbook(str(path))
    out = []
    for ws in book.sheets():
        if only is not None and ws.name not in only:
            continue
        if ws.visibility != 0:
            continue
        rows = []
        for r in range(min(ws.nrows, _MAX_ROW)):
            row = []
            for c in range(min(ws.ncols, _MAX_COL)):
                cell = ws.cell(r, c)
                value = cell.value
                if cell.ctype == xlrd.XL_CELL_DATE:
                    value = datetime(*xlrd.xldate_as_tuple(value, book.datemode))
                elif cell.ctype == xlrd.XL_CELL_NUMBER and value == int(value):
                    value = int(value)
                row.append(value if value != "" else None)
            rows.append(row)
        out.append((ws.name, _trim(rows)))
    return out


def read_book(path: Path, file_name: str, fye: str, only: list[str] | None = None) -> list[OrderTable]:
    tables = []
    for sheet, grid in sheet_grids(path, only):
        tables.append(read_grid(grid, file_name, sheet, fye))
    return tables
