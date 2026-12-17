"""Read a customer-wise revenue file, any layout, into one row per customer label with yearly revenue.

Rules first; the agent calls the model (role `mapping`, schema LayoutGuess) only when these rules find no
customer column or no year columns, and checks the answer by parsing it here (`read_with_layout`).

Layouts recognised
  * wide:      one row per customer, one column per year ("FY21", "2021-22", "Mar-22", 2022)
  * long:      customer, period (year, month or date), amount; months are summed into fiscal years
  * per sheet: one sheet per year (sheet name is the period), customer and one amount column
Several sheets of the same kind (by segment, by region) are stacked; each row keeps its sheet.

Row and sheet handling (decided from the figures, never from a label or sheet name)
  * blank rows, and text rows with no figure in any year column (headings, footnotes): not read, logged
  * a row whose figures equal, in every year, the sum of a run of two or more rows directly above it
    (a subtotal, a grand total), the sum of the subtotals above it, or the sum of a group of other rows
    sharing a value in another column (a region line): not read, logged with the rows it adds up
  * long layouts: a row with no month or year cannot be placed in a year and is not read (it is logged
    with whether it equals the run above); a row with a period whose amount equals the run of rows of the
    same period above it is a period total when the file repeats that pattern
  * a sheet that presents the same revenue as another sheet (per-year totals equal, or its rows are sums
    of groups of the other sheet's rows, or the same customers and years twice): the coarser presentation
    is not read, logged with the evidence
  * when the evidence is not conclusive (a label that reads like a total but figures that add up to
    nothing, a row with figures but no name, a single period-total match), the reader keeps a default and
    lists the item in `ambiguous`; the agent asks one question per file
  * credit notes and adjustments: label says credit note / CN / adjustment / discount / rebate: kept as
    their own rows, flagged, never netted into a customer
The same label repeated within a layout (a long file, or one sheet per year) is assembled into one row:
that is reading, not merging. Different labels are never combined here (ppa.intake.names decides that).

Nothing is converted here: values stay in the file's unit, which is reported with how it was found.
"""
from __future__ import annotations

import csv
import re
from dataclasses import dataclass, field
from datetime import date, datetime
from pathlib import Path

from ppa.intake import columns, units
from ppa.intake.periods import parse_period

TOTAL_START = re.compile(r"^\s*(sub\s*-?\s*total|grand\s*total)\b", re.I)
TOTAL_END = re.compile(r"\btotal\s*[:.)]?\s*$", re.I)
TOTAL_WORD = re.compile(r"^\s*total\b(.*)$", re.I)
TOTAL_REST = {"revenue", "sales", "turnover", "income", "amount", "customers", "customer", "domestic", "export",
              "exports", "others", "other", "of", "for", "all", "value", "billing", "net", "gross"}
LEGAL_HINT = re.compile(r"\b(pvt|private|ltd|limited|llp|inc|llc|gmbh|plc|co|corp|corporation|company)\b", re.I)
# credit notes and adjustment lines: label only. A customer with a negative year is not a credit note.
CREDIT_RE = re.compile(r"\bcredit\s*notes?\b|\bc\s*/\s*n\b|^\s*cn\s*[-:#/(]|\bcn\s+adjust|\badjustments?\b|"
                       r"\brebates?\b|\bsales\s+returns?\b", re.I)
PART_YEAR = re.compile(r"\b(\d{1,2}\s*m(?:onths?)?|h[12]|q[1-4]|ytd|ltm|ttm|ytg|half|quarter)\b", re.I)
CUSTOMER_HEAD = re.compile(r"\b(customer|client|party|account|buyer|name|debtor)s?\b", re.I)
PERIOD_HEAD = re.compile(r"\b(year|fy|month|period|date)\b", re.I)
YEAR_HEAD = re.compile(r"\b(year|fy)\b", re.I)
MONTH_HEAD = re.compile(r"\bmonth\b", re.I)
AMOUNT_HEAD = re.compile(r"\b(revenue|sales|amount|value|turnover|billing|invoice|net)\b", re.I)
NOT_AMOUNT = re.compile(r"\b(no|nos|number|num|id|code|date|month|year|qty|quantity|count|ref)\b|#", re.I)
ID_HEAD = re.compile(r"\b(gstin|gst|pan|tax\s*id|vat|customer\s*code|cust\s*code|client\s*code|code)\b", re.I)
# a currency column (one code per row), the rate that converts it, and an amount column already converted
CCY_HEAD = re.compile(r"^\s*(?:billing\s+|invoice\s+|txn\s+)?(?:ccy|curr\.?|currency)(?:\s+code)?\s*$", re.I)
RATE_HEAD = re.compile(r"\b(?:fx|exchange|conversion)\s*rate\b", re.I)
_CUR_WORD = r"(inr|rs\.?|₹|rupees?|usd|us\$|\$|eur|€|gbp|£|aed|sgd|jpy|aud|cad|chf|zar)"
PER_RATE = re.compile(_CUR_WORD + r"\s*(?:per|/)\s*(?:1\s*)?" + _CUR_WORD, re.I)
CONVERTED_HEAD = re.compile(r"@|\bconverted\b|\bequivalent\b", re.I)
_CURRENCY = {"rs": "INR", "₹": "INR", "rupee": "INR", "rupees": "INR", "us$": "USD", "$": "USD", "€": "EUR",
             "£": "GBP"}
# the company's own revenue, printed under the list for comparison: not a customer
REPORTED = re.compile(r"^\s*(?:(?:reported|audited)\b.*\b(?:revenue|turnover|sales)\b|(?:total\s+|consolidated\s+|"
                      r"standalone\s+)*revenue from operations\b|(?:revenue|turnover|sales)\s+as per\b|"
                      r"as per (?:the )?(?:books|p\s*&\s*l|financial)|(?:gap|difference|unreconciled)\s*(?:\(|$))", re.I)
SNO_HEAD = re.compile(r"^\s*(s\.?\s*no\.?|sr\.?\s*no\.?|sl\.?\s*no\.?|#|no\.?)\s*$", re.I)


@dataclass
class CustomerRow:
    name: str
    values: dict[int, float]                 # fiscal year -> amount, file unit
    file: str
    sheet: str | None
    cells: dict[int, str] = field(default_factory=dict)   # fiscal year -> cell or row reference
    row: int | None = None                   # first source row (1-based)
    flag: str | None = None                  # "credit_note" when kept as an adjustment line
    ident: str | None = None
    n_rows: int = 1                          # source rows assembled into this row (long layouts: invoices)
    attrs: dict[str, str] = field(default_factory=dict)   # other text columns (region, segment), header -> value
    # fiscal year -> every cell added into that year's figure, as (sheet, cell, factor to the file's unit). Filled
    # where several cells make one figure (a reading plan adds a customer's rows); otherwise `cells` says it
    parts: dict[int, list[tuple[str | None, str, float]]] = field(default_factory=dict)


@dataclass
class Dropped:
    file: str
    sheet: str | None
    row: int
    label: str
    reason: str


@dataclass
class CustomerRead:
    file: str
    rows: list[CustomerRow] = field(default_factory=list)
    years: list[int] = field(default_factory=list)
    unit: str | None = None                  # from a caption; None = not stated
    unit_basis: str = ""
    layout: str = ""                         # wide | long | per_sheet | mixed
    dropped: list[Dropped] = field(default_factory=list)
    blank_rows: int = 0
    notes: list[str] = field(default_factory=list)
    found: bool = False                      # a customer column and periods were found
    # inclusion decisions the figures did not settle: {sheet, row, label, default: kept|excluded, evidence}
    ambiguous: list[dict] = field(default_factory=list)
    held: list[CustomerRow] = field(default_factory=list)  # rows excluded by default, includable on answer
    sheets_excluded: list[dict] = field(default_factory=list)   # {sheet, evidence, ambiguous}
    # two amount columns a year and no word on which is net of tax: [(heading, total of the latest year)]
    amount_options: list[tuple[str, float]] = field(default_factory=list)
    no_rate: list[str] = field(default_factory=list)       # row currencies with no exchange rate in the file


# ----------------------------------------------------------------------------- loading
def load_grids(path: Path) -> dict[str, list[list]]:
    """sheet name -> rows of cell values (values, not formulas). CSV gives one sheet named after the file."""
    suffix = path.suffix.lower()
    if suffix == ".csv":
        for enc in ("utf-8-sig", "cp1252"):
            try:
                with path.open(newline="", encoding=enc) as fh:
                    rows = [[_csv_cell(c) for c in r] for r in csv.reader(fh)]
                return {path.stem: rows}
            except UnicodeDecodeError:
                continue
        raise ValueError(f"cannot decode {path.name}")
    if suffix == ".xls":
        import xlrd
        book = xlrd.open_workbook(str(path))
        out = {}
        for sh in book.sheets():
            if sh.visibility:
                continue
            out[sh.name] = [[_xls_cell(sh.cell(r, c), book.datemode) for c in range(sh.ncols)]
                            for r in range(sh.nrows)]
        return out
    from openpyxl import load_workbook
    wb = load_workbook(path, data_only=True, read_only=True)
    out = {}
    for ws in wb.worksheets:
        if ws.sheet_state != "visible":
            continue
        out[ws.title] = [list(r) for r in ws.iter_rows(values_only=True)]
    wb.close()
    _typed_sums(path, out)
    return out


_TYPED_SUM = re.compile(r"=\s*[-+(]*\s*\d+(?:\.\d+)?(?:\s*[-+*/]\s*[(]*\s*\d+(?:\.\d+)?\s*[)]*)*\s*")


def _typed_sums(path: Path, grids: dict[str, list[list]]) -> None:
    """A figure typed as arithmetic (=155+20) has no stored result when the file was not last saved by Excel.
    Those cells come back empty above; work them out here. Only numbers and + - * / ( ) are taken."""
    from openpyxl import load_workbook
    wb = load_workbook(path, read_only=True)
    try:
        for ws in wb.worksheets:
            grid = grids.get(ws.title)
            if grid is None:
                continue
            for r, row in enumerate(ws.iter_rows(values_only=True)):
                for c, v in enumerate(row):
                    if (isinstance(v, str) and r < len(grid) and c < len(grid[r]) and grid[r][c] is None
                            and _TYPED_SUM.fullmatch(v)):
                        try:
                            grid[r][c] = eval(compile(v[1:], "<cell>", "eval"), {"__builtins__": {}}, {})
                        except (SyntaxError, ZeroDivisionError, TypeError):
                            pass
    finally:
        wb.close()


def _csv_cell(s: str):
    t = s.strip()
    if t == "":
        return None
    m = re.fullmatch(r"(\d{4})-(\d{2})-(\d{2})(?:[ T][\d:.]+)?", t)       # ISO date, as a date
    if m:
        try:
            return datetime(int(m.group(1)), int(m.group(2)), int(m.group(3)))
        except ValueError:
            pass
    n = parse_number(t)
    return n if n is not None else t


def _xls_cell(cell, datemode):
    import xlrd
    if cell.ctype in (xlrd.XL_CELL_EMPTY, xlrd.XL_CELL_BLANK):
        return None
    if cell.ctype == xlrd.XL_CELL_DATE:
        return datetime(*xlrd.xldate_as_tuple(cell.value, datemode))
    return cell.value


def parse_number(v) -> float | None:
    """1,234.5 / (1,234.5) / -1234 / '1,23,456' (Indian grouping) / '-' as zero is NOT assumed."""
    if isinstance(v, bool):
        return None
    if isinstance(v, (int, float)):
        return float(v)
    if not isinstance(v, str):
        return None
    t = v.strip().replace("−", "-")
    t = re.sub(r"^(₹|rs\.?|inr|\$|usd|€|eur|£|gbp)\s*", "", t, flags=re.I)
    neg = t.startswith("(") and t.endswith(")")
    t = t.strip("()").replace(",", "").strip()
    if t.endswith("-") and t[:-1].replace(".", "", 1).isdigit():
        t, neg = t[:-1], True
    if not re.fullmatch(r"-?\d+(\.\d+)?", t):
        return None
    n = float(t)
    return -n if neg else n


def _text(v) -> str:
    if v is None:
        return ""
    if isinstance(v, float) and v.is_integer():
        return str(int(v))
    return str(v).strip()


def _period_of_header(v, fye_month: int):
    if isinstance(v, (int, float)) and not isinstance(v, bool) and not (1990 < v < 2100):
        return None
    p = parse_period(v, fye_month)
    if p is None and isinstance(v, str) and len(v) <= 40:
        m = re.search(r"\bcy\s*'?(\d{4})\b", v, re.I)          # "CY2025 amount": the year it is labelled with
        return int(m.group(1)) if m else None
    return p.fy if p else None


def _currency(v) -> str | None:
    t = _text(v).lower().strip(" .")
    if not t:
        return None
    return _CURRENCY.get(t) or (t.upper() if re.fullmatch(r"[a-z]{3}", t) else None)


def _numbers_below(grid, hrow: int, c: int) -> int:
    return sum(1 for row in grid[hrow + 1:] if c < len(row) and parse_number(row[c]) is not None)


def _number(v) -> bool:
    return parse_number(v) is not None


def _heads(grid, hrow: int, cols) -> dict[int, str]:
    first = min(cols, default=0)
    return {c: columns.heading(grid, hrow, c, first, _number) for c in cols}


def _amount_options(grid, hrow: int, cols: dict[int, int]) -> list[tuple[str, float]]:
    """The amount columns of the latest year, when the headings leave more than one and do not say which is net of
    tax. A billed and a converted amount are not such a choice: the currency column settles it."""
    heads = _heads(grid, hrow, cols)
    fy = max(cols.values(), default=None)
    cs = columns.money_columns([c for c, y in cols.items() if y == fy], heads)
    if len(cs) < 2 or any(CONVERTED_HEAD.search(heads[c]) for c in cs):
        return []
    sums = [sum(parse_number(r[c]) or 0.0 for r in grid[hrow + 1:] if c < len(r) and parse_number(r[c]) is not None)
            for c in cs]
    if min(_numbers_below(grid, hrow, c) for c in cs) == 0 or all(_close(sums[0], x) for x in sums[1:]):
        return []
    return [(heads[c], x) for c, x in zip(cs, sums)]


def _best_columns(grid, hrow: int, cols: dict[int, int], mixed: bool, nth: int | None = None) -> dict[int, int]:
    """One column per year. A year can have two: the amount as billed and the same amount converted. The first
    is used unless it is mostly empty; in a file with a currency column, the converted one when it is filled."""
    by_year: dict[int, list[int]] = {}
    for c, fy in cols.items():
        by_year.setdefault(fy, []).append(c)
    out = {}
    heads = _heads(grid, hrow, cols)
    for fy, cs in by_year.items():
        cs = columns.money_columns(cs, heads)       # never a quantity; net of tax before gross
        if not cs:
            continue
        n = {c: _numbers_below(grid, hrow, c) for c in cs}
        top = max(n.values())
        pick = next((c for c in cs if n[c] >= 0.5 * top), cs[0])
        if mixed:
            pick = next((c for c in cs if CONVERTED_HEAD.search(_text(grid[hrow][c])) and n[c] >= 0.9 * top), pick)
        if nth is not None and nth < len(cs):
            pick = cs[nth]                           # the consultant's answer
        out[pick] = fy
    return dict(sorted(out.items()))


def _rates(grid, hrow: int, cols, home: str) -> dict[tuple[int, str], float]:
    """(amount column, currency) -> units of `home` per one unit, from a line above the header such as
    "INR per 1 USD: 83.1". The rate above the amount column is used, else the nearest one on that line."""
    out: dict[tuple[int, str], float] = {}
    for row in grid[:hrow]:
        m = next((m for v in row if isinstance(v, str) and (m := PER_RATE.search(v))), None)
        if not m:
            continue
        a, b = _currency(m.group(1)), _currency(m.group(2))
        nums = {c: n for c, v in enumerate(row) if (n := parse_number(v)) and n > 0}
        if not nums or home not in (a, b) or a == b:
            continue
        for c in cols:
            n = nums.get(c) or nums[min(nums, key=lambda k: (abs(k - c), k))]
            out[(c, b if a == home else a)] = n if a == home else 1 / n
    return out


def _in_one_currency(grid, hrow: int, ycols, ccol: int, read: "CustomerRead", home: str, fx: float | None):
    """The grid with every amount in `home`, when a column states each row's currency. An amount whose
    currency has no rate is left out and the currency recorded: dollars are never added as rupees."""
    head = grid[hrow]
    cur_col = next((c for c, v in enumerate(head) if isinstance(v, str) and CCY_HEAD.match(v)), None)
    if cur_col is None:
        return grid
    rate_col = next((c for c, v in enumerate(head) if isinstance(v, str) and RATE_HEAD.search(v)
                     and c not in ycols and not CONVERTED_HEAD.search(v)), None)
    rates = _rates(grid, hrow, ycols, home)
    out = [list(r) for r in grid]
    for row in out[hrow + 1:]:
        cur = _currency(row[cur_col]) if cur_col < len(row) else None
        label = _text(row[ccol]) if ccol < len(row) else ""
        for c in ycols:
            n = parse_number(row[c]) if c < len(row) else None
            if n is None or CONVERTED_HEAD.search(_text(head[c])):
                continue
            if cur is None:
                if _is_total(label):
                    row[c] = None                        # a total of an amount column that mixes currencies
                continue
            if cur == home or n == 0:
                continue
            per_row = parse_number(row[rate_col]) if rate_col is not None and rate_col < len(row) else None
            rate = per_row or rates.get((c, cur)) or fx
            if rate:
                row[c] = n * rate
            else:
                row[c] = None
                if cur not in read.no_rate:
                    read.no_rate.append(cur)
    return out


# ----------------------------------------------------------------------------- layouts
def _unit_from(texts: list[str]) -> str | None:
    return units.detect_unit([t for t in texts if t])


def _find_wide(grid: list[list], fye_month: int, nth: int | None = None, options: list | None = None):
    """(header row index, {col: fy}, [skipped headers]) with at least two distinct full actual years, best in
    the first 30 rows. Part-year (9M, H1, Q1, YTD) and budget / projected columns are skipped, not read."""
    best = (None, {}, [])
    for r, row in enumerate(grid[:30]):
        cols, skipped = {}, []
        for c, v in enumerate(row):
            if v is None or (isinstance(v, str) and re.search(r"%|growth|share|change|cagr", v, re.I)):
                continue
            fy = _period_of_header(v, fye_month)
            if not fy:
                continue
            p = parse_period(v, fye_month)
            if c in cols:
                continue
            if isinstance(v, str) and (PART_YEAR.search(v) or (p and p.kind == "E")):
                skipped.append(_text(v))
                continue
            cols[c] = fy
        # a header's year cells head columns of amounts; a data row whose cells merely contain years (an
        # invoice number "INV/2024-25/001", a Year column) heads columns of more periods and text
        cols = columns.spread(grid, r, cols, _number, lambda v: bool(_period_of_header(v, fye_month)))
        cols = {c: fy for c, fy in cols.items() if _heads_amounts(grid, r, c, fye_month)}
        if len(set(cols.values())) >= 2 and len(set(cols.values())) > len(best[1]):
            mixed = any(isinstance(v, str) and CCY_HEAD.match(v) for v in row)
            picked = _best_columns(grid, r, cols, mixed, nth)
            if picked:
                if options is not None:
                    options[:] = [] if mixed else _amount_options(grid, r, cols)
                best = (r, picked, skipped)
    return best


def _heads_amounts(grid, r: int, c: int, fye_month: int) -> bool:
    """True unless the cells below (r, c) are mostly periods or text: then (r, c) is data, not a header."""
    below = [row[c] for row in grid[r + 1:r + 41] if c < len(row) and row[c] is not None and _text(row[c])]
    if not below:
        return True
    periodic = sum(1 for v in below if _period_of_header(v, fye_month) or
                   (isinstance(v, str) and parse_number(v) is None and not NIL.match(v)))
    return periodic < 0.5 * len(below)


def _customer_col(grid: list[list], hrow: int, exclude: set[int]) -> int | None:
    """The text column with the most distinct values and few numbers below the header."""
    head = grid[hrow] if hrow is not None and hrow < len(grid) else []
    width = max((len(r) for r in grid), default=0)
    best, best_score = None, 0.0
    for c in range(width):
        if c in exclude:
            continue
        h = _text(head[c]) if c < len(head) else ""
        if SNO_HEAD.match(h) or (ID_HEAD.search(h) and not CUSTOMER_HEAD.search(h.replace("code", ""))):
            continue
        vals = [r[c] for r in grid[hrow + 1:] if c < len(r) and r[c] is not None]
        if not vals:
            continue
        texts = [v for v in vals if isinstance(v, str) and parse_number(v) is None]
        if len(texts) < 0.6 * len(vals):
            continue
        # a column headed as customer names wins over any other text column (an invoice or document number
        # column has more distinct values but names no customer)
        score = len(set(t.lower() for t in texts)) + (1e9 if CUSTOMER_HEAD.search(h) else 0)
        if score > best_score:
            best, best_score = c, score
    return best


def _id_col(head: list, exclude: set[int]) -> int | None:
    for c, v in enumerate(head):
        if c not in exclude and isinstance(v, str) and ID_HEAD.search(v):
            return c
    return None


def _is_total(label: str) -> bool:
    """A label that reads like a total. Used only as a hint: such a row is excluded only when its figures add
    up; when they do not, the row is kept and listed as ambiguous for the consultant."""
    if TOTAL_START.search(label) or TOTAL_END.search(label):
        return True
    m = TOTAL_WORD.match(label)
    if not m or LEGAL_HINT.search(label):
        return False
    rest = re.sub(r"[^a-z ]", " ", m.group(1).lower()).split()
    return all(w in TOTAL_REST or len(w) <= 1 for w in rest)


def _is_credit(label: str) -> bool:
    return bool(CREDIT_RE.search(label)) and not (LEGAL_HINT.search(label) and not re.search(r"credit\s*note", label, re.I))


NIL = re.compile(r"^\s*(-+|–|—|nil|n\.?a\.?)\s*$", re.I)


def _tol(v: float, k: int) -> float:
    """Tolerance for "equals the sum of k rows": rounding of k printed figures, or a relative 1e-6."""
    return max(1e-6 * abs(v), 0.0051 * min(k, 200), 1e-9)


def _vec(row: CustomerRow, years) -> list[float]:
    return [row.values.get(y, 0.0) for y in years]


def _equal(v: list[float], w: list[float], k: int) -> bool:
    return any(abs(x) > 1e-12 for x in v) and all(abs(x - y) <= _tol(x, k) for x, y in zip(v, w))


def _filled(row) -> int:
    return sum(1 for v in row if v is not None and _text(v))


class _Prefix:
    """Running sums of the rows read so far, so "rows s..n-1 add up to v" costs one subtraction per year."""
    def __init__(self, m: int):
        self.p = [[0.0] * m]

    def add(self, vec: list[float]) -> None:
        self.p.append([a + b for a, b in zip(self.p[-1], vec)])

    def run(self, s_: int, e: int | None = None) -> list[float]:
        e = len(self.p) - 1 if e is None else e
        return [b - a for a, b in zip(self.p[s_], self.p[e])]


def _match(v: list[float], pre: _Prefix, starts, n: int) -> int | None:
    """The latest start s in `starts` with rows s..n-1 (two or more) summing to v in every year."""
    for s_ in sorted({x for x in starts if 0 <= x <= n - 2}, reverse=True):
        if _equal(v, pre.run(s_), n - s_):
            return s_
    return None


def _near_sum(v: list[float], pre: _Prefix, starts, n: int, within: float = 0.02) -> tuple[int, float] | None:
    """(k, largest relative gap) when v is within `within` of the sum of rows s..n-1 (three or more) for a start
    in `starts`, in every year with figures, without being equal: a total that does not quite add up (a hidden
    or rounded row), or a customer as large as everything above it, which is rare."""
    for s_ in sorted(set(starts)):
        k = n - s_
        if k < 3:
            continue
        tot = pre.run(s_)
        gaps = [abs(a - b) / abs(b) for a, b in zip(v, tot) if abs(b) > 1e-9]
        if gaps and max(gaps) <= within:
            return k, max(gaps)
    return None


def _group_sums(rows: list[CustomerRow], years):
    """{(column, value): (summed vector, row count)} for every other text column."""
    out: dict[tuple[str, str], tuple[list[float], int]] = {}
    for r in rows:
        for col, val in r.attrs.items():
            k = (col, val)
            vec, n = out.get(k, ([0.0] * len(years), 0))
            out[k] = ([a + b for a, b in zip(vec, _vec(r, years))], n + 1)
    return out


STRONG_K = 10          # a sum of this many rows is not a coincidence whatever the layout


def _rows_wide(grid, sheet, file, hrow, ycols, ccol, idcol, read: CustomerRead) -> list[CustomerRow]:
    """A row is read as a total only when its figures equal a sum of three or more rows AND the layout agrees:
    it closes its block (a blank row, a heading or the end follows), it has fewer filled cells than a customer
    row (no serial number, no code), or it sums ten rows or more. A match on two rows, or without that
    agreement, is kept as a customer and listed as ambiguous: round figures add up by chance."""
    from openpyxl.utils import get_column_letter
    years = sorted(set(ycols.values()))
    head = grid[hrow] if hrow < len(grid) else []
    width = max((len(r) for r in grid[hrow:]), default=0)
    attr_cols = {}
    for c in range(width):
        h = _text(head[c]) if c < len(head) else ""
        if c in ycols or c == ccol or c == idcol or not h or SNO_HEAD.match(h):
            continue
        vals = [grid[r][c] for r in range(hrow + 1, len(grid)) if c < len(grid[r]) and grid[r][c] is not None]
        if vals and sum(1 for x in vals if isinstance(x, str) and parse_number(x) is None) >= 0.8 * len(vals):
            attr_cols[c] = h

    # pass 1: what each row is
    entries = []                         # ("gap", r, label) | ("row", CustomerRow, filled)
    for r in range(hrow + 1, len(grid)):
        row = grid[r]
        label = _text(row[ccol]) if ccol < len(row) else ""
        vals, cells, nil = {}, {}, False
        for c, fy in ycols.items():
            raw = row[c] if c < len(row) else None
            n = parse_number(raw)
            if n is not None:
                vals[fy] = n
                cells[fy] = f"{get_column_letter(c + 1)}{r + 1}"
            elif isinstance(raw, str) and NIL.match(raw):
                nil = True
        if not label and not vals:
            if any(v is not None and _text(v) for v in row):
                read.dropped.append(Dropped(file, sheet, r + 1, "", "no customer name and no figures"))
            else:
                read.blank_rows += 1
            entries.append(("gap", r, label))
            continue
        if label and REPORTED.search(label) and not LEGAL_HINT.search(label):
            read.dropped.append(Dropped(file, sheet, r + 1, label, "the company's own revenue, not a customer"))
            entries.append(("gap", r, label))
            continue
        if not vals and not nil:
            read.dropped.append(Dropped(file, sheet, r + 1, label, "no figure in any year column (a heading or note)"))
            entries.append(("gap", r, label))
            continue
        cr = CustomerRow(name=label, values=vals, file=file, sheet=sheet, cells=cells, row=r + 1,
                         flag="credit_note" if label and _is_credit(label) else None,
                         ident=_text(row[idcol]) if idcol is not None and idcol < len(row) and row[idcol] else None,
                         attrs={h: _text(row[c]) if c < len(row) else "" for c, h in attr_cols.items()})
        entries.append(("row", cr, _filled(row)))
    fills = sorted(e[2] for e in entries if e[0] == "row")
    typical = fills[len(fills) // 2] if fills else 0

    def where(rows_):
        return f"rows {rows_[0].row}-{rows_[-1].row}" if len(rows_) > 1 else f"row {rows_[0].row}"

    def ambiguous_kept(cr, why):
        read.ambiguous.append({"sheet": sheet, "row": cr.row, "label": cr.name, "default": "kept", "evidence": why})

    # pass 2: totals of the rows above
    details: list[CustomerRow] = []
    block_of: list[int] = []
    subtotals: list[CustomerRow] = []
    pre, spre = _Prefix(len(years)), _Prefix(len(years))
    starts = {0}
    block_start, sub_start, block_id = 0, 0, 0
    for i, e in enumerate(entries):
        if e[0] == "gap":
            block_start, block_id = len(details), block_id + 1
            starts.add(block_start)
            continue
        cr, filled = e[1], e[2]
        v = _vec(cr, years)
        closes = i + 1 >= len(entries) or entries[i + 1][0] == "gap"
        strong_layout = closes or filled < typical
        n = len(details)
        s_ = _match(v, pre, starts | {block_start}, n)
        if s_ is not None and n - s_ >= 3 and (strong_layout or n - s_ >= STRONG_K):
            read.dropped.append(Dropped(file, sheet, cr.row, cr.name,
                                        f"equals the sum of the {n - s_} rows above it ({where(details[s_:])})"))
            subtotals.append(cr)
            spre.add(v)
            block_start, block_id = len(details), block_id + 1
            starts.add(block_start)
            continue
        t_ = _match(v, spre, range(sub_start, len(subtotals)), len(subtotals)) if len(subtotals) >= 2 else None
        if t_ is not None and (strong_layout or len(subtotals) - t_ >= 3):
            read.dropped.append(Dropped(file, sheet, cr.row, cr.name, f"equals the sum of the "
                                        f"{len(subtotals) - t_} totals above it ({where(subtotals[t_:])})"))
            subtotals.append(cr)
            spre.add(v)
            sub_start = len(subtotals)
            block_start, block_id = len(details), block_id + 1
            starts.add(block_start)
            continue
        near = _near_sum(v, pre, {block_start, 0}, n)
        if near and strong_layout:
            read.ambiguous.append({"sheet": sheet, "row": cr.row, "label": cr.name, "default": "excluded",
                                   "evidence": f"its figures are within {near[1]:.1%} of the sum of the {near[0]} "
                                               f"rows above it, but not equal"})
            cr.name = cr.name or f"(no name, row {cr.row})"
            read.held.append(cr)
            continue
        if not cr.name:
            read.ambiguous.append({"sheet": sheet, "row": cr.row, "label": "", "default": "excluded",
                                   "evidence": "figures with no customer name that do not add up to rows above"})
            cr.name = f"(no name, row {cr.row})"
            read.held.append(cr)
            continue
        if s_ is not None:
            ambiguous_kept(cr, f"its figures equal the sum of the {n - s_} rows above it, but the layout does not "
                               f"mark it as a total")
        elif _is_total(cr.name):
            ambiguous_kept(cr, "reads like a total, but its figures are not the sum of any rows above")
        details.append(cr)
        block_of.append(block_id)
        pre.add(v)

    # pass 3: a total placed above its rows (the rest of its block adds up to it)
    if details:
        drop = set()
        ends: dict[int, int] = {}
        for j, b in enumerate(block_of):
            ends[b] = j
        for j, d in enumerate(details):
            end = ends[block_of[j]]
            k = end - j
            if k < 3 or (j > 0 and block_of[j - 1] == block_of[j] and k < STRONG_K):
                continue                     # only the first row of a block, or a sum of ten rows or more
            if _equal(_vec(d, years), pre.run(j + 1, end + 1), k):
                drop.add(j)
                read.dropped.append(Dropped(file, sheet, d.row, d.name, f"equals the sum of the {k} rows below it "
                                            f"({where(details[j + 1:end + 1])})"))
        if drop:
            read.ambiguous = [a for a in read.ambiguous if not (a["sheet"] == sheet and a["row"] in
                                                                 {details[j].row for j in drop})]
            details = [d for j, d in enumerate(details) if j not in drop]

    # a line equal to the sum of a group of other rows sharing a value in another column (a region line)
    if attr_cols and len(details) >= 3 and len(years) >= 2:
        groups = _group_sums(details, years)
        keep = []
        for d in details:
            v = _vec(d, years)
            hit = next(((col, val, n) for (col, val), (vec, n) in groups.items()
                        if n >= 2 and d.attrs.get(col, "") != val and sum(1 for x in vec if abs(x) > 1e-12) >= 2
                        and _equal(v, vec, n)), None)
            if hit:
                read.dropped.append(Dropped(file, sheet, d.row, d.name, f"equals the sum of the {hit[2]} rows whose "
                                            f"{hit[0]} is '{hit[1] or '(blank)'}'"))
            else:
                keep.append(d)
        details = keep
    return details


def _looks_like_name(label: str) -> bool:
    return bool(re.search(r"[A-Za-z]", label)) and len(label) <= 300


def _find_long(grid, fye_month: int):
    """(header row, customer col, period col, amount col) for a long layout, else None."""
    for r, row in enumerate(grid[:30]):
        heads = [_text(v) for v in row]
        if sum(1 for h in heads if h) < 3:
            continue
        mcol = next((c for c, h in enumerate(heads) if MONTH_HEAD.search(h)), None)
        ycol = next((c for c, h in enumerate(heads) if YEAR_HEAD.search(h) and c != mcol), None)
        if mcol is not None and ycol is not None:
            pcol = (mcol, ycol)                        # a Month column and a Year column
        else:
            pcol = next((c for c, h in enumerate(heads) if PERIOD_HEAD.search(h)), None)
        pcols = set(pcol) if isinstance(pcol, tuple) else {pcol}
        body = grid[r + 1:r + 41]
        acol = next((c for c, h in enumerate(heads) if AMOUNT_HEAD.search(h) and c not in pcols
                     and not NOT_AMOUNT.search(h) and _mostly_numeric(body, c)), None)
        if pcol is None or acol is None:
            continue
        parsed = [_period_cell(b, pcol, fye_month) for b in body if any(c < len(b) and b[c] is not None for c in pcols)]
        if not parsed or sum(1 for p in parsed if p) < 0.8 * len(parsed):
            continue
        ccol = _customer_col(grid, r, pcols | {acol})
        if ccol is None:
            continue
        return r, ccol, pcol, acol
    return None


def _mostly_numeric(body, c) -> bool:
    vals = [b[c] for b in body if c < len(b) and b[c] is not None]
    return bool(vals) and sum(1 for v in vals if parse_number(v) is not None) >= 0.8 * len(vals)


def _period_cell(row, pcol, fye_month):
    """The fiscal year of one long-layout row. pcol is a column, or (month column, year column): a fiscal
    year label in the year column ("FY22", "2021-22") is used as it is; a plain year is a calendar year,
    combined with the month."""
    if not isinstance(pcol, tuple):
        return parse_period(row[pcol], fye_month) if pcol < len(row) and row[pcol] is not None else None
    m, y = pcol
    mv = row[m] if m < len(row) else None
    yv = row[y] if y < len(row) else None
    if isinstance(yv, str) and re.search(r"fy|[-/–]", yv, re.I):
        return parse_period(yv, fye_month)
    if isinstance(mv, (datetime, date)):
        return parse_period(mv, fye_month)
    if mv is None or yv is None:
        return None
    if isinstance(mv, str) and re.search(r"\d{2,4}", mv):
        return parse_period(mv, fye_month)
    yn = parse_number(yv)
    if yn is None:
        return None
    mon = mv if isinstance(mv, str) else ["jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov",
                                          "dec"][int(mv) - 1] if isinstance(mv, (int, float)) and 1 <= int(mv) <= 12 else None
    return parse_period(f"{mon} {int(yn)}", fye_month) if mon else None


def _period_key(row, pcol) -> str:
    cols = pcol if isinstance(pcol, tuple) else (pcol,)
    return "|".join(_text(row[c]) if c < len(row) else "" for c in cols)


def _rows_long(grid, sheet, file, hrow, ccol, pcol, acol, idcol, fye_month, read: CustomerRead):
    """One row per invoice or customer-period. Rows are classified from their content first (see the module
    docstring), then assembled per label."""
    pcols = set(pcol) if isinstance(pcol, tuple) else {pcol}
    head = grid[hrow] if hrow < len(grid) else []
    attr_cols = {c: _text(h) for c, h in enumerate(head) if _text(h) and c not in pcols | {ccol, acol, idcol}
                 and not SNO_HEAD.match(_text(h)) and not NOT_AMOUNT.search(_text(h))}
    attr_cols = {c: h for c, h in attr_cols.items()
                 if sum(1 for r in grid[hrow + 1:hrow + 201] if c < len(r) and isinstance(r[c], str)
                        and parse_number(r[c]) is None) >= 0.6 * max(1, sum(1 for r in grid[hrow + 1:hrow + 201]
                                                                          if c < len(r) and r[c] is not None))}
    items = []                 # (row index, label, period, period key, amount)
    free: list[tuple[int, int, str, float]] = []   # rows with no period: (items before it, row, label, amount)
    run: list[int] = []        # indexes into items: the current run of rows of one period
    candidates: list[tuple[int, int]] = []     # (item index, run length) for period totals
    fills: list[int] = []
    for r in range(hrow + 1, len(grid)):
        row = grid[r]
        label = _text(row[ccol]) if ccol < len(row) else ""
        amt = parse_number(row[acol]) if acol < len(row) else None
        per = _period_cell(row, pcol, fye_month)
        if not label and amt is None:
            if any(v is not None and _text(v) for v in row):
                read.dropped.append(Dropped(file, sheet, r + 1, "", "no customer name and no amount"))
            else:
                read.blank_rows += 1
            continue
        if amt is None:
            read.dropped.append(Dropped(file, sheet, r + 1, label, "no amount (a heading or note)"))
            continue
        if per is None:
            free.append((len(items), r, label, amt))
            run = []
            continue
        key = _period_key(row, pcol)
        if run and items[run[-1]][3] != key:
            run = []
        if len(run) >= 2 and abs(sum(items[i][4] for i in run) - amt) <= _tol(amt, len(run)) and \
                (r + 1 >= len(grid) or _period_key(grid[r + 1], pcol) != key or not any(grid[r + 1])):
            candidates.append((len(items), len(run)))
        fills.append(_filled(row))
        items.append((r, label, per, key, amt, row))
        run.append(len(items) - 1)
    # a period total is read as a total only when the file repeats the pattern; one match alone is asked about
    total_idx = set()
    # a period total also looks like one: fewer filled cells than a typical row (no invoice number, no code).
    # Round invoices add up by chance ("5,000 + 5,000 = 10,000"); a full row is a sale, whatever it equals.
    typical = sorted(fills)[len(fills) // 2] if fills else 0
    candidates = [(i, n) for i, n in candidates if fills[i] < typical]
    if len(candidates) >= 2:
        for i, n in candidates:
            r, label = items[i][0], items[i][1]
            read.dropped.append(Dropped(file, sheet, r + 1, label,
                                        f"equals the sum of the {n} rows of the same period above it"))
            total_idx.add(i)
    elif candidates:
        i, n = candidates[0]
        read.ambiguous.append({"sheet": sheet, "row": items[i][0] + 1, "label": items[i][1], "default": "kept",
                               "evidence": f"its amount equals the sum of the {n} rows of the same period above it"})
    # rows with no month or year cannot be placed in a year; the evidence says whether they add up
    starts = [0]
    for upto, r, label, amt in free:
        # the run since any earlier row without a period (a customer subtotal, a section total) or the start
        k = None
        for st_ in sorted(set(starts), reverse=True):
            x = [items[i][4] for i in range(st_, upto) if i not in total_idx]
            if len(x) >= 2 and abs(sum(x) - amt) <= _tol(amt, len(x)):
                k = len(x)
                break
        starts.append(upto)
        evidence = "no month or year, so it cannot be placed in a year" +                    (f"; equals the sum of the {k} rows above it" if k else "")
        if k or not label:
            read.dropped.append(Dropped(file, sheet, r + 1, label, evidence))
        else:
            read.ambiguous.append({"sheet": sheet, "row": r + 1, "label": label, "default": "excluded",
                                   "evidence": evidence + " and does not add up to the rows above"})
    by_name: dict[str, CustomerRow] = {}
    order: list[str] = []
    for i, (r, label, per, key, amt, row) in enumerate(items):
        if i in total_idx:
            continue
        if not label:
            read.ambiguous.append({"sheet": sheet, "row": r + 1, "label": "", "default": "excluded",
                                   "evidence": "an amount with a period but no customer name"})
            read.held.append(CustomerRow(name=f"(no name, row {r + 1})", values={per.fy: amt}, file=file,
                                         sheet=sheet, row=r + 1, cells={per.fy: f"row {r + 1}"}))
            continue
        cr = by_name.get(label)
        if cr is None:
            cr = by_name[label] = CustomerRow(
                name=label, values={}, file=file, sheet=sheet, row=r + 1, n_rows=0,
                ident=_text(row[idcol]) if idcol is not None and idcol < len(row) and row[idcol] else None,
                attrs={h: _text(row[c]) if c < len(row) else "" for c, h in attr_cols.items()})
            order.append(label)
        cr.values[per.fy] = cr.values.get(per.fy, 0.0) + amt
        cr.n_rows += 1
        cr.cells.setdefault(per.fy, f"rows from {r + 1}")
    out = [by_name[n] for n in order]
    for cr in out:
        if _is_credit(cr.name):
            cr.flag = "credit_note"
    return out


def _single_year(grid, sheet, fye_month):
    """A sheet for one year, with a customer column and one amount column. The year is in the amount column's
    header beside a customer header, or is the sheet's name."""
    for r, row in enumerate(grid[:30]):
        if not any(isinstance(v, str) and CUSTOMER_HEAD.search(v) and len(v) <= 40 for v in row):
            continue
        cols = {c: fy for c, v in enumerate(row) if isinstance(v, str) and not PART_YEAR.search(v)
                and not re.search(r"%|growth|share|change", v, re.I) and (fy := _period_of_header(v, fye_month))
                and (p := parse_period(v, fye_month) or True) and getattr(p, "kind", None) != "E"}
        if len(set(cols.values())) != 1:
            continue
        mixed = any(isinstance(v, str) and CCY_HEAD.match(v) for v in row)
        picked = _best_columns(grid, r, columns.spread(grid, r, cols, _number,
                                                       lambda v: bool(_period_of_header(v, fye_month))), mixed)
        if len(picked) != 1:
            continue
        (acol, fy), = picked.items()
        ccol = _customer_col(grid, r, set(cols))
        if ccol is not None and _numbers_below(grid, r, acol):
            return fy, r, ccol, acol
    fy = _period_of_header(sheet, fye_month)
    if not fy:
        return None
    for r, row in enumerate(grid[:30]):
        heads = [_text(v) for v in row]
        acol = next((c for c, h in enumerate(heads) if AMOUNT_HEAD.search(h)), None)
        if acol is None:
            continue
        ccol = _customer_col(grid, r, {acol})
        if ccol is not None:
            return fy, r, ccol, acol
    return None


# ----------------------------------------------------------------------------- sheets against each other
def _totals(rows: list[CustomerRow]) -> dict[int, float]:
    out: dict[int, float] = {}
    for r in rows:
        for y, v in r.values.items():
            out[y] = out.get(y, 0.0) + v
    return out


def _close(a: float, b: float) -> bool:
    return abs(a - b) <= max(1e-4 * max(abs(a), abs(b)), 0.011)


def _explained_rows(coarse: list[CustomerRow], fine: list[CustomerRow], years: list[int]) -> tuple[int, str]:
    """How many rows of `coarse` equal a row of `fine` with the same label, a sum of a group of `fine` rows
    sharing a value in another column, or the sum of all of `fine`; and how (for the evidence)."""
    from ppa.intake.names import normalise
    by_label = {normalise(r.name): r for r in fine}
    groups = _group_sums(fine, years)
    total = [sum(x) for x in zip(*[_vec(r, years) for r in fine])] if fine else []
    n, how = 0, set()
    for c in coarse:
        v = _vec(c, years)
        same = by_label.get(normalise(c.name))
        if same is not None and _equal(v, _vec(same, years), 1):
            n += 1
            how.add("the same customer and figures")
            continue
        g = next(((col, val) for (col, val), (vec, k) in groups.items() if _equal(v, vec, k)), None)
        if g:
            n += 1
            how.add(f"sums of the rows grouped by {g[0]}")
            continue
        if total and _equal(v, total, len(fine)):
            n += 1
            how.add("the sum of all rows")
    return n, ", ".join(sorted(how))


def sheet_relations(sheet_rows: dict[str, list[CustomerRow]], doubtful: set | None = None) -> list[dict]:
    """Sheets that present revenue already read from another sheet. Returns
    [{sheet, other, evidence, ambiguous}] for each sheet not to read (the coarser presentation).
    `doubtful`: (sheet, row) of rows kept although their figures equal a sum above them; a sheet that equals
    another once those rows are set aside (a small pivot whose last line adds two lines) is a repeat too."""
    doubtful = doubtful or set()
    sheet_rows = {k: [r for r in v if (r.sheet, r.row) not in doubtful]
                  if any((r.sheet, r.row) in doubtful for r in v) and
                  any(all(_close(_totals([r for r in v if (r.sheet, r.row) not in doubtful]).get(y, 0.0),
                                 _totals(w).get(y, 0.0)) for y in set(_totals(v)) | set(_totals(w)))
                      for k2, w in sheet_rows.items() if k2 != k)
                  else v for k, v in sheet_rows.items()}
    out: list[dict] = []
    excluded: set[str] = set()
    names_ = [s_ for s_, rows in sheet_rows.items() if rows]
    for i, a in enumerate(names_):
        for b in names_[i + 1:]:
            if a in excluded or b in excluded:
                continue
            ra, rb = sheet_rows[a], sheet_rows[b]
            ta, tb = _totals(ra), _totals(rb)
            common = sorted(y for y in set(ta) & set(tb) if abs(ta[y]) > 1e-9 or abs(tb[y]) > 1e-9)
            if not common:
                continue
            fa, fb = sum(r.n_rows for r in ra), sum(r.n_rows for r in rb)
            # the coarser presentation: fewer customer lines, then fewer source rows, then the later sheet
            coarse, fine = (b, a) if (len(rb), fb) <= (len(ra), fa) else (a, b)
            pa, pb = PART_YEAR.search(a), PART_YEAR.search(b)
            if pa and pb and pa.group(0).lower() != pb.group(0).lower():
                continue                     # two parts of a year (Q1 / Q2, H1 / H2) add up; never repeats
            same_totals = all(_close(ta[y], tb[y]) for y in common) and set(ta) == set(tb)
            if not same_totals:
                continue                     # different revenue: segments, regions, years; both are read
            n, how = _explained_rows(sheet_rows[coarse], sheet_rows[fine], common)
            share = n / max(1, len(sheet_rows[coarse]))
            tot_txt = ", ".join(f"FY{y} {ta[y]:,.2f}" for y in common[:6])
            if share >= 0.9:
                ev = (f"its yearly totals equal those of '{fine}' ({tot_txt}) and {n} of its "
                      f"{len(sheet_rows[coarse])} rows are {how}: the same revenue presented again")
                out.append({"sheet": coarse, "other": fine, "evidence": ev, "ambiguous": False})
            else:
                # equal totals alone can be chance (two segments of the same size): read both, and ask
                ev = (f"its yearly totals equal those of '{fine}' ({tot_txt}), but only {n} of its "
                      f"{len(sheet_rows[coarse])} rows match that sheet's rows")
                out.append({"sheet": coarse, "other": fine, "evidence": ev, "ambiguous": True})
            excluded.add(coarse)
    return out + _sums_of_sheets({k: v for k, v in sheet_rows.items() if v and k not in excluded})


def _sums_of_sheets(sheet_rows: dict[str, list[CustomerRow]]) -> list[dict]:
    """A sheet whose yearly totals equal several other sheets added together (a state-wise page over two product
    pages) is the same revenue again. The side with fewer rows is not read. Two years or more must agree."""
    from itertools import combinations
    totals = {k: _totals(v) for k, v in sheet_rows.items()}
    for a, ta in totals.items():
        years = [y for y, v in ta.items() if abs(v) > 1e-9]
        others = [k for k in totals if k != a and not PART_YEAR.search(k)]
        if len(years) < 2 or len(others) > 8:
            continue
        for n in range(len(others), 1, -1):
            for group in combinations(others, n):
                if not all(_close(ta.get(y, 0.0), sum(totals[g].get(y, 0.0) for g in group))
                           for y in set(ta).union(*(totals[g] for g in group))):
                    continue
                parts = ", ".join(f"'{g}'" for g in group)
                figures = ", ".join(f"FY{y} {ta[y]:,.2f}" for y in sorted(years)[:6])
                if len(sheet_rows[a]) > sum(len(sheet_rows[g]) for g in group):
                    return [{"sheet": g, "other": a, "ambiguous": False, "evidence":
                             f"with {parts} together its yearly totals equal those of '{a}' ({figures})"} for g in group]
                return [{"sheet": a, "other": group[0], "ambiguous": False, "evidence":
                         f"its yearly totals equal those of {parts} added together ({figures}): the same revenue "
                         "presented again"}]
    return []


# ----------------------------------------------------------------------------- entry point
def read_customer_file(path: Path, original_name: str | None = None, fye_month: int = 3,
                       sheets: list[str] | None = None, include_sheets: set[str] | None = None,
                       exclude_sheets: set[str] | None = None, home: str = "INR",
                       fx: float | None = None, skip_columns: dict[str, set[int]] | None = None,
                       skip_rows: dict[str, set[int]] | None = None,
                       amount_column: int | None = None) -> CustomerRead:
    """`home`: the deal's currency; amounts a currency column marks as foreign are converted to it at the
    file's own rate, else at `fx` (the consultant's). `include_sheets` / `exclude_sheets`: the consultant's answer to the per-file question, reversing the
    default for sheets the figures did not settle."""
    name = original_name or path.name
    read = CustomerRead(file=name)
    grids = load_grids(path)
    if sheets:
        grids = {k: v for k, v in grids.items() if k in sheets} or grids
    layouts: dict[str, str] = {}
    sheet_rows: dict[str, list[CustomerRow]] = {}
    captions: dict[str, list[str]] = {}
    for sheet, grid in grids.items():
        if not grid:
            continue
        sheet_ref = None if path.suffix.lower() == ".csv" else sheet
        # what the table check found: columns that are not amounts, rows that are not sales to customers
        out = (skip_columns or {}).get(sheet, ())
        for row in grid[:30] if out else ():         # a year heading over "quantity | value" sits in the first of them
            for c in sorted(out):
                if c < len(row) and _period_of_header(row[c], fye_month):
                    to = next((k for k in range(c + 1, len(row)) if k not in out or row[k] is not None), None)
                    if to is not None and to not in out and row[to] is None:
                        row[to] = row[c]
        for c in out:
            for row in grid:
                if c < len(row):
                    row[c] = None
        for r in (skip_rows or {}).get(sheet, ()):
            if 0 < r <= len(grid) and any(_number(v) for v in grid[r - 1]):
                label = next((_text(v) for v in grid[r - 1] if isinstance(v, str) and not _number(v)), "")
                read.dropped.append(Dropped(name, sheet_ref, r, label, "not a sale to an outside customer"))
                grid[r - 1] = [None] * len(grid[r - 1])
        hrow, ycols, skipped = _find_wide(grid, fye_month, amount_column, options := [])
        read.amount_options = read.amount_options or options
        top = [_text(v) for row in grid[:12] for v in row if isinstance(v, str)]
        if hrow is not None:
            ccol = _customer_col(grid, hrow, set(ycols))
            if ccol is not None:
                captions[sheet] = top + [sheet]
                idcol = _id_col(grid[hrow], set(ycols) | {ccol})
                grid = _in_one_currency(grid, hrow, ycols, ccol, read, home, fx)
                sheet_rows[sheet] = _rows_wide(grid, sheet_ref, name, hrow, ycols, ccol, idcol, read)
                if skipped:
                    read.notes.append(f"{name} › {sheet}: columns not read as full actual years: "
                                      f"{', '.join(skipped)}.")
                layouts[sheet] = "wide"
                continue
        lg = _find_long(grid, fye_month)
        if lg:
            r, ccol, pcol, acol = lg
            captions[sheet] = top + [sheet]
            pcols = set(pcol) if isinstance(pcol, tuple) else {pcol}
            idcol = _id_col(grid[r], {ccol, acol} | pcols)
            sheet_rows[sheet] = _rows_long(grid, sheet_ref, name, r, ccol, pcol, acol, idcol, fye_month, read)
            layouts[sheet] = "long"
            continue
        sy = _single_year(grid, sheet, fye_month)
        if sy:
            fy, r, ccol, acol = sy
            captions[sheet] = top
            idcol = _id_col(grid[r], {ccol, acol})
            grid = _in_one_currency(grid, r, {acol: fy}, ccol, read, home, fx)
            rows = _rows_wide(grid, sheet_ref, name, r, {acol: fy}, ccol, idcol, read)
            for cr in rows:
                cr.cells = {y: f"{sheet}!{c}" for y, c in cr.cells.items()}
            sheet_rows[sheet] = rows
            layouts[sheet] = "per_sheet"
            continue
        read.notes.append(f"{name} › {sheet}: no customer column with years found.")

    doubtful = {(a["sheet"] if path.suffix.lower() != ".csv" else None, a["row"]) for a in read.ambiguous
                if a["row"] and a["default"] == "kept"}
    for rel in sheet_relations(sheet_rows, doubtful):
        if rel["ambiguous"]:
            # read by default (the tie-out shows a double count); left out only if the consultant says so
            if rel["sheet"] not in (exclude_sheets or set()):
                read.ambiguous.append({"sheet": rel["sheet"], "row": None, "label": "", "default": "kept",
                                       "evidence": rel["evidence"]})
                read.notes.append(f"{name} › {rel['sheet']}: read, though {rel['evidence']}.")
                continue
        elif rel["sheet"] in (include_sheets or set()):
            read.notes.append(f"{name} › {rel['sheet']}: read as the consultant asked, although {rel['evidence']}.")
            continue
        read.sheets_excluded.append(rel)
        read.notes.append(f"{name} › {rel['sheet']}: not read: {rel['evidence']}.")
        layouts.pop(rel["sheet"], None)
        del sheet_rows[rel["sheet"]]
        captions.pop(rel["sheet"], None)

    gone = {rel["sheet"] for rel in read.sheets_excluded}
    read.dropped = [d for d in read.dropped if d.sheet not in gone]
    per_sheet: dict[str, CustomerRow] = {}
    per_order: list[str] = []
    for sheet, rows in sheet_rows.items():
        if layouts.get(sheet) != "per_sheet":
            read.rows += rows
            continue
        for cr in rows:
            have = per_sheet.get(cr.name)
            if have is None:
                per_sheet[cr.name] = cr
                per_order.append(cr.name)
            else:
                for y, v in cr.values.items():
                    have.values[y] = have.values.get(y, 0.0) + v
                have.cells.update(cr.cells)
                have.flag = have.flag or cr.flag
                have.n_rows += cr.n_rows
    read.rows += [per_sheet[n] for n in per_order]
    # rows from excluded sheets do not count as ambiguous rows of this file
    kept_sheets = {s_ for s_ in sheet_rows} | {None}
    read.ambiguous = [a_ for a_ in read.ambiguous if a_["row"] is None or a_["sheet"] in kept_sheets
                      or (path.suffix.lower() == ".csv")]
    read.held = [h for h in read.held if h.sheet in kept_sheets]
    read.years = sorted({y for cr in read.rows for y in cr.values})
    kinds = set(layouts.values())
    read.layout = kinds.pop() if len(kinds) == 1 else ("mixed" if kinds else "")
    read.found = bool(read.rows and read.years)
    read.unit = _unit_from([t for c in captions.values() for t in c])
    read.unit_basis = "caption in the file" if read.unit else ""
    return read


def preview_text(path: Path, max_rows: int = 40, max_cols: int = 20) -> str:
    """The first rows of every sheet as `row | c1 | c2 ...` text, for the layout model call."""
    out = []
    for sheet, grid in load_grids(path).items():
        out.append(f"## sheet: {sheet}")
        for r, row in enumerate(grid[:max_rows], 1):
            cells = [_text(v)[:40] for v in row[:max_cols]]
            if any(cells):
                out.append(f"{r} | " + " | ".join(cells))
    return "\n".join(out)


def read_with_guess(path: Path, original_name: str, sheet: str, header_row: int, customer_col: int,
                    year_cols: list[int], fye_month: int = 3) -> CustomerRead:
    """Read with a layout the model proposed. The proposal is checked: the year headers must parse as
    periods and the customer column must hold text; otherwise nothing is read (found=False)."""
    read = CustomerRead(file=original_name)
    grids = load_grids(path)
    grid = grids.get(sheet)
    if not grid or header_row < 1 or header_row > len(grid):
        read.notes.append(f"Proposed sheet or header row not found in {original_name}.")
        return read
    hrow = header_row - 1
    ycols = {}
    for c in year_cols:
        v = grid[hrow][c - 1] if c - 1 < len(grid[hrow]) else None
        fy = _period_of_header(v, fye_month)
        if fy and fy not in ycols.values():
            ycols[c - 1] = fy
    texts = [r[customer_col - 1] for r in grid[hrow + 1:] if customer_col - 1 < len(r)
             and isinstance(r[customer_col - 1], str)]
    if len(ycols) < 1 or not texts:
        read.notes.append(f"The proposed columns in {original_name} › {sheet} do not hold years and names.")
        return read
    sheet_ref = None if path.suffix.lower() == ".csv" else sheet
    read.rows = _rows_wide(grid, sheet_ref, original_name, hrow, ycols, customer_col - 1, None, read)
    read.years = sorted({y for cr in read.rows for y in cr.values})
    read.layout = "wide"
    read.found = bool(read.rows and read.years)
    read.unit = _unit_from([_text(v) for row in grid[:12] for v in row if isinstance(v, str)] + [sheet])
    read.unit_basis = "caption in the file" if read.unit else ""
    return read


def looks_absolute(rows: list[CustomerRow]) -> bool:
    """No unit is stated and the typical customer's yearly figure is 100,000 or more: read in thousands or
    millions that would be an implausibly large customer, so the figures are in single currency units."""
    vals = sorted(abs(v) for r in rows for v in r.values.values() if v)
    return bool(vals) and vals[len(vals) // 2] >= 100_000


def infer_unit(read_totals: dict[int, float], fsa_totals: dict[int, float], base_unit: str,
               tolerance: float = 0.15) -> tuple[str | None, float | None]:
    """When the file states no unit: the unit whose conversion brings the customer total closest to FSA
    revenue, if within `tolerance`. Returns (unit, ratio after conversion)."""
    years = [y for y in read_totals if y in fsa_totals and fsa_totals[y]]
    if not years:
        return None, None
    cust = sum(read_totals[y] for y in years)
    fsa = sum(fsa_totals[y] for y in years)
    if not cust or not fsa:
        return None, None
    cur = base_unit.split("_")[0]
    best = (None, None)
    for u in units.FACTORS:
        if u.split("_")[0] != cur:
            continue
        ratio = units.convert(cust, u, base_unit) / fsa
        if abs(ratio - 1) <= tolerance and (best[1] is None or abs(ratio - 1) < abs(best[1] - 1)):
            best = (u, ratio)
    return best
