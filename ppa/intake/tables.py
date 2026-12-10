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
NOTE_REF = re.compile(r"\(?\s*(?:refer\s+)?note\s*(?:no\.?\s*)?(\d{1,2}(?:\.\d{1,2})?)\s*\)?", re.I)
NOTE_CELL = re.compile(r"^\s*(\d{1,2}(?:\.\d{1,2})?)\s*$")
# a balance sheet heading that says which side of the 12-month line the rows below it sit on
SECTION_HEAD = re.compile(r"\b(?:non[\s-]?current|long[\s-]?term|current)\b(?!\s+(?:tax|maturit|portion|investments?\b))",
                          re.I)
# a heading that leaves both sides ('Equity', "Stockholders' equity", 'Liabilities')
SECTION_END = re.compile(r"\bequity\b|\bshareholders'? funds\b|^\s*liabilities\s*:?\s*$", re.I)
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
    part: str = ""                        # PDF: "left" / "right" half of a two-page spread, or "–2" (runs on to p.2)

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
    found = {i: p for i, c in enumerate(cells) if (p := parse_period(c)) is not None}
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
    heading = ""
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
                              cells=cells, heading=heading, note=note))
    for i, row in enumerate(rows):
        row.prev_label = rows[i - 1].label if i else ""
        row.next_label = rows[i + 1].label if i + 1 < len(rows) else ""
    if len(rows) < 2:
        return None
    return SourceTable(file=file, sheet=sheet, page=page, orientation="columns", unit=unit,
                       unit_evidence=unit_ev, periods=list(labels.values()), rows=rows, title=title,
                       footnotes=[x for x in trailing if len(x) > 12])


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
            t = extract_grid(grid, display_name, ws.title, None,
                             lambda r, c: f"{get_column_letter(c + 1)}{r + 1}",
                             default_kind=_default_kind(ws.title, sheet_overrides.get(ws.title)))
            if t:
                tables.append(_classify(t, sheet_overrides.get(ws.title)))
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
                tables.append(_classify(t, sheet_overrides.get(sh.name)))
    elif ext == ".csv":
        with path.open(encoding="utf-8-sig", errors="replace", newline="") as fh:
            grid = [row[:60] for _, row in zip(range(400), csv.reader(fh))]
        t = extract_grid(grid, display_name, path.stem, None,
                         lambda r, c: f"{get_column_letter(c + 1)}{r + 1}", _default_kind(path.stem, None))
        if t:
            tables.append(_classify(t, None))
    elif ext == ".pdf":
        tables.extend(_tables_from_pdf(path, display_name))
    return tables, notes


def _default_kind(name: str, override: str | None) -> str:
    if override == "projections":
        return "E"
    return "E" if re.search(r"projection|forecast|budget|plan|bp\b|pfi", name, re.I) else "A"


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
_PDF_PERIOD = re.compile(r"(\b" + _MON + r"\s+\d{1,2}(?:st|nd|rd|th)?,?\s+\d{4}\b|"          # March 31, 2025
                         r"\b\d{1,2}(?:st|nd|rd|th)?\s+" + _MON + r",?\s+\d{4}\b|"          # 31 March 2025
                         r"(?:FY\s?)?\b\d{4}\s?[-–]\s?\d{2,4}\b|FY\s?'?\d{2,4}\s?[AEP]?|\b(?:Mar|March)[\s-]'?\d{2,4}\b|"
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
_PDF_NOTE_HEADING = re.compile(r"^\s*\d{1,2}\.\s+[A-Z][A-Za-z]")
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
    """Page text without phantom spaces: some PDFs (e.g. exchange filings) draw a space glyph on top of a
    digit, so "17,407" extracts as "1 7,407". A space that overlaps a visible character is dropped; real
    spaces (in the gaps between glyphs) are kept."""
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
        return page.extract_text() or ""
    return page.filter(lambda o: o.get("object_type") != "char" or not phantom(o)).extract_text() or ""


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


def _same_entity_scope(a: str, b: str) -> bool:
    """A standalone statement never runs on into a consolidated one (or the other way round)."""
    sa = {w for w in ("standalone", "consolidated") if w in a.lower()}
    sb = {w for w in ("standalone", "consolidated") if w in b.lower()}
    return not (sa and sb and sa != sb)


def _tables_from_pdf(path: Path, display_name: str) -> list[SourceTable]:
    import pdfplumber
    out = []
    note_heading, note_closed = "", False          # notes run across pages ("(Contd.)")
    note_seq: tuple[int, ...] | None = None        # number of the last note opened
    in_notes = False
    # the statement table read from the part (page, or half of a spread) before this one, and whether it ended
    # there (signatures / "see accompanying notes" / its closing total): a statement that did not end runs on
    prev: dict[str, Any] | None = None
    with pdfplumber.open(str(path)) as pdf:
        parts = [(pno, side, half) for pno, page in enumerate(pdf.pages, 1) for side, half in _spread_halves(page)]
        for part_i, (pno, side, page) in enumerate(parts):
            pk = f"p{pno}{side}"                         # row keys: unique per half of a spread
            pc = f"p{pno}" + (f" {_SIDE[side]}" if side else "")    # what a reviewer reads: "p1 right line 9"
            lines = _page_text(page).splitlines()
            header_idx, periods = None, []
            for i, line in enumerate(lines[:40]):
                found = [parse_period(m.group(0)) for m in _PDF_PERIOD.finditer(line)]
                found = [p for p in found if p]
                found = [p for k, p in enumerate(found) if p not in found[:k]]
                if len(found) >= 2 and len(found) > len(periods):
                    header_idx, periods = i, found
            if header_idx is None:
                continue
            statement_page = any(_PDF_TITLE.match(_PDF_CONT.sub("", l)) for l in lines[:5])
            if any(_PDF_NOTES_PAGE.search(l) for l in lines[:8]) and not statement_page:
                in_notes = True                # every later page of the file is notes, until a statement
            elif statement_page:
                in_notes, note_seq = False, None
            is_notes = in_notes
            default_kind = "A" if is_notes else _default_kind(" ".join(lines[:5]), None)
            labels = [p.label(default_kind) for p in periods]
            unit = detect_unit(lines[:header_idx + 2])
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
            rows, heading, sub = [], (prev["heading"] if runs_on else ""), ""
            closed = False
            seg_at = None                      # index in rows where a segment-wise block starts
            start = 0 if is_notes else header_idx + 1
            last_row_line = None               # line index of the last row read, for wrapped labels
            text_line = None                   # (line index, heading before it) of the last text-only line
            for i, line in enumerate(lines[start:], start=start + 1):
                if _PDF_FOOTER.search(line):
                    closed = True
                    break                      # signatures / "accompanying notes" / page footer
                if not is_notes and seg_at is None and _PDF_SEGMENT.search(line):
                    seg_at = len(rows)         # revenue / results by segment: a separate, reference table
                    heading = line.strip()
                    continue
                if is_notes:
                    if _PDF_NOTE_HEADING.match(line) and _next_note(line, note_seq):
                        note_seq = _note_number(line)
                        note_heading, note_closed, sub = line.strip(), False, ""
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
                        text_line = (i, heading)
                        heading = line.strip()
                        sub = line.strip()
                    continue
                tail = nums[-len(labels):]
                label = (" " + line)[:tail[0].start()].strip(" .:")
                mnote = None
                multi = len(nums) - len(labels) >= 2     # e.g. quarter columns before the year columns
                if multi:
                    label = re.sub(r"(?:\s+(?:\(?-?[\d,]+(?:\.\d+)?\)?|[-–—]))+$", "", label).strip(" .:")
                if not label.strip("()[]-–—.,0123456789 ") or (not is_notes and _PDF_PERIOD.search(label)):
                    continue                   # a wrapped label's figures, or a sentence quoting a date
                if not is_notes and any(m.start() < tail[-1].end() - 1 and m.end() > tail[0].start() - 1
                                        and not m.group(0).strip().isdigit() for m in _PDF_PERIOD.finditer(line)):
                    continue                   # the "figures" are a year ("Annual Report 2025-26"): a running footer
                if (not is_notes and text_line and text_line[0] == i - 1 and label[:1].islower()
                        and _continues_label(heading, label)):
                    # a label wrapped above its figures: "Bank balances other than cash and" / "cash equivalents 9 8"
                    label, heading = f"{heading} {label}", text_line[1]
                if not is_notes and not multi:
                    # trailing note number(s) -> row.note, e.g. "... 21" or "... 3 & 32" or "... 5(a)"
                    mnote = re.search(r"\s+(\d{1,2}(?:\.\d+)?(?:\s?\([a-z]{1,4}\))?(?:\s*(?:&|,|and)\s*\d{1,2}(?:\.\d+)?(?:\s?\([a-z]{1,4}\))?)*)\s*&?$", label)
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
                            note_closed = True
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
                                      cells={kk: f"{pc} line {i}" for kk in vals}, heading=heading, note=note))
                last_row_line = i
                if _PDF_BS_END.match(label):
                    closed = True              # the balance sheet's closing total: nothing of it follows
            seg_rows = rows[seg_at:] if seg_at is not None else []
            rows = rows[:seg_at] if seg_at is not None else rows
            if len(seg_rows) >= 2:
                _link_neighbours(seg_rows)
                out.append(_classify(SourceTable(file=display_name, sheet=None, page=pno, orientation="columns",
                                                 unit=unit, unit_evidence=None, periods=labels, rows=seg_rows,
                                                 title=seg_rows[0].heading, part=_SIDE[side]), "segments"))
            if runs_on and rows and _repeats(prev["table"].rows, rows):
                runs_on = False                # the same lines again: a second statement (another entity, a restatement)
            if runs_on and rows:
                t = prev["table"]
                t.rows.extend(rows)
                t.part = f"–{pno}" if pno != t.page else ("" if t.part in ("left", "right") else t.part)
                t.unit = t.unit or unit
                _link_neighbours(t.rows)
                prev.update(part=part_i, closed=closed or seg_at is not None, heading=heading)
                continue
            prev = None
            if len(rows) >= 2:
                _link_neighbours(rows)
                t = SourceTable(file=display_name, sheet=None, page=pno, orientation="columns", unit=unit,
                                unit_evidence=next((l for l in lines[:header_idx + 2] if detect_unit([l])), None),
                                periods=labels, rows=rows, title=title, part=_SIDE[side])
                out.append(_classify(t, "notes" if is_notes else _statement_kind(_PDF_CONT.sub("", title))))
                if not is_notes and statement_page and t.classification in ("pnl", "bs", "cashflow"):
                    prev = {"table": t, "part": part_i, "closed": closed or seg_at is not None, "heading": heading}
    return out
