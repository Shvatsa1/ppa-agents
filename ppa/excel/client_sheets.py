"""The client's own files inside the output workbook, and the links from them to Master Data.

    client file  ->  client sheet (C1 ..., C2 ...)  ->  Master Data  ->  FSA-PL / FSA -BS

Every file the Data Entry agent read gets its own tab(s) at the end of the workbook:
  * Excel: each visible sheet is copied cell for cell at the SAME addresses, so D16 here is D16 in the client's
    file. Results are copied, not the client's formulas: those can point at other files, and what was read has
    to stay what the client sent.
  * CSV and old .xls: converted the same way.
  * PDF: one tab per file, one row per printed line with its page and line number, figures in their own cells.

A Master Data figure is then a formula over those cells, e.g. ='C1 P&L'!D16*'Client Files'!$G$7, where the
Client Files cell holds the unit conversion. A link is written only when the cells it points at give exactly the
figure the agent read; otherwise the figure stays typed and is listed as not linked. Nothing is guessed.
"""
from __future__ import annotations

import csv
import re
from copy import copy
from dataclasses import dataclass, field
from datetime import datetime
from functools import lru_cache
from pathlib import Path

from openpyxl import load_workbook
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils import get_column_letter
from openpyxl.worksheet.hyperlink import Hyperlink

from ppa.intake import units
from ppa.intake.tables import _PDF_NUM, _PDF_PERIOD, _page_text, parse_number
from ppa.state.models import DealState

INDEX_SHEET, CHECK_SHEET = "Client Files", "Link Check"
MAX_ROWS, MAX_COLS = 5000, 100            # per copied sheet (the table reader itself looks at 400 x 60)
ALL_PAGES_UP_TO = 40                      # longer PDFs: only the pages that hold a table the agent read
TOLERANCE = 1e-5                          # Master Data figures are kept to six decimals
HEAD_FILL, HEAD_FONT = PatternFill("solid", fgColor="4F2D7F"), Font(bold=True, color="FFFFFF")
USED_FILL = PatternFill("solid", fgColor="E2F0D9")       # client cells that feed the FSA
TAB_COLOUR = "70AD47"
LINK_FONT = "00612E"                      # green = a link to another sheet, the usual modelling convention
TYPED_FONT = "0000FF"                     # blue = typed figure
KINDS = {"pnl": "P&L", "bs": "Balance sheet", "cashflow": "Cash flow", "projections": "Projections",
         "notes": "Notes to accounts", "segments": "Segments", "customer_list": "Customer list",
         "order_book": "Order book", "headcount": "Headcount", "fixed_asset_register": "Fixed asset register"}


def quoted(sheet: str) -> str:
    return "'" + sheet.replace("'", "''") + "'"


def tab_name(text: str, taken: set[str]) -> str:
    """A valid sheet name: 31 characters, none of []:*?/\\, not used yet (Excel ignores case)."""
    base = re.sub(r"\s+", " ", re.sub(r"[\[\]:*?/\\\x00-\x1f]", " ", text)).strip(" '") or "Client"
    name, i = base[:31].rstrip(" '"), 2
    while name.lower() in taken:
        tail = f" ({i})"
        name, i = base[:31 - len(tail)].rstrip(" '") + tail, i + 1
    taken.add(name.lower())
    return name


@dataclass
class Tab:
    title: str
    file: str
    stored: str
    sheet: str | None                     # None: a PDF
    how: str
    kinds: list[str] = field(default_factory=list)
    places: str = ""
    note: str = ""
    rows: dict[tuple[int, int], int] = field(default_factory=dict)       # PDF (page, line) -> row
    first_col: dict[int, int] = field(default_factory=dict)              # PDF page -> column of its first year
    links: dict[str, int] = field(default_factory=dict)                  # unit -> figures linked
    index_row: dict[str, int] = field(default_factory=dict)              # unit -> row on Client Files


class ClientBook:
    """The client tabs of one output workbook. build() writes them; term() gives a figure's link."""

    def __init__(self, wb, state: DealState, upload_dir: Path):
        self.wb, self.state, self.upload_dir = wb, state, upload_dir
        self.base = state.financials.unit or state.deal.base_unit
        self.tabs: list[Tab] = []
        self.left_out: list[tuple[str, str, str]] = []       # (file, sheet / pages, why it has no tab)
        self._by_sheet: dict[tuple[str, str | None], Tab] = {}
        self.feeds: dict[tuple[str, str], list[str]] = {}    # (tab, cell) -> Master Data cells linked to it
        self.index_title = self.check_title = ""

    # ------------------------------------------------------------------------------------- building
    def build(self) -> "ClientBook":
        fin = self.state.financials
        taken = {n.lower() for n in self.wb.sheetnames} | {"master data", "master data (ppa)"}
        self.index_title = tab_name(INDEX_SHEET, taken)
        self.check_title = tab_name(CHECK_SHEET, taken)
        files = {f.name: f for f in self.state.files}
        linked: dict[str, set[tuple]] = {}
        for part in self._parts():
            linked.setdefault(part["stored"], set()).add((part["sheet"], part["cell"]))
        n = 0
        for stored in fin.source_files:
            f = files.get(stored)
            path = self.upload_dir / stored
            if f is None or not path.exists():
                self.left_out.append((f.original_name if f else stored, "", "The file is no longer on the deal."))
                continue
            n += 1
            try:
                if path.suffix.lower() == ".pdf":
                    self._pdf(n, f, path, taken)
                else:
                    self._grid(n, f, path, taken, linked.get(stored, set()))
            except Exception as exc:          # its figures stay typed and are listed as not linked
                self.left_out.append((f.original_name, "", f"Could not be copied ({type(exc).__name__}: {exc})."))
        for f in self.state.files:
            if f.name not in fin.source_files and f.role in ("client_data", "deal_doc"):
                self.left_out.append((f.original_name, "", "Deal document; holds no P&L or balance sheet lines."
                                      if f.role == "deal_doc" else
                                      "Not read in the last run (a duplicate, or uploaded since)."))
        row = 6
        for t in self.tabs:                   # one Client Files row per unit a tab's figures are in
            for u in self._units(t) or [""]:
                t.index_row[u] = row
                row += 1
        return self

    def _parts(self):
        fin = self.state.financials
        for r in fin.master_rows:
            for ps in (r.get("parts") or {}).values():
                yield from ps
        for per in fin.client_totals.values():
            yield from per.values()

    def _units(self, t: Tab) -> list[str]:
        out: list[str] = []
        for part in self._parts():
            if self._tab(part) is t and (part.get("unit") or "") not in out:
                out.append(part.get("unit") or "")
        return sorted(out)

    def _add(self, tab: Tab, sheet_key: str | None):
        ws = self.wb.create_sheet(tab.title)
        ws.sheet_properties.tabColor = TAB_COLOUR
        self.tabs.append(tab)
        self._by_sheet[(tab.stored, sheet_key)] = tab
        return ws

    def _kinds(self, stored: str, sheet: str | None) -> list[str]:
        found = [t["classification"] for t in self.state.financials.source_tables
                 if t["stored"] == stored and t["sheet"] == sheet]
        if not found and sheet is not None:
            f = next((f for f in self.state.files if f.name == stored), None)
            found = [s.classification for s in (f.sheets if f else []) if s.name == sheet]
        return list(dict.fromkeys(KINDS[k] for k in found if k in KINDS))

    # ---- Excel, .xls, .csv
    def _grid(self, n: int, f, path: Path, taken: set[str], linked: set[tuple]) -> None:
        ext = path.suffix.lower()
        if ext in (".xlsx", ".xlsm"):
            src = load_workbook(path, data_only=True)
            for ws in src.worksheets:
                if ws.sheet_state != "visible":
                    self.left_out.append((f.original_name, ws.title, "Hidden in the client's file, so not read or copied."))
                    continue
                tab = self._grid_tab(n, f, ws.title, taken, "Copied cell for cell")
                out = self._add(tab, ws.title)
                rows, cols = min(ws.max_row, MAX_ROWS), min(ws.max_column, MAX_COLS)
                self._copy_sheet(ws, out, rows, cols)
                self._cut_note(tab, ws.max_row, ws.max_column)
                self._as_numbers(out, tab, {c for s, c in linked if s == ws.title})
        elif ext == ".xls":
            import xlrd
            book = xlrd.open_workbook(str(path))
            for sh in book.sheets():
                if sh.visibility:
                    self.left_out.append((f.original_name, sh.name, "Hidden in the client's file, so not read or copied."))
                    continue
                tab = self._grid_tab(n, f, sh.name, taken, "Converted from .xls, cell for cell")
                out = self._add(tab, sh.name)
                for r in range(min(sh.nrows, MAX_ROWS)):
                    for c in range(min(sh.ncols, MAX_COLS)):
                        v = sh.cell_value(r, c)
                        if sh.cell_type(r, c) == xlrd.XL_CELL_DATE:
                            try:
                                v = xlrd.xldate_as_datetime(v, book.datemode)
                            except Exception:
                                pass
                        elif sh.cell_type(r, c) == xlrd.XL_CELL_ERROR:
                            v = xlrd.error_text_from_code.get(v, "#N/A")
                        _put(out, r + 1, c + 1, v)
                self._cut_note(tab, sh.nrows, sh.ncols)
                self._as_numbers(out, tab, {c for s, c in linked if s == sh.name})
                _widths(out)
        elif ext == ".csv":
            tab = self._grid_tab(n, f, path.stem, taken, "Converted from CSV, cell for cell")
            out = self._add(tab, path.stem)
            count = 0
            with path.open(encoding="utf-8-sig", errors="replace", newline="") as fh:
                for r, row in enumerate(csv.reader(fh), 1):
                    count = r
                    if r <= MAX_ROWS:
                        for c, v in enumerate(row[:MAX_COLS], 1):
                            num = parse_number(v) if re.search(r"\d", v) and not re.match(r"\s*0\d", v) else None
                            _put(out, r, c, v if num is None else num)
            self._cut_note(tab, count, 0)
            self._as_numbers(out, tab, {c for _, c in linked})
            _widths(out)

    def _grid_tab(self, n, f, sheet: str, taken, how: str) -> Tab:
        return Tab(title=tab_name(f"C{n} {sheet}", taken), file=f.original_name, stored=f.name, sheet=sheet, how=how,
                   kinds=self._kinds(f.name, sheet), places=sheet)

    @staticmethod
    def _cut_note(tab: Tab, rows: int, cols: int) -> None:
        if rows > MAX_ROWS or cols > MAX_COLS:
            tab.note = f"Only the first {MAX_ROWS:,} rows and {MAX_COLS} columns are copied ({rows:,} rows in the file)."

    @staticmethod
    def _copy_sheet(ws, out, rows: int, cols: int) -> None:
        for row in ws.iter_rows(min_row=1, max_row=rows, max_col=cols):
            for cell in row:
                if cell.value is None and not cell.has_style:
                    continue
                new = _put(out, cell.row, cell.column, cell.value)
                if cell.has_style:
                    new.font, new.fill, new.border = copy(cell.font), copy(cell.fill), copy(cell.border)
                    new.alignment, new.number_format = copy(cell.alignment), cell.number_format
        for key, d in ws.column_dimensions.items():
            o = out.column_dimensions[key]
            o.width, o.hidden, o.min, o.max = d.width, d.hidden, d.min, d.max
        for r, d in ws.row_dimensions.items():
            if r <= rows and (d.height or d.hidden):
                out.row_dimensions[r].height, out.row_dimensions[r].hidden = d.height, d.hidden
        for m in ws.merged_cells.ranges:
            if m.max_row <= rows and m.max_col <= cols:
                out.merge_cells(str(m))
        out.freeze_panes = ws.freeze_panes
        out.sheet_view.showGridLines = ws.sheet_view.showGridLines

    @staticmethod
    def _as_numbers(ws, tab: Tab, cells: set[str]) -> None:
        """A figure the client typed as text ("1,204.5", "(45)", "-") is turned into the number it says:
        Excel cannot calculate with text."""
        turned = 0
        for ref in sorted(x for x in cells if x):
            cell = ws[ref]
            if isinstance(cell.value, str) and (num := parse_number(cell.value)) is not None:
                cell.value = num
                cell.number_format = _fmt(str(ref), cell.value) if cell.number_format in ("General", "@") else cell.number_format
                turned += 1
        if turned:
            tab.note = " ".join(x for x in (tab.note, f"{turned} figure(s) stored as text in the client's file are "
                                            "numbers here.") if x)

    # ---- PDF
    def _pdf(self, n: int, f, path: Path, taken: set[str]) -> None:
        read = [t for t in self.state.financials.source_tables if t["stored"] == f.name]
        wanted = sorted({t["page"] for t in read})
        scan = path.with_name(path.name + ".scan.json")
        total, pages = pdf_lines(str(path), path.stat().st_mtime, tuple(wanted), scan.stat().st_mtime if scan.exists() else 0.0)
        pages = {p: ls for p, ls in pages.items() if any(x.strip() for x in ls)}
        if not pages:
            self.left_out.append((f.original_name, f"{total} page(s)", "No readable text (a scan), so not converted."))
            return
        tab = Tab(title=tab_name(f"C{n} {Path(f.original_name).stem}", taken), file=f.original_name, stored=f.name,
                  sheet=None, how="Converted from PDF, line by line", kinds=self._kinds(f.name, None),
                  places="page " + _spans(sorted(pages)) + f" of {total}")
        if len(pages) < total:
            tab.note = "Pages with no table the agent could read are not converted."
        ws = self._add(tab, None)
        ws["A1"] = f"{f.original_name}, converted to Excel"
        ws["A1"].font = Font(bold=True, size=12)
        ws["A2"] = "Every printed line of the page is one row; its figures sit in their own cells. Page and line numbers are the PDF's."
        ws["A2"].font = Font(italic=True, color="808080")
        ws.merge_cells("A1:C1")
        ws.merge_cells("A2:C2")
        ws["A2"].alignment = Alignment(wrap_text=True, vertical="top")
        ws.row_dimensions[2].height = 30
        row = 4
        widest = 4
        for p in sorted(pages):
            tables = [t for t in read if t["page"] == p]
            years = max((t["periods"] for t in tables), key=len, default=[])
            rows_read = {i for t in tables for i in t["lines"]}
            start = min(rows_read, default=10 ** 6)         # addresses, dates and headers above the table stay text
            split = [_split_line(line, len(years), i in rows_read) if i >= start else (line.strip(), [], [])
                     for i, line in enumerate(pages[p], 1)]
            extra = max((len(x[1]) for x in split), default=0)
            first = tab.first_col[p] = 4 + extra
            last = max(first + len(years) - 1, 3)
            widest = max(widest, last)
            unit = next((t["unit"] for t in tables if t["unit"]), None)
            head = ["Page", "Line", f"Page {p}" + (": " + ", ".join(dict.fromkeys(KINDS.get(t["classification"], "Table") for t in tables))
                                                   if tables else ": no table with years")
                    + (f" (figures in {units.LABELS.get(unit, unit)})" if unit else "")]
            head += ["Other column"] * extra + [_year(y) for y in years]
            for c, h in enumerate(head, 1):
                cell = ws.cell(row=row, column=c, value=h)
                cell.fill, cell.font = HEAD_FILL, HEAD_FONT
                cell.alignment = Alignment(horizontal="left" if c == 3 else "center", vertical="center")
            row += 1
            for i, (text, others, figures) in enumerate(split, 1):
                ws.cell(row=row, column=1, value=p).font = Font(color="808080")
                ws.cell(row=row, column=2, value=i).font = Font(color="808080")
                _put(ws, row, 3, text or None)
                for c, tok in list(enumerate(others, first - len(others))) + list(enumerate(figures, first)):
                    num = parse_number(tok)
                    cell = _put(ws, row, c, tok if num is None else num)
                    if num is not None:
                        cell.number_format = _fmt(tok, num)
                tab.rows[(p, i)] = row
                row += 1
            row += 1
        for c, w in ((1, 6), (2, 6), (3, 62)):
            ws.column_dimensions[get_column_letter(c)].width = w
        for c in range(4, widest + 1):
            ws.column_dimensions[get_column_letter(c)].width = 14
        ws.freeze_panes = "D4"

    # -------------------------------------------------------------------------------------- linking
    def _tab(self, part: dict) -> Tab | None:
        return self._by_sheet.get((part["stored"], part["sheet"]))

    def cell_of(self, part: dict) -> tuple[Tab, str] | None:
        """(tab, cell) that holds this figure in the output workbook."""
        tab = self._tab(part)
        if tab is None or not part.get("cell"):
            return None
        if tab.sheet is not None:
            return tab, part["cell"]
        m = re.search(r"line (\d+)$", part["cell"])
        row = tab.rows.get((part["page"], int(m.group(1)))) if m else None
        return (tab, f"{get_column_letter(tab.first_col[part['page']] + part['col'])}{row}") if row else None

    def factor(self, part: dict, own_unit: bool) -> float:
        """Client unit -> the deal's unit; reference rows stay in the client's own unit."""
        u = part.get("unit")
        return 1.0 if own_unit or not u or u == self.base else units.convert(1.0, u, self.base)

    def link(self, parts: list[dict], figure: float | None, own_unit: bool = False) -> tuple[str | None, str]:
        """(formula text without "=", "") when the cells behind `parts` give exactly `figure`; (None, why) when
        they do not, so a wrong link is never written."""
        text, total = "", 0.0
        for part in parts:
            at = self.cell_of(part)
            if at is None:
                return None, f"{part['file']} has no tab in this workbook"
            tab, ref = at
            v = self.wb[tab.title][ref].value
            if isinstance(v, bool) or not isinstance(v, (int, float)):
                return None, f"{tab.title}!{ref} holds no figure"
            if abs(v - part["value"]) > 1e-9 * max(1.0, abs(v)):
                return None, f"{tab.title}!{ref} holds {v:,.2f}, not the {part['value']:,.2f} that was read"
            k = self.factor(part, own_unit)
            total += part["sign"] * v * k
            term = f"{quoted(tab.title)}!{ref}"
            if k != 1.0:
                term += f"*{quoted(self.index_title)}!$G${tab.index_row[part['unit']]}"
            text += ("-" if part["sign"] < 0 else "+" if text else "") + term
        if not parts:
            return None, "its place in the client's file was not recorded; run Data Entry again"
        if figure is not None and abs(total - figure) > TOLERANCE * max(1, len(parts)) + 1e-9 * abs(figure):
            return None, f"the client cells give {total:,.2f}, not {figure:,.2f}"
        return text, ""

    def used(self, parts: list[dict], master_ref: str, feeds_fsa: bool) -> list[str]:
        """Record a written link: which Master Data cell the client cells flow into. Returns the client cells."""
        out = []
        for part in parts:
            tab, ref = self.cell_of(part)
            u = part.get("unit") or ""
            tab.links[u] = tab.links.get(u, 0) + 1
            self.feeds.setdefault((tab.title, ref), []).append(master_ref)
            if feeds_fsa:
                self.wb[tab.title][ref].fill = USED_FILL
            out.append(f"{tab.title}!{ref}")
        return out

    # ---------------------------------------------------------------------------------- index sheet
    def write_index(self) -> None:
        ws = self.wb.create_sheet(self.index_title)
        ws["A1"] = "Client Files: what the client sent, and the tab that holds it"
        ws["A1"].font = Font(bold=True, size=13)
        ws["A2"] = ("How a figure flows: client tab (C1, C2, ...) → Master Data → FSA-PL / FSA -BS. Every step is a formula. "
                    "Client cells shaded green feed the FSA.")
        ws["A3"] = (f"'Multiply by' turns the client's unit into this workbook's unit ({units.LABELS.get(self.base, self.base)}). "
                    "The Master Data formulas use these cells.")
        for r in (1, 2, 3):
            ws.merge_cells(start_row=r, start_column=1, end_row=r, end_column=6)
        head = ["Tab", "Client file", "Sheet or pages", "What it holds", "How it got here", "Client's unit", "Multiply by",
                "Figures linked", "Note"]
        _header(ws, 5, head, [30, 46, 26, 28, 30, 16, 12, 10, 70])
        row = 6
        for t in self.tabs:
            for u, row in t.index_row.items():
                cell = ws.cell(row=row, column=1, value=t.title)
                cell.hyperlink = Hyperlink(ref=cell.coordinate, location=f"{quoted(t.title)}!A1")
                cell.font = Font(color="0563C1", underline="single")
                unit = units.LABELS.get(u, u) if u else None
                for c, v in enumerate([t.file, t.places, ", ".join(t.kinds) or "Not a P&L or balance sheet", t.how, unit], 2):
                    _put(ws, row, c, v)
                if u and u != self.base and u.split("_")[0] == self.base.split("_")[0]:
                    ws.cell(row=row, column=7, value=f"={units.FACTORS[u]:.0f}/{units.FACTORS[self.base]:.0f}")
                elif u:
                    ws.cell(row=row, column=7, value=1)
                ws.cell(row=row, column=8, value=t.links.get(u, 0))
                other = u and u.split("_")[0] != self.base.split("_")[0]
                _put(ws, row, 9, " ".join(x for x in (t.note, f"Kept in {unit}, for reference: no exchange rate is assumed."
                                                      if other else "") if x) or None)
        row = max([5] + [r for t in self.tabs for r in t.index_row.values()]) + 1
        if self.left_out:
            row += 1
            ws.cell(row=row, column=1, value="Not in this workbook").font = Font(bold=True)
            for file, place, why in self.left_out:
                row += 1
                for c, v in ((2, file), (3, place or None), (9, why)):
                    _put(ws, row, c, v)
        ws.freeze_panes = "B6"

    # ---------------------------------------------------------------------------------- check sheet
    def write_check(self, md_title: str, periods: list[str], trace: list[dict], fsa_cells: dict[tuple[str, str], str],
                    labels: dict[str, str], signs: dict[str, int]) -> None:
        """Live proof that the chain holds: (1) the client's own totals against GT's computed totals, (2) every
        Master Data figure against the figure the agent read, worked out separately in Python."""
        ws = self.wb.create_sheet(self.check_title)
        ws["A1"] = "Link Check: client files → Master Data → FSA"
        ws["A1"].font = Font(bold=True, size=13)
        links = [t for t in trace if t["status"] == "linked"]
        ws["A2"] = "Figures linked to a client tab"
        ws["C2"] = len(links)
        ws["A3"] = "Figures typed, not linked (blue in Master Data)"
        ws["C3"] = len(trace) - len(links)
        ws["A4"] = "Largest difference between a link and the figure read"
        for r in (2, 3, 4):
            ws.cell(row=r, column=3).font = Font(bold=True)
        _header(ws, 6, ["1. Totals: the client's own total against the FSA sheet", "", "Client cell (first year)"]
                + [_year(p) for p in periods], [46, 28, 40] + [14] * max(len(periods), 5))
        row = 7
        grey, red = Font(color="808080"), Font(bold=True, color="C00000")
        for sid, per in sorted(self.state.financials.client_totals.items(), key=lambda kv: list(labels).index(kv[0])):
            rows = {p: (self.link([per[p]], None)[0], fsa_cells.get((sid, p))) for p in periods if p in per}
            rows = {p: x for p, x in rows.items() if x[0] and x[1]}
            if not rows:
                continue
            ws.cell(row=row, column=1, value=labels[sid]).font = Font(bold=True)
            first = self.cell_of(per[next(iter(rows))])
            ws.cell(row=row, column=3, value=f"{first[0].title}!{first[1]}").font = grey
            for i, text in enumerate(("Client's own total", "FSA sheet (GT's formula)", "Difference")):
                ws.cell(row=row + i, column=2, value=text).font = Font(bold=i == 2)
            for c, p in enumerate(periods, 4):
                if p not in rows:
                    continue
                L = get_column_letter(c)
                sheet, ref = rows[p][1].rsplit("!", 1)
                minus = "-" if signs.get(sid, 1) < 0 else ""
                for i, f in enumerate((f"={rows[p][0]}", f"={minus}{quoted(sheet)}!{ref}", f"=ROUND({L}{row + 1}-{L}{row},2)")):
                    cell = ws.cell(row=row + i, column=c, value=f)
                    cell.number_format = '#,##0.0;(#,##0.0);"-"' if i < 2 else '#,##0.00;[Red](#,##0.00);"-"'
                    cell.font = Font(bold=True) if i == 2 else Font(color=LINK_FONT)
            row += 3
        if row == 7:
            ws.cell(row=7, column=1, value="The client's files carry no totals to compare with.").font = grey
            row = 8
        ws.cell(row=row, column=1, value="Both lines are live formulas. Small differences are the client's rounding; a large one means the client's lines "
                                         "do not add up to its own total, or a line is still to be mapped.").font = Font(italic=True, color="808080")
        row += 2
        head = row
        for c, h in enumerate(["2. Every figure: client line", "Goes to FSA line", "Client cell(s)", "Year", "Master Data cell",
                               "Figure read from the file", "Figure in Master Data", "Difference", "Status"], 1):
            cell = ws.cell(row=head, column=c, value=h)
            cell.fill, cell.font = HEAD_FILL, HEAD_FONT
            cell.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)
        row += 1
        for t in trace:
            _put(ws, row, 1, t["label"])
            _put(ws, row, 2, t["fsa"])
            _put(ws, row, 3, " + ".join(t["client"]) or None)
            ws.cell(row=row, column=4, value=_year(t["period"]))
            ws.cell(row=row, column=5, value=t["ref"])
            if t["read"] is not None:
                ws.cell(row=row, column=6, value=t["read"])
            ws.cell(row=row, column=7, value=f"={quoted(md_title)}!{t['ref']}").font = Font(color=LINK_FONT)
            if t["status"] == "linked":
                ws.cell(row=row, column=8, value=f"=ROUND(ABS(G{row}-F{row}),4)")
            _put(ws, row, 9, "Linked" if t["status"] == "linked" else t["why"])
            for c in (6, 7, 8):
                ws.cell(row=row, column=c).number_format = '#,##0.00;(#,##0.00);"-"'
            if t["status"] != "linked":
                ws.cell(row=row, column=9).font = red if t["status"] == "typed" else Font(color=TYPED_FONT)
            row += 1
        ws["C4"] = f"=MAX(H{head + 1}:H{max(row - 1, head + 1)})"
        ws["C4"].number_format = "#,##0.0000"
        ws.freeze_panes = "B7"


# ------------------------------------------------------------------------------------------- helpers
def _put(ws, row: int, col: int, v):
    """Client text stays text: a label that starts with "=" must not become a formula."""
    if isinstance(v, str):
        v = re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f\ufffe\uffff]", "", v)     # Excel cannot store these
    if isinstance(v, datetime) and v.tzinfo is not None:
        v = v.replace(tzinfo=None)
    cell = ws.cell(row=row, column=col)
    if v is None or v == "":
        return cell
    cell.value = v
    if isinstance(v, str) and (v.startswith("=") or v.startswith("#")):
        cell.data_type = "s"
    return cell


def _fmt(token: str, v: float) -> str:
    """A number format with as many decimals as the client printed."""
    dec = len(token.rstrip(")").split(".")[1]) if "." in token else min(len(f"{v:.6f}".rstrip("0").split(".")[1]), 4)
    n = "#,##0" + ("." + "0" * dec if dec else "")
    return f'{n};({n});"-"'


def _header(ws, row: int, head: list[str], widths: list[int]) -> None:
    for c, (h, w) in enumerate(zip(head, widths), 1):
        cell = ws.cell(row=row, column=c, value=h)
        cell.fill, cell.font = HEAD_FILL, HEAD_FONT
        cell.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)
        ws.column_dimensions[get_column_letter(c)].width = w


def _widths(ws) -> None:
    for col in ws.iter_cols(min_row=1, max_row=min(ws.max_row, 200)):
        longest = max((len(str(c.value)) for c in col if c.value is not None), default=0)
        if longest:
            ws.column_dimensions[col[0].column_letter].width = max(10, min(60, longest + 2))


def _year(p: str) -> str:
    return f"FY{p[2:4]} " + ("Actual" if p.endswith("A") else "Projected")


def _spans(pages: list[int]) -> str:
    out: list[str] = []
    start = prev = None
    for p in pages + [None]:
        if start is not None and p != prev + 1:
            out.append(str(start) if start == prev else f"{start}-{prev}")
            start = None
        if p is not None and start is None:
            start = p
        prev = p
    return ", ".join(out)


def _split_line(line: str, years: int, is_row: bool = False) -> tuple[str, list[str], list[str]]:
    """(text, other figure columns, the year columns) of one printed line, cut the way the table reader cuts it
    (ppa/intake/tables.py), so the figures land in the column of their year. A sentence stays text, unless the agent read it as a row."""
    s = " " + line
    nums = list(_PDF_NUM.finditer(s))
    if not years or len(nums) < years:
        return line.strip(), [], []
    tail = nums[-years:]
    text, others = s[:tail[0].start()], []
    if not is_row and (
            re.sub(r"[\s₹|]", "", s[tail[0].start():]) != "".join(m.group(0) for m in tail)      # words in between
            or not text.strip() and not any(re.search(r"\d", m.group(0)) for m in tail)            # a row of dashes
            or _PDF_PERIOD.search(line)):                                                         # a date
        return line.strip(), [], []
    if len(nums) - years >= 2:                            # quarter columns printed before the years
        m = re.search(r"(?:\s+(?:\(?-?[\d,]+(?:\.\d+)?\)?|[-–—]))+\s*$", text)
        if m:
            found = [x.group(0) for x in _PDF_NUM.finditer(" " + m.group(0) + " ")]
            if len(found) >= 2:
                text, others = text[:m.start()], found
    return text.strip(), others, [m.group(0) for m in tail]


@lru_cache(maxsize=12)
def pdf_lines(path: str, mtime: float, wanted: tuple[int, ...], scans: float = 0.0) -> tuple[int, dict[int, list[str]]]:
    """(page count, page -> printed lines). The same text the table reader saw, so line numbers agree: a page
    without a table as its plain text, a scanned page as the lines the model transcribed (`scans`, the time of that
    transcription, renews the cache)."""
    import pdfplumber

    from ppa.intake import scanned
    from ppa.intake.tables import _Plain, fast_text, kept_page_text, page_sort
    quick = fast_text(Path(path))
    kept = kept_page_text(Path(path))                 # the reader's own text: no page laid out twice
    with pdfplumber.open(path) as pdf:
        total = len(pdf.pages)
        pages = range(1, total + 1) if total <= ALL_PAGES_UP_TO else wanted
        out = {}
        for p in pages:
            sort = page_sort(quick[p - 1] if quick and p <= len(quick) else None)
            if sort == "picture":
                out[p] = scanned.page_lines(Path(path), p) or []
            elif sort == "plain":
                out[p] = _page_text(_Plain(quick[p - 1])).splitlines()
            elif p in kept:
                out[p] = kept[p].splitlines()
            else:
                out[p] = _page_text(pdf.pages[p - 1]).splitlines()
        return total, out
