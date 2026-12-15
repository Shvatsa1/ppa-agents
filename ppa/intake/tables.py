"""Find line-item tables in client files (deterministic).

Works out, per sheet or PDF page: the header row/column holding period labels, whether periods
run across columns or down rows, the label column, units, actual-vs-estimate, and every line
row as (label, {period: value}, {period: cell}). Headings (rows without numbers) give context.
"""
from __future__ import annotations

import csv
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

from openpyxl.utils import get_column_letter

from ppa.intake.classifier import classify_sheet
from ppa.intake.periods import Period, parse_period
from ppa.intake.units import detect_unit

DERIVED_LABEL = re.compile(r"(%|(?<!gross )(?<!contribution )\bmargin\b|\bgrowth\b|\bratio\b|per share|\beps\b|\bdays\b|\byoy\b|\bcagr\b)", re.I)
NOTE_REF = re.compile(r"\(?\s*(?:refer\s+(?:to\s+)?)?note\s*(?:no\.?\s*)?(\d{1,2}(?:\.\d{1,2}){0,3})\s*\)?", re.I)
NOTE_CELL = re.compile(r"^\s*(\d{1,2}(?:\.\d{1,2})?)\s*$")
# a column for part of a year (a quarter, a half, nine months, year-to-date): not a full-year period
PARTIAL_YEAR = re.compile(r"\b(?:q[1-4]|[1-4]q|h[12]|[12]h|(?:[1-9]|1[01])m(?=\s*(?:fy|\d|ended|$))|ytd|qtd|mtd|ltm|"
                          r"ttm|quarter|half[- ]year|(?:[1-9]|1[01]|one|two|three|four|five|six|seven|eight|nine|"
                          r"ten|eleven)[\s-]*months?)(?:\b|(?=fy))", re.I)
# a balance sheet heading that says which side of the 12-month line the rows below it sit on
SECTION_HEAD = re.compile(r"\b(?:non[\s-]?current|long[\s-]?term|current)\b(?!\s+(?:tax|maturit|portion|investments?\b))",
                          re.I)
# a heading that leaves both sides ('Equity', "Stockholders' equity", 'Liabilities'), and a total that closes one
SECTION_END = re.compile(r"\bequity\b|\bshareholders'? funds\b|^\s*liabilities\s*:?\s*$", re.I)
SECTION_TOTAL = re.compile(r"^\s*total\b.*\b(?:current|long[\s-]?term)\b", re.I)
KIND_CELL = re.compile(r"^\s*\(?(actuals?|audited|reported|a|projected|projections?|proj|forecast|budget|"
                       r"estimated?|e|p|f|plan)\)?\s*$", re.I)


@dataclass
class SourceRow:
    key: str
    label: str
    values: dict[str, float]
    cells: dict[str, str]
    heading: str = ""
    prev_label: str = ""
    next_label: str = ""
    note: str | None = None               # note number the row refers to ("Note 12" / Note column)
    section: str = ""                     # the last current / non-current heading above it ("Non-current assets")


@dataclass
class SourceTable:
    file: str
    sheet: str | None
    page: int | None
    orientation: str                      # columns | rows
    unit: str | None
    unit_evidence: str | None
    periods: list[str]                    # GT labels, in source order
    rows: list[SourceRow] = field(default_factory=list)
    classification: str = "other"
    classification_confidence: str = "low"
    title: str = ""
    footnotes: list[str] = field(default_factory=list)   # text printed under the table ("figures include ...")
    kinds_stated: bool = True             # False: no column says actual/estimate; the sheet's default was used
    part: str = ""                        # PDF: "left" / "right" half of a two-page spread, or "–2" (runs on to p.2)
    scope: str | None = None              # "consolidated" | "standalone" when the title or section says so
    in_statements: bool = False           # PDF: on a primary statement page or in the notes to the statements

    @property
    def where(self) -> str:
        if self.sheet:
            return f"{self.file} › {self.sheet}"
        part = self.part if self.part.startswith("–") else (f" {self.part}" if self.part else "")
        return f"{self.file} p.{self.page}{part}"


def parse_number(v: Any) -> float | None:
    if v is None or isinstance(v, bool):
        return None
    if isinstance(v, (int, float)):
        return float(v)
    if not isinstance(v, str):
        return None
    t = v.strip().replace("₹", "").replace("Rs.", "").replace(",", "").replace(" ", "")
    if t in ("-", "–", "—", "nil", "Nil", "NIL"):
        return 0.0
    neg = t.startswith("(") and t.endswith(")")
    t = t.strip("()")
    if t.endswith("%"):
        return None
    try:
        n = float(t)
    except ValueError:
        return None
    return -n if neg else n


def _text(v: Any) -> str:
    return "" if v is None else str(v).strip()


# --------------------------------------------------------------------------- grid -> table

def _period_cells(cells: list[Any]) -> dict[int, Period]:
    found = {i: p for i, c in enumerate(cells) if (p := parse_period(c)) is not None
             and not (isinstance(c, str) and PARTIAL_YEAR.search(c))}
    # A bare number (e.g. 2023) only counts as a period if neighbours are periods too.
    if len(found) < 2:
        return {}
    numeric = [i for i, c in enumerate(cells) if i in found and isinstance(c, (int, float))]
    if numeric and len(numeric) == len(found):
        years = [found[i].fy for i in numeric]
        if years != sorted(years) and years != sorted(years, reverse=True):
            return {}
    return found


def extract_grid(grid: list[list[Any]], file: str, sheet: str | None, page: int | None,
                 coord: Callable[[int, int], str], default_kind: str = "A") -> SourceTable | None:
    if not grid:
        return None
    width = max((len(r) for r in grid), default=0)
    grid = [list(r) + [None] * (width - len(r)) for r in grid]

    # Header row (periods across columns) vs header column (periods down rows).
    best_row, best_row_n = None, 1
    for r in range(min(40, len(grid))):
        n = len(_period_cells(grid[r]))
        if n > best_row_n:
            best_row, best_row_n = r, n
    best_col, best_col_n = None, 1
    for c in range(min(8, width)):
        n = len(_period_cells([grid[r][c] for r in range(min(80, len(grid)))]))
        if n > best_col_n:
            best_col, best_col_n = c, n

    if best_col is not None and best_col_n > best_row_n:
        transposed = [[grid[r][c] for r in range(len(grid))] for c in range(width)]
        t = _extract_across(transposed, best_col, file, sheet, page,
                            lambda r, c: coord(c, r), default_kind, grid)
        if t:
            t.orientation = "rows"
        return t
    if best_row is None:
        return None
    return _extract_across(grid, best_row, file, sheet, page, coord, default_kind, grid)


def _extract_across(grid, h, file, sheet, page, coord, default_kind, original) -> SourceTable | None:
    pcols = _period_cells(grid[h])
    if not pcols:
        return None
    first_pcol = min(pcols)

    # Actual/estimate markers in the row just below or above the header.
    kinds: dict[int, str] = {}
    for rr in (h + 1, h - 1):
        if 0 <= rr < len(grid):
            for c in pcols:
                m = KIND_CELL.match(_text(grid[rr][c]))
                if m:
                    w = m.group(1).lower()
                    kinds[c] = "A" if w in ("actual", "actuals", "audited", "reported", "a") else "E"
    labels: dict[int, str] = {}
    seen_actual = False
    for c in sorted(pcols):
        p = pcols[c]
        kind = p.kind or kinds.get(c)
        if kind == "A":
            seen_actual = True
        if kind is None:
            kind = "E" if (seen_actual and default_kind == "A" and any(
                (pcols[x].kind or kinds.get(x)) == "A" for x in pcols)) else default_kind
        lab = Period(p.fy, kind).label()
        if lab in labels.values():
            continue
        labels[c] = lab

    # Label column: left of the first period column, most text cells below the header.
    best_c, best_n = 0, -1
    for c in range(0, max(first_pcol, 1)):
        n = sum(1 for r in range(h + 1, len(grid)) if isinstance(grid[r][c], str)
                and parse_number(grid[r][c]) is None and len(grid[r][c].strip()) > 1)
        if n > best_n:
            best_c, best_n = c, n

    # A "Note" column between the labels and the figures (Schedule III style): header says "Note",
    # or the cells are small note numbers.
    note_col = None
    for c in range(best_c + 1, first_pcol):
        head = " ".join(_text(grid[rr][c]) for rr in range(max(0, h - 1), h + 1)).lower()
        vals = [grid[r][c] for r in range(h + 1, len(grid)) if grid[r][c] not in (None, "")]
        small = [v for v in vals if NOTE_CELL.match(_text(v)) and 0 < float(_text(v)) < 100]
        if "note" in head or (len(small) >= 2 and len(small) == len(vals)):
            note_col = c
            break

    texts = [_text(v) for row in original[:12] for v in row if isinstance(v, str)]
    texts += [_text(grid[r][best_c]) for r in range(min(h + 1, len(grid)))]
    unit = detect_unit(texts)
    title = next((t for t in texts if len(t) > 6), "")
    if unit is None:
        # no unit above the table: a footnote under it ("All figures in ₹ lakh unless stated")
        texts = [_text(v) for r in range(h + 1, len(original)) for v in original[r]
                 if isinstance(v, str) and parse_number(v) is None and len(v.strip()) > 12]
        unit = detect_unit(texts)
    unit_ev = next((t for t in texts if t and detect_unit([t]) == unit), None) if unit else None

    rows: list[SourceRow] = []
    heading = section = ""
    trailing: list[str] = []              # text-only rows after the last figure row: footnotes
    for r in range(h + 1, len(grid)):
        label = _text(grid[r][best_c])
        if not label:
            label = next((_text(grid[r][c]) for c in range(first_pcol) if isinstance(grid[r][c], str)
                          and parse_number(grid[r][c]) is None), "")
        vals, cells = {}, {}
        for c, lab in labels.items():
            n = parse_number(grid[r][c])
            if n is not None:
                vals[lab], cells[lab] = n, coord(r, c)
        if not label:
            continue
        if not vals:
            # a repeated column header ("Particulars | FY 2024 | FY 2023") is not a heading
            if len(_period_cells(grid[r])) < 2:
                heading = label
                trailing.append(label)
                section = label if SECTION_HEAD.search(label) else ("" if SECTION_END.search(label) else section)
            continue
        trailing = []
        if DERIVED_LABEL.search(label):
            continue
        note = None
        if note_col is not None and NOTE_CELL.match(_text(grid[r][note_col])):
            note = NOTE_CELL.match(_text(grid[r][note_col])).group(1)
        m = NOTE_REF.search(label)
        if m:
            note = note or m.group(1)
            label = (label[:m.start()] + label[m.end():]).strip(" -–:,") or label
        rows.append(SourceRow(key=f"{file}|{sheet or page}|{coord(r, best_c)}", label=label, values=vals,
                              cells=cells, heading=heading, note=note, section=section))
        if SECTION_TOTAL.match(label):
            section = ""          # 'Total current assets' closes the section; what follows is not under it
    for i, row in enumerate(rows):
        row.prev_label = rows[i - 1].label if i else ""
        row.next_label = rows[i + 1].label if i + 1 < len(rows) else ""
    if len(rows) < 2:
        return None
    return SourceTable(file=file, sheet=sheet, page=page, orientation="columns", unit=unit,
                       unit_evidence=unit_ev, periods=list(labels.values()), rows=rows, title=title,
                       footnotes=[x for x in trailing if len(x) > 12],
                       kinds_stated=any((pcols[c].kind or kinds.get(c)) for c in pcols))


# --------------------------------------------------------------------------- file readers

def tables_from_file(path: Path, display_name: str, sheet_overrides: dict[str, str] | None = None
                     ) -> tuple[list[SourceTable], list[str]]:
    """Return (tables, notes). sheet_overrides: sheet name -> classification set by the analyst."""
    ext = path.suffix.lower()
    notes: list[str] = []
    tables: list[SourceTable] = []
    sheet_overrides = sheet_overrides or {}
    if ext in (".xlsx", ".xlsm"):
        from openpyxl import load_workbook
        wb = load_workbook(path, data_only=True, read_only=False)
        for ws in wb.worksheets:
            if ws.sheet_state != "visible":
                notes.append(f"Skipped hidden sheet '{ws.title}' in {display_name}.")
                continue
            if sheet_overrides.get(ws.title) == "ignore":
                continue
            grid = [list(r) for r in ws.iter_rows(min_row=1, max_row=min(ws.max_row, 400),
                                                  max_col=min(ws.max_column, 60), values_only=True)]
            grid, hidden = _spread_merged_labels(ws, grid)
            if hidden:
                notes.append(f"Skipped {hidden} hidden column(s) on '{ws.title}' in {display_name}.")
            t = extract_grid(grid, display_name, ws.title, None,
                             lambda r, c: f"{get_column_letter(c + 1)}{r + 1}",
                             default_kind=_default_kind(ws.title, sheet_overrides.get(ws.title)))
            if t:
                _unit_from_sheet_name(t)
                t.scope = scope_of(ws.title) or scope_of(t.title)
                tables.append(_classify(t, sheet_overrides.get(ws.title)))
        _kinds_from_sibling_sheets(tables)
    elif ext == ".xls":
        import xlrd
        book = xlrd.open_workbook(str(path))
        for sh in book.sheets():
            if sh.visibility:
                notes.append(f"Skipped hidden sheet '{sh.name}' in {display_name}.")
                continue
            grid = [[sh.cell_value(r, c) for c in range(min(sh.ncols, 60))] for r in range(min(sh.nrows, 400))]
            t = extract_grid(grid, display_name, sh.name, None,
                             lambda r, c: f"{get_column_letter(c + 1)}{r + 1}",
                             default_kind=_default_kind(sh.name, sheet_overrides.get(sh.name)))
            if t:
                _unit_from_sheet_name(t)
                t.scope = scope_of(sh.name) or scope_of(t.title)
                tables.append(_classify(t, sheet_overrides.get(sh.name)))
        _kinds_from_sibling_sheets(tables)
    elif ext == ".csv":
        with path.open(encoding="utf-8-sig", errors="replace", newline="") as fh:
            grid = [row[:60] for _, row in zip(range(400), csv.reader(fh))]
        t = extract_grid(grid, display_name, path.stem, None,
                         lambda r, c: f"{get_column_letter(c + 1)}{r + 1}", _default_kind(path.stem, None))
        if t:
            tables.append(_classify(t, None))
    elif ext == ".pdf":
        tables.extend(_statements_only(pdf_tables(path, display_name), display_name, notes))
    _unit_from_document(tables)
    return tables, notes


def _statements_only(tables: list[SourceTable], display_name: str, notes: list[str]) -> list[SourceTable]:
    """A document that contains primary financial statements (a titled balance sheet or P&L page) feeds the
    FSA from those statements and what follows them (their notes and schedules). The front of the
    document, before the first statement (a directors' report summary, sustainability data, a ten-year
    highlights page), is left out: those tables carry statement-like words and totals but are not the
    accounts. A document without a titled statement (a management pack, a plan) is read as before."""
    starts = [t.page for t in tables if t.in_statements and t.classification in ("pnl", "bs")]
    if not starts:
        return tables
    first = min(starts)
    kept = [t for t in tables if t.in_statements or (t.page or 0) >= first]
    if len(kept) < len(tables):
        notes.append(f"{display_name}: read from the financial statements onwards; "
                     f"{len(tables) - len(kept)} table(s) before them in the document left out.")
    return kept


def _spread_merged_labels(ws, grid: list[list[Any]]) -> tuple[list[list[Any]], int]:
    """A header cell merged across several columns ('Actuals' over FY23–FY25) belongs to every column it
    spans, but only its first cell holds the text: copy that text into the rest of the span. Only text
    merged along one row is spread; a merged figure is never copied into another column. Hidden columns
    (an old estimate the client kept out of view) are blanked, as hidden sheets are skipped."""
    for rng in ws.merged_cells.ranges:
        if rng.min_row != rng.max_row or rng.min_row > len(grid):
            continue
        row = grid[rng.min_row - 1]
        v = row[rng.min_col - 1] if rng.min_col - 1 < len(row) else None
        if not isinstance(v, str) or parse_number(v) is not None:
            continue
        for c in range(rng.min_col, min(rng.max_col, len(row)) + 1):
            if row[c - 1] in (None, ""):
                row[c - 1] = v
    hidden = set()
    for dim in ws.column_dimensions.values():
        if dim.hidden and dim.min:
            hidden |= set(range(dim.min, (dim.max or dim.min) + 1))
    hidden = {c for c in hidden if c <= (len(grid[0]) if grid else 0)}
    used = {c for c in hidden if any(c - 1 < len(r) and r[c - 1] not in (None, "") for r in grid)}
    for r in grid:
        for c in hidden:
            if c - 1 < len(r):
                r[c - 1] = None
    return grid, len(used)


def _unit_from_sheet_name(t: SourceTable) -> None:
    """No unit caption in the sheet itself: the sheet's name often carries it ('BS (INR Cr)')."""
    # only a name that states a currency or a bracketed unit: 'CR Analysis' is not in crore
    if t.unit is None and t.sheet and re.search(r"\(|\b(?:inr|rs\.?|usd|rupees?)\b|₹|\$", t.sheet, re.I):
        u = detect_unit([t.sheet])
        if u:
            t.unit, t.unit_evidence = u, f"sheet name '{t.sheet}'"


def _kinds_from_sibling_sheets(tables: list[SourceTable]) -> None:
    """A sheet whose columns are plain years (dates, 'FY27') says nothing about actual vs projected, so
    every column took the sheet's default (actual). In a workbook where another sheet marks its years
    (Actuals | Projections, FY26E), the same years carry the same marks here, and a year later than the
    workbook's last marked actual is a projection."""
    marked: dict[int, str] = {}
    for t in tables:
        if t.kinds_stated:
            for p in t.periods:
                marked.setdefault(int(p[2:4]), p[-1])
    if set(marked.values()) != {"A", "E"}:      # the workbook must mark both, or there is nothing to copy
        return
    last_actual = max((y for y, k in marked.items() if k == "A"), default=None)
    plan_years = {y for y, k in marked.items() if k == "E"}
    for t in tables:
        # only a sheet that runs over the plan's projection years is part of the plan (a plan balance sheet);
        # an audited sheet for a few years is not, even when its last year is past the plan's last actual
        if t.kinds_stated or not plan_years <= {int(p[2:4]) for p in t.periods}:
            continue
        relabel = {}
        for p in t.periods:
            y = int(p[2:4])
            kind = marked.get(y) or ("E" if last_actual is not None and y > last_actual else p[-1])
            relabel[p] = p[:-1] + kind
        if all(a == b for a, b in relabel.items()) or len(set(relabel.values())) < len(relabel):
            continue
        t.periods = [relabel[p] for p in t.periods]
        for r in t.rows:
            r.values = {relabel.get(p, p): v for p, v in r.values.items()}
            r.cells = {relabel.get(p, p): c for p, c in r.cells.items()}
        if all(p.endswith("E") for p in t.periods) and t.classification in ("pnl", "bs", "other"):
            t.classification = "projections"


_UNIT_CAPTION = re.compile(r"^\s*\(?\s*(?:in|amounts?|all (?:amounts|figures)|figures|rs\.?|inr|₹|usd)\b", re.I)


def _is_unit_caption(line: str) -> bool:
    """'(In Rs. crore)', 'Amounts in INR lakh', 'Rs. in crore': a short caption naming a unit, not a
    sentence that mentions an amount ('In the opinion of management, Rs. 2 crore is recoverable')."""
    t = line.strip()
    if not detect_unit([t]) or len(t) > 60 or re.search(r"\d", t.replace("'000", "")):
        return False
    return t.startswith("(") or (bool(_UNIT_CAPTION.match(t)) and len(t.split()) <= 6)


def _unit_from_document(tables: list[SourceTable]) -> None:
    """A PDF page with no unit of its own (a note page) takes the unit its document
    states for its statements, when they all state the same one. A table that states a different unit
    keeps its own; only a table with no unit in a document with none is left for the analyst."""
    stated = {t.unit for t in tables if t.unit and t.classification in ("pnl", "bs", "cashflow", "projections")}
    if len(stated) != 1:
        return
    unit = stated.pop()
    for t in tables:
        # pages of one PDF report share its unit; a spreadsheet tab without a caption is asked about
        if t.unit is None and t.page is not None:
            t.unit, t.unit_evidence = unit, "same unit as the statements in this file"


def _default_kind(name: str, override: str | None) -> str:
    if override == "projections":
        return "E"
    # whole words: "Property, plant and equipment" on a statement page is not a plan
    return "E" if re.search(r"\b(?:projections?|forecasts?|budgets?|plans?|bp|pfi)\b", name, re.I) else "A"


def _classify(t: SourceTable, override: str | None) -> SourceTable:
    if override and override != "ignore":
        t.classification, t.classification_confidence = override, "high"
        return t
    labels = [r.label for r in t.rows]
    from ppa.intake.notes import looks_like_notes
    if re.search(r"\bsegment", (t.sheet or t.title or ""), re.I):
        t.classification, t.classification_confidence = "segments", "high"
        return t
    if looks_like_notes(t):
        t.classification, t.classification_confidence = "notes", "high"
        return t
    cls, conf = classify_sheet(t.sheet or t.title, labels, labels)
    if all(p.endswith("E") for p in t.periods) and cls in ("pnl", "bs", "other"):
        cls, conf = "projections", conf
    t.classification, t.classification_confidence = cls, conf
    return t


_MON = r"(?:jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)[a-z]*\.?"
_PDF_PERIOD = re.compile(r"(\b" + _MON + r"\s+\d{1,2}(?:st|nd|rd|th)?\s*,?\s*\d{4}\b|"          # March 31, 2025
                         r"\b\d{1,2}(?:st|nd|rd|th)?\s+" + _MON + r",?\s+\d{4}\b|"          # 31 March 2025
                         r"(?:FY\s?)?\b\d{4}\s?[-–]\s?\d{2,4}\b|FY\s?'?\d{2,4}\s?[AEP]?|\b(?:Mar|March)[\s-]'?\d{2,4}\b(?!\s*,?\s*(?:19|20)\d{2})|"
                         r"\b31[./-]0?3[./-]\d{4}\b|\b(?:19|20)\d{2}\b)", re.I)
_PDF_NUM = re.compile(r"\(?-?\d[\d,]*(?:\.\d+)?\)?|(?<=\s)[-–—](?=\s|$)")


_PDF_FOOTER = re.compile(r"accompanying notes|^\s*as per our report|^\s*for and on behalf of|"
                         r"firm registration no|\bDIN\b|^\s*(?:place|date)\s*:", re.I)
_PDF_SEGMENT = re.compile(r"segment[- ]?wise|segment information|segment revenue|revenue by segment", re.I)
_PDF_NOTES_PAGE = re.compile(r"notes (?:forming part of|to) (?:the )?(?:standalone |consolidated )?"
                             r"(?:financial statements|accounts)", re.I)
# a statement's own title line (not a phrase inside a note, e.g. "fair value through profit and loss")
_PDF_TITLE = re.compile(r"^\s*(?:standalone |consolidated )?(?:balance sheet|statement of (?:profit|cash|changes)|"
                        r"profit (?:and|&) loss|cash flow statement)[^.]{0,60}$", re.I)
# "(Cont.)", "(contd.)", "(continued)" after a statement's title: the statement runs on from the page before
_PDF_CONT = re.compile(r"\(\s*cont(?:d|inued)?\.?\s*\)", re.I)
# a balance sheet's closing total: once printed, the statement is complete
_PDF_BS_END = re.compile(r"^\s*total\s+(?:equity\s+(?:and|&)\s+liabilities|liabilities\s+(?:and|&)\s+"
                         r"(?:shareholders'?\s+|stockholders'?\s+)?(?:equity|funds))\b", re.I)
# words that leave a label unfinished at the end of a line ("... other than", "... of foreign")
_PDF_OPEN_END = re.compile(r"(?:\b(?:and|or|of|the|than|from|to|in|on|for|with|by|at|a|an)|[,/&-])\s*$", re.I)
# a figure, not a year: "1,000", "(58.33)", "400"
_PDF_AMOUNT = re.compile(r"(?<![\w.,])\(?(?!(?:19|20)\d{2}\b)\d[\d,]*(?:\.\d+)?\)?(?![\w.,])")
# "2. Revenue", "2.7 OTHER FINANCIAL ASSETS", "12.3.1 Leases"; some PDFs draw a check-box glyph ("X") first
_PDF_NOTE_HEADING = re.compile(r"^\s*X*\s*\d{1,2}(?:\.\d{1,2}){0,3}\.?\s+[A-Z][A-Za-z]")
_PDF_STATEMENT = re.compile(r"statement of (?:profit|cash|changes)|balance sheet|profit and loss|cash flow", re.I)


_PERSON = re.compile(r"^\s*X*\s*\d{1,2}(?:\.\d{1,2}){0,3}\.?\s+(?:mr|ms|mrs|miss|dr|prof|shri|smt|sri)\b", re.I)


def _note_number(line: str) -> tuple[int, ...] | None:
    m = re.match(r"^\s*X*\s*(\d{1,2}(?:\.\d{1,2}){0,3})", line)
    return tuple(int(x) for x in m.group(1).split(".")) if m else None


def _next_note(line: str, last: tuple[int, ...] | None) -> bool:
    """A numbered line opens a note only if it continues the notes' numbering (2.7 after 2.6, 12 after 11)
    and names a subject, not a person: a numbered list inside a note (serial numbers of related parties,
    "7 Mr. A B") restarts at 1 or names people, and must not be read as note 7."""
    if _PERSON.match(line):
        return False
    n = _note_number(line)
    return n is not None and (last is None or n >= last)


def _statement_kind(title: str) -> str | None:
    """Classification from a statement page's own title; None when the title says nothing."""
    t = title.lower()
    if "changes in equity" in t:
        return "other"
    if "cash flow" in t:
        return "cashflow"
    if "balance sheet" in t:
        return "bs"
    if "profit and loss" in t or "profit & loss" in t or "income statement" in t:
        return "pnl"
    return None


def _page_text(page) -> str:
    """Page text without phantom spaces (see clean_page). Line i of this text is 'p<n> line <i+1>' in sources."""
    return clean_page(page).extract_text() or ""


def clean_page(page):
    """The page without phantom spaces: some PDFs (e.g. exchange filings) draw a space glyph on top of a
    digit, so "17,407" extracts as "1 7,407". A space that overlaps a visible character is dropped; real
    spaces (in the gaps between glyphs) are kept. The evidence viewer uses the same page, so its line
    numbers match the ones recorded in sources."""
    chars = page.chars
    glyphs: dict[int, list[tuple[float, float]]] = {}
    for c in chars:
        if c.get("text", " ").strip():
            glyphs.setdefault(round(c["top"]), []).append((c["x0"], c["x1"]))
    def phantom(c) -> bool:
        if c.get("text") != " ":
            return False
        w = max(c["x1"] - c["x0"], 0.01)
        for k in (round(c["top"]) - 1, round(c["top"]), round(c["top"]) + 1):
            for x0, x1 in glyphs.get(k, ()):
                if min(x1, c["x1"]) - max(x0, c["x0"]) > 0.5 * w:
                    return True
        return False
    if not any(phantom(c) for c in chars if c.get("text") == " "):
        return page
    return page.filter(lambda o: o.get("object_type") != "char" or not phantom(o))


def _spread_halves(page) -> list[tuple[str, Any]]:
    """A landscape page that carries two printed pages side by side (an annual report saved as spreads)
    is read as two pages, left then right. Text extraction otherwise runs each line across both: the left
    page's label and figures, then the right page's label and figures, on one line. A spread is recognised
    from its content alone: a vertical strip near the middle that no character crosses, figures on both
    sides of it, and a right side whose lines start with words (labels), not figures. A wide single table
    fails the last test: what sits right of a gap between its columns is figures."""
    w, h = float(page.width), float(page.height)
    if w <= h:
        return [("", page)]
    chars = [c for c in page.chars if (c.get("text") or "").strip()]
    if len(chars) < 100:
        return [("", page)]
    cover = [0] * (int(w) + 2)
    for c in chars:
        for x in range(max(int(c["x0"]), 0), min(int(c["x1"]) + 1, len(cover))):
            cover[x] += 1
    best_len, best_at, run = 0, None, None
    for x in range(int(w * 0.35), int(w * 0.65) + 1):
        if cover[x] == 0:
            run = x if run is None else run
            if x - run + 1 > best_len:
                best_len, best_at = x - run + 1, run
        else:
            run = None
    if best_at is None or best_len < 6:
        return [("", page)]
    gx = best_at + best_len / 2
    left, right = page.crop((0, 0, gx, h)), page.crop((gx, 0, w, h))
    ltext, rtext = left.extract_text() or "", right.extract_text() or ""
    if len(_PDF_AMOUNT.findall(ltext)) < 3 or len(_PDF_AMOUNT.findall(rtext)) < 3:
        return [("", page)]
    starts = [ln.split()[0] for ln in rtext.splitlines() if ln.split()]
    worded = sum(1 for s in starts if re.match(r"\(?[A-Za-z]", s))
    if worded < 0.6 * len(starts):
        return [("", page)]
    return [("L", left), ("R", right)]


def _parts(pdf):
    """(page number, side, page or half) one at a time. A parsed page is dropped before the next is read: kept
    to the end, one annual report took 3.9 GB."""
    for pno, page in enumerate(pdf.pages, 1):
        for side, half in _spread_halves(page):
            yield pno, side, half
        page.close()


_SIDE = {"": "", "L": "left", "R": "right"}


def _link_neighbours(rows: list[SourceRow]) -> None:
    for j, row in enumerate(rows):
        row.prev_label = rows[j - 1].label if j else ""
        row.next_label = rows[j + 1].label if j + 1 < len(rows) else ""


def _continues_label(label: str, text: str) -> bool:
    """A text-only line that finishes the label before it ("... of foreign" / "operations"): it starts in
    lower case or the label is left open ("... other than"), and it is not a heading of its own (a
    current / non-current or equity heading). Some PDFs extract headings in odd case ("non-current
    assets", "equITy"), so the heading test comes first."""
    if not label or not text or SECTION_HEAD.search(text) or SECTION_END.search(text):
        return False
    return text[:1].islower() or bool(_PDF_OPEN_END.search(label))


def _repeats(before: list[SourceRow], after: list[SourceRow]) -> bool:
    """A page that repeats most of the lines already read is a second statement, not the rest of the first."""
    seen = {re.sub(r"\W+", " ", r.label).strip().lower() for r in before}
    again = [r for r in after if re.sub(r"\W+", " ", r.label).strip().lower() in seen]
    return len(again) * 2 >= len(after)


_SCOPE = re.compile(r"\b(consolidated|consol|standalone|stand-alone|separate)\b", re.I)


def scope_of(text: str | None) -> str | None:
    """'consolidated' or 'standalone' when a title, sheet name or page header names the entity scope."""
    found = {("standalone" if m.group(1).lower() in ("standalone", "stand-alone", "separate") else "consolidated")
             for m in _SCOPE.finditer(text or "")}
    return found.pop() if len(found) == 1 else None


def _page_scope(lines: list[str]) -> str | None:
    """The scope a page's running header or title names ("Standalone Financial Statements", "Notes to the
    consolidated financial statements"). Only short lines near the top count: a sentence in a report that
    mentions both is not a header."""
    for line in lines[:8]:
        if len(line) <= 90 and re.search(r"financial statements|balance sheet|statement of|notes", line, re.I):
            sc = scope_of(line)
            if sc:
                return sc
    return None


def _same_entity_scope(a: str, b: str) -> bool:
    """A standalone statement never runs on into a consolidated one (or the other way round)."""
    sa = {w for w in ("standalone", "consolidated") if w in a.lower()}
    sb = {w for w in ("standalone", "consolidated") if w in b.lower()}
    return not (sa and sb and sa != sb)


def _reader_code() -> tuple[str, ...]:
    """The modules that decide what a PDF page reads as: a change in any of them makes the cache stale."""
    here = Path(__file__).resolve().parent
    return tuple(str(p) for p in sorted(here.glob("*.py")) if p.name in READER_MODULES)


READER_MODULES = {"tables.py", "periods.py", "profiler.py", "units.py", "normaliser.py", "notes.py", "classifier.py"}


def pdf_tables(path: Path, display_name: str) -> list[SourceTable]:
    """Every table of a PDF, read once per document (pdf_cache)."""
    from dataclasses import asdict

    from ppa.intake import pdf_cache
    data = pdf_cache.cached("tables", path, display_name, _reader_code(),
                            lambda: [asdict(t) for t in _tables_from_pdf(path, display_name)])
    return [SourceTable(**{**t, "rows": [SourceRow(**r) for r in t["rows"]]}) for t in data]


def _read_one(args: tuple[str, str, str]) -> None:
    path, name, data_dir = args
    from ppa import config
    config.DATA_DIR = Path(data_dir)
    pdf_tables(Path(path), name)


def read_ahead(files: list[tuple[Path, str]], min_bytes: int = 1_000_000) -> None:
    """Read several large PDFs side by side, each in its own process, into the cache. Only a head start: any
    failure is ignored and the caller reads the document itself. Two at a time (memory on a laptop)."""
    from ppa import config
    from ppa.intake import pdf_cache
    todo = [(str(p), n, str(config.DATA_DIR)) for p, n in files
            if p.suffix.lower() == ".pdf" and p.exists() and p.stat().st_size >= min_bytes
            and not pdf_cache.has("tables", p, n, _reader_code())]
    if len(todo) < 2:
        return
    try:
        from concurrent.futures import ProcessPoolExecutor
        with ProcessPoolExecutor(max_workers=2) as pool:
            list(pool.map(_read_one, todo))
    except Exception:
        return


def _tables_from_pdf(path: Path, display_name: str) -> list[SourceTable]:
    import pdfplumber
    out = []
    note_heading, note_closed = "", False          # notes run across pages ("(Contd.)")
    note_seq: tuple[int, ...] | None = None        # number of the last note opened
    in_notes = False
    doc_scope: str | None = None                   # standalone / consolidated section the pages are in
    # the statement table read from the part (page, or half of a spread) before this one, and whether it ended
    # there (signatures / "see accompanying notes" / its closing total): a statement that did not end runs on
    prev: dict[str, Any] | None = None
    with pdfplumber.open(str(path)) as pdf:
        for part_i, (pno, side, page) in enumerate(_parts(pdf)):
            pk = f"p{pno}{side}"                         # row keys: unique per half of a spread
            pc = f"p{pno}" + (f" {_SIDE[side]}" if side else "")    # what a reviewer reads: "p1 right line 9"
            lines = _page_text(page).splitlines()
            doc_scope = _page_scope(lines) or doc_scope
            header_idx, periods = None, []
            for i, line in enumerate(lines[:40]):
                if len(_PDF_PERIOD.sub("", line).strip()) > 60:
                    continue                   # a sentence that quotes dates is not a column header
                found = [parse_period(m.group(0)) for m in _PDF_PERIOD.finditer(line)]
                found = [p for p in found if p]
                found = [p for k, p in enumerate(found) if p not in found[:k]]
                if len(found) >= 2 and len(found) > len(periods):
                    header_idx, periods = i, found
            # a page that opens the notes often has no table of its own (an overview, accounting policies):
            # it still starts the notes, so this is decided before skipping pages without a year header
            # a statement's title may sit under the company's name, CIN and address; on a page with a table it
            # must come before the column header
            top = lines[:(header_idx + 1) if header_idx is not None else 5][:12]
            statement_page = any(_PDF_TITLE.match(_PDF_CONT.sub("", l)) for l in top)
            # "Notes to the financial statements" as a heading; a contents line ends with its page number
            # the heading may wrap: "Notes forming part of the Standalone" / "Financial Statements"
            notes_head = any(_PDF_NOTES_PAGE.search(pair) and not re.search(r"\s\d{1,3}\s*$", pair)
                             for pair in (l + " " + (lines[k + 1] if k + 1 < len(lines) else "")
                                          for k, l in enumerate(lines[:8])))
            if notes_head and not statement_page:
                in_notes = True                # every later page of the file is notes, until a statement
            elif statement_page and header_idx is not None:
                in_notes, note_seq = False, None
            if header_idx is None:
                if in_notes:                   # a note that starts on this page continues on the next
                    for line in lines:
                        if _PDF_NOTE_HEADING.match(line) and len(_PDF_NUM.findall(" " + line)) <= 1 and _next_note(line, note_seq):
                            note_seq = _note_number(line)
                            note_heading, note_closed, sub = re.sub(r"^\s*X+\s*", "", line.strip()), False, ""
                continue
            is_notes = in_notes
            default_kind = "A" if is_notes else _default_kind(" ".join(lines[:5]), None)
            labels = [p.label(default_kind) for p in periods]
            unit = detect_unit(lines[:header_idx + 2])
            unit_line = next((l for l in lines[:header_idx + 2] if detect_unit([l])), None)
            if unit is None:
                # a unit caption printed further down the page ("(In Rs. crore)" above a later table)
                unit_line = next((l for l in lines if _is_unit_caption(l)), None)
                unit = detect_unit([unit_line]) if unit_line else None
            title = next((l.strip() for l in lines[:header_idx + 1] if _PDF_STATEMENT.search(l)),
                         lines[0] if lines else "")
            # a statement that runs on from the part before (the liabilities of a balance sheet on the next
            # page, the right half of a spread): both parts carry the statement's title, the same columns, and
            # the first did not end (no signatures, no closing total) or the second says "(contd.)". Its lines
            # join that table, and its headings carry over.
            runs_on = (not is_notes and statement_page and prev is not None and prev["part"] == part_i - 1
                       and prev["table"].periods == labels
                       and _statement_kind(_PDF_CONT.sub("", title)) == prev["table"].classification
                       and (bool(_PDF_CONT.search(title)) or not prev["closed"])
                       and _same_entity_scope(prev["table"].title, title))
            rows, sub = [], ""
            heading, section = (prev["heading"], prev["section"]) if runs_on else ("", "")
            closed = False
            seg_at = None                      # index in rows where a segment-wise block starts
            start = 0 if is_notes else header_idx + 1
            last_row_line = None               # line index of the last row read, for wrapped labels
            text_line = None                   # (line index, heading and section before it) of the last text-only line
            for i, line in enumerate(lines[start:], start=start + 1):
                if _PDF_FOOTER.search(line):
                    closed = True
                    break                      # signatures / "accompanying notes" / page footer
                if not is_notes and seg_at is None and _PDF_SEGMENT.search(line):
                    seg_at = len(rows)         # revenue / results by segment: a separate, reference table
                    heading = line.strip()
                    continue
                if is_notes:
                    if _PDF_NOTE_HEADING.match(line) and len(_PDF_NUM.findall(" " + line)) <= 1 and _next_note(line, note_seq):
                        note_seq = _note_number(line)
                        note_heading, note_closed, sub = re.sub(r"^\s*X+\s*", "", line.strip()), False, ""
                        continue
                    if _PDF_PERIOD.search(line):
                        continue               # repeated column header inside a note
                nums = list(_PDF_NUM.finditer(" " + line))
                if len(nums) < len(labels):
                    if line.strip() and not nums:
                        if (not is_notes and rows and last_row_line == i - 1
                                and _continues_label(rows[-1].label, line.strip())):
                            rows[-1].label = f"{rows[-1].label} {line.strip()}"     # a label wrapped under its figures
                            last_row_line = i
                            continue
                        text_line = (i, heading, section)
                        heading = line.strip()
                        sub = line.strip()
                        section = (heading if SECTION_HEAD.search(heading) else
                                   ("" if SECTION_END.search(heading) else section))
                    continue
                tail = nums[-len(labels):]
                label = (" " + line)[:tail[0].start()].strip(" .:")
                mnote = None
                if not is_notes:
                    # note references written out ("2.2, 2.4.2 and 2.21", "2.20.1") are not figure columns
                    mref_list = re.search(r"\s+(\d{1,2}(?:\.\d+)+(?:\s*(?:&|,|and)\s*\d{1,2}(?:\.\d+)*)*|"
                                          r"\d{1,2}(?:\.\d+)*(?:\s*(?:&|,|and)\s*\d{1,2}(?:\.\d+)*)+)\s*$", label)
                    if mref_list:
                        nums = nums[:len(nums) - len(labels)]
                        nums = [m for m in nums if m.start() < mref_list.start() + 1] + tail
                multi = len(nums) - len(labels) >= 2     # e.g. quarter columns before the year columns
                if multi:
                    label = re.sub(r"(?:\s+(?:\(?-?[\d,]+(?:\.\d+)?\)?|[-–—]))+$", "", label).strip(" .:")
                if is_notes and not label and not multi and note_heading:
                    # an unlabelled figure line in a note is the total of the lines above it (a sub-total when
                    # more follow): notes.blocks decides from the figures which lines it closes
                    vals = {lab: parse_number(m.group(0)) for lab, m in zip(labels, tail)}
                    vals = {kk: v for kk, v in vals.items() if v is not None}
                    if vals:
                        rows.append(SourceRow(key=f"{display_name}|{pk}|L{i}", label="Total", values=vals,
                                              cells={kk: f"{pc} line {i}" for kk in vals}, heading=note_heading))
                    continue
                if not label.strip("()[]-–—.,0123456789 ") or (not is_notes and _PDF_PERIOD.search(label)):
                    continue                   # a wrapped label's figures, or a sentence quoting a date
                if not is_notes and any(m.start() < tail[-1].end() - 1 and m.end() > tail[0].start() - 1
                                        and not m.group(0).strip().isdigit() for m in _PDF_PERIOD.finditer(line)):
                    continue                   # the "figures" are a year ("Annual Report 2025-26"): a running footer
                if (not is_notes and text_line and text_line[0] == i - 1 and label[:1].islower()
                        and _continues_label(heading, label)):
                    # a label wrapped above its figures: "Bank balances other than cash and" / "cash equivalents 9 8"
                    label, heading, section = f"{heading} {label}", text_line[1], text_line[2]
                if not is_notes and not multi:
                    # trailing note number(s) -> row.note, e.g. "... 21" or "... 3 & 32" or "... 5(a)"
                    mnote = re.search(r"\s+(\d{1,2}(?:\.\d+)*(?:\s?\([a-z]{1,4}\))?(?:\s*(?:&|,|and)\s*\d{1,2}(?:\.\d+)*(?:\s?\([a-z]{1,4}\))?)*)\s*&?$", label)
                    if mnote:
                        label = label[:mnote.start()].strip()
                vals = {lab: parse_number(m.group(0)) for lab, m in zip(labels, tail)}
                vals = {kk: v for kk, v in vals.items() if v is not None}
                if is_notes:
                    if not label:
                        # an unlabelled figure line closes the note's main breakdown: it is the note total.
                        # Anything after it (disaggregations, reconciliations) is a separate table.
                        if note_heading and not note_closed and vals:
                            rows.append(SourceRow(key=f"{display_name}|{pk}|L{i}", label="Total", values=vals,
                                                  cells={kk: f"{pc} line {i}" for kk in vals}, heading=note_heading))
                        continue
                    heading = note_heading if (note_heading and not note_closed) else (sub or "")
                if not label or DERIVED_LABEL.search(label):
                    continue
                note = mnote.group(1) if mnote else None
                mref = NOTE_REF.search(label)
                if mref:
                    note = note or mref.group(1)
                    label = (label[:mref.start()] + label[mref.end():]).strip(" -–:,") or label
                rows.append(SourceRow(key=f"{display_name}|{pk}|L{i}", label=label, values=vals,
                                      cells={kk: f"{pc} line {i}" for kk in vals}, heading=heading, note=note,
                                      section=section))
                last_row_line = i
                if SECTION_TOTAL.match(label):
                    section = ""
                if _PDF_BS_END.match(label):
                    closed = True              # the balance sheet's closing total: nothing of it follows
            seg_rows = rows[seg_at:] if seg_at is not None else []
            rows = rows[:seg_at] if seg_at is not None else rows
            if len(seg_rows) >= 2:
                _link_neighbours(seg_rows)
                out.append(_classify(SourceTable(file=display_name, sheet=None, page=pno, orientation="columns",
                                                 unit=unit, unit_evidence=None, periods=labels, rows=seg_rows,
                                                 title=seg_rows[0].heading, part=_SIDE[side], scope=doc_scope,
                                                 in_statements=is_notes or statement_page), "segments"))
            if runs_on and rows and _repeats(prev["table"].rows, rows):
                runs_on = False                # the same lines again: a second statement (another entity, a restatement)
            if runs_on and rows:
                t = prev["table"]
                t.rows.extend(rows)
                t.part = f"–{pno}" if pno != t.page else ("" if t.part in ("left", "right") else t.part)
                t.unit = t.unit or unit
                _link_neighbours(t.rows)
                prev.update(part=part_i, closed=closed or seg_at is not None, heading=heading, section=section)
                continue
            prev = None
            if len(rows) >= 2:
                _link_neighbours(rows)
                t = SourceTable(file=display_name, sheet=None, page=pno, orientation="columns", unit=unit,
                                unit_evidence=unit_line, periods=labels, rows=rows, title=title, part=_SIDE[side],
                                scope=scope_of(title) or doc_scope, in_statements=is_notes or statement_page)
                out.append(_classify(t, "notes" if is_notes else _statement_kind(_PDF_CONT.sub("", title))))
                if not is_notes and statement_page and t.classification in ("pnl", "bs", "cashflow"):
                    prev = {"table": t, "part": part_i, "closed": closed or seg_at is not None,
                            "heading": heading, "section": section}
    return out
