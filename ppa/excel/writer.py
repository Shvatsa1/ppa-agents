"""Write the deal state into an FSA workbook (CLAUDE.md section 9).

Template choice, first match wins:
  1. a file the analyst uploaded and tagged "GT template"
  2. `template:` in template_map.yaml (config/ with the local/ overlay)
  3. GT's blank template in data/templates/, else the copy committed in templates/
  4. a generated GT-style FSA P&L / FSA BS with live subtotal formulas (demo / no template yet)

Rules: GT's template is the authority. Only input cells are written: rows are found by label
(template_map `row_labels` override > catalog label > synonyms), columns by period header. A
target cell holding a formula is never overwritten (recorded as skipped instead). Every written
cell gets a comment naming its source; a gap inside a line's history gets the placeholder style.
Extra sheets (Master Data, Link Check, Client Files and the client's own files) are appended; nothing in the template is
renamed, moved or deleted.
"""
from __future__ import annotations

import re
import shutil
from collections import defaultdict
from dataclasses import dataclass, field
from pathlib import Path

from openpyxl import Workbook, load_workbook
from openpyxl.comments import Comment
from openpyxl.formula.translate import Translator
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils import column_index_from_string, get_column_letter

from ppa import config
from ppa.excel import client_sheets
from ppa.intake import fsa, mapper, units
from ppa.intake.periods import parse_period
from ppa.state.models import DealState
from ppa.excel import cells as _cells_map

NUM_FMT = '#,##0.0;(#,##0.0);"-"'
HEAD_FILL = PatternFill("solid", fgColor="000000")
HEAD_FONT = Font(bold=True, color="FFFFFF")
SHEET_NAMES = {"pnl": "FSA-PL", "bs": "FSA -BS"}     # GT's sheet names
EDIT_FILL = PatternFill("solid", fgColor="E4DAF2")     # figures the analyst changed
BAND_FILL = PatternFill("solid", fgColor="000000")      # GT's black header band


@dataclass
class WriteReport:
    template: str
    written: int = 0
    placeholders: list[str] = field(default_factory=list)
    skipped_formula: list[str] = field(default_factory=list)
    unplaced: list[str] = field(default_factory=list)      # fsa ids with values but no template row
    renamed: list[str] = field(default_factory=list)       # segment label cells given the client's stream name
    year_cell: str | None = None                            # the typed first-year cell that was set
    completed: list[str] = field(default_factory=list)     # blank subtotal cells given the row's own formula
    notes: list[str] = field(default_factory=list)
    links: dict = field(default_factory=dict)               # client tab -> Master Data links: counts, figures not linked
    # what each cell holds, for the workbook preview: sheet -> {"header": row, "label_col": column,
    # "cells": {"D12": [fsa id, period, "input" | "total" | "line", client line]}}
    index: dict = field(default_factory=dict)

    def summary(self) -> str:
        s = f"Linked {self.written} input cells to Master Data"
        if self.links.get("linked"):
            s += f"; linked {self.links['linked']} Master Data figures to {self.links['tabs']} client tab(s)"
        if self.links.get("typed"):
            s += f"; {len(self.links['typed'])} figure(s) not linked"
        if self.links.get("wrong"):
            s += f"; {len(self.links['wrong'])} link(s) FAILED the check"
        if self.placeholders:
            s += f"; {len(self.placeholders)} placeholder(s)"
        if self.skipped_formula:
            s += f"; skipped {len(self.skipped_formula)} formula cell(s)"
        if self.completed:
            s += f"; copied GT's subtotal formulas into {len(self.completed)} blank cell(s)"
        if self.renamed:
            s += f"; named {len(self.renamed)} revenue segment row(s) after the client's streams"
        if self.unplaced:
            s += f"; no template row for: {', '.join(self.unplaced)}"
        return s + "."


def is_formula(cell) -> bool:
    return cell.data_type == "f" or (isinstance(cell.value, str) and cell.value.startswith("="))


# ----------------------------------------------------------------------------- template discovery
REPO_TEMPLATES = config.ROOT / "templates"     # GT's blank template, committed with GT's approval


def template_map() -> dict:
    return config.load_yaml("template_map")


def _resolve_template(state: DealState, upload_dir: Path) -> Path | None:
    for f in state.files:
        if f.role == "template" and f.kind == "excel":
            p = upload_dir / f.name
            if p.exists():
                return p
    t = template_map().get("template")
    if t:
        for base in (config.ROOT, config.DATA_DIR / "templates", config.LOCAL_DIR):
            p = (base / t) if not Path(t).is_absolute() else Path(t)
            if p.exists():
                return p
    # no template configured: GT's template dropped into data/templates/ is used automatically,
    # else the blank GT template committed in templates/ (cleaned with ppa.tools.sanitize_template)
    for tdir in (config.DATA_DIR / "templates", REPO_TEMPLATES):
        if tdir.is_dir():
            for p in sorted(tdir.glob("*.xls[xm]")):
                if not p.name.startswith("~$"):
                    return p
    return None


def _find_sheet(wb, stmt: str, spec: dict):
    if spec.get("sheet") in wb.sheetnames:
        return wb[spec["sheet"]]
    pat = r"(p\s*&\s*l|\bpl\b|profit|income)" if stmt == "pnl" else r"(\bbs\b|balance)"
    for name in wb.sheetnames:
        if re.search(pat, name, re.I) and re.search(r"fsa", name, re.I):
            return wb[name]
    for name in wb.sheetnames:
        if re.search(pat, name, re.I):
            return wb[name]
    return None


def _header_row(ws, spec: dict) -> tuple[int, dict[int, tuple[int, str | None]]]:
    """Return (row, {col: (fy, kind)})."""
    rows = [spec["period_header_row"]] if spec.get("period_header_row") else range(1, min(ws.max_row, 30) + 1)
    best, best_cols = 0, {}
    for r in rows:
        cols = {}
        for c in range(1, min(ws.max_column, 80) + 1):
            p = parse_period(ws.cell(row=r, column=c).value)
            if p:
                cols[c] = (p.fy, p.kind)
        if len(cols) > len(best_cols):
            best, best_cols = r, cols
    return best, best_cols


def _label_keys(text: str) -> list[str]:
    """Ways a template label can match: as written, without bracketed notes ("(specify nature in
    column Q)"), and the part before a trailing dash note ("ROU Depreciation- to be kept blank ...")."""
    keys = [mapper.normalise_label(text), mapper.normalise_label(re.sub(r"\([^)]*\)", " ", text))]
    head = re.split(r"(?<=\w)-\s+|\s+-\s+(?=to\b|if\b)", text, maxsplit=1)[0]
    keys.append(mapper.normalise_label(head))
    return [k for i, k in enumerate(keys) if k and k not in keys[:i]]


def _label_cell(ws, row: int, fid: str, spec: dict):
    """The cell on `row` holding the catalogue label of line `fid` (or its row_labels override)."""
    li = fsa.by_id().get(fid)
    if li is None:
        return None
    want = set(_label_keys(li.label)) | set(_label_keys((spec.get("row_labels") or {}).get(fid, "") or ""))
    cols = [ord(spec["label_column"].upper()) - 64] if spec.get("label_column") else range(1, 6)
    for c in cols:
        cell = ws.cell(row=row, column=c)
        if isinstance(cell.value, str) and set(_label_keys(cell.value)) & want:
            return cell
    return None


def _row_index(ws, stmt: str, header_row: int, spec: dict) -> dict[str, int]:
    """fsa id -> row number, by label. GT repeats some labels ("Lease liabilities", "Provisions" under
    both non-current and current liabilities); repeats are assigned top-down in catalogue order."""
    overrides = {mapper.normalise_label(v): k for k, v in (spec.get("row_labels") or {}).items()}
    labels: dict[str, list[str]] = {}
    for li in fsa.items(stmt):
        for k in _label_keys(li.label):
            labels.setdefault(k, []).append(li.id)
    syn = {k: v for k, v in mapper.synonym_index().items() if fsa.by_id()[v].statement == stmt}
    cols = [ord(spec["label_column"].upper()) - 64] if spec.get("label_column") else range(1, 6)
    found: dict[str, int] = {}
    for c in cols:
        for r in range(header_row + 1, ws.max_row + 1):
            v = ws.cell(row=r, column=c).value
            if not isinstance(v, str):
                continue
            fid = None
            for k in _label_keys(v):
                cands = [overrides[k]] if k in overrides else labels.get(k) or ([syn[k]] if k in syn else [])
                fid = next((x for x in cands if x not in found), None)
                if fid:
                    break
            if fid:
                found[fid] = r
    return found


# ----------------------------------------------------------------------------- default template
# Spacer and heading rows that reproduce GT's FSA row layout (GT's FSA -BS: PPE on row 11, BS Check on 79).
_BLANK_BEFORE = {"ebitda", "d_and_a", "ebit", "pbt", "pat", "loan_receivables_non_current",
                 "total_non_current_assets", "inventories", "total_current_assets", "share_capital",
                 "long_term_borrowings", "total_non_current_liabilities", "short_term_borrowings",
                 "total_current_liabilities"}
_HEADING_BEFORE = {"loan_receivables_non_current": "Non-current Asset", "inventories": "Current Assets",
                   "short_term_borrowings": "Current Liabilities"}


def _fy_text(p: str, stmt: str) -> str:
    year = f"FY 20{p[2:4]}"
    return year + "\n12 Months" if stmt == "pnl" else year


def build_default_template(path: Path, periods: list[str], target: str, unit: str) -> Path:
    """A blank workbook laid out like GT's FSA-PL / FSA -BS: header band on row 10, labels in column B,
    actual years from column C, then LTM/YTD columns, then projected years; subtotals are live formulas."""
    actual = [p for p in periods if not p.endswith("E")]
    proj = [p for p in periods if p.endswith("E")]
    wb = Workbook()
    wb.remove(wb.active)
    thin = Font(italic=True, size=8, color="808080")
    for stmt, title in SHEET_NAMES.items():
        ws = wb.create_sheet(title)
        ws["B2"] = target or "Target"
        ws["B2"].font = Font(bold=True, size=13)
        ws["B3"] = "Financial statement analysis: " + ("profit and loss" if stmt == "pnl" else "balance sheet")
        ws["B4"] = units.LABELS.get(unit, unit)
        extra = ["LTM Year\n12 Months", "YTD Year\nMonths"] if stmt == "pnl" else ["YTD BS- Period"]
        heads = [_fy_text(p, stmt) for p in actual] + extra + [_fy_text(p, stmt) for p in proj]
        col_of = {p: 3 + i for i, p in enumerate(actual)}
        col_of.update({p: 3 + len(actual) + len(extra) + i for i, p in enumerate(proj)})
        ws.cell(row=FSA_HEAD, column=2, value="Profit & Loss" if stmt == "pnl" else "Balance Sheet")
        for j, h in enumerate(heads):
            ws.cell(row=FSA_HEAD, column=3 + j, value=h)
        last = 2 + len(heads)
        for c in range(2, last + 1):
            cell = ws.cell(row=FSA_HEAD, column=c)
            cell.fill, cell.font = BAND_FILL, HEAD_FONT
            cell.alignment = Alignment(horizontal="center" if c > 2 else "left", vertical="center", wrap_text=True)
        ws.row_dimensions[FSA_HEAD].height = 28
        for name, cols in (("Actual", [col_of[p] for p in actual]), ("Projected", [col_of[p] for p in proj])):
            if cols:
                ws.cell(row=9, column=cols[0], value=name).font = Font(bold=True, italic=True)
                ws.cell(row=9, column=cols[0]).alignment = Alignment(horizontal="center")
                if len(cols) > 1:
                    ws.merge_cells(start_row=9, start_column=cols[0], end_row=9, end_column=cols[-1])
        row_of: dict[str, int] = {}
        r = 11
        for li in fsa.items(stmt):
            if li.id in _BLANK_BEFORE:
                r += 1
            if li.id in _HEADING_BEFORE:
                ws.cell(row=r, column=2, value=_HEADING_BEFORE[li.id]).font = Font(bold=True)
                if stmt == "bs":
                    ws.cell(row=r, column=1, value=r - 10).font = thin
                r += 1
            row_of[li.id] = r
            ws.cell(row=r, column=2, value=li.label)
            if stmt == "bs":
                ws.cell(row=r, column=1, value=r - 10).font = thin
            if li.is_subtotal:
                ws.cell(row=r, column=2).font = Font(bold=True)
                for p, c in col_of.items():
                    col = get_column_letter(c)
                    expr = "".join(
                        ("+" if s * li.template_sign * fsa.by_id()[ref].template_sign > 0 else "-") + f"{col}{row_of[ref]}"
                        for s, ref in li.formula)
                    cell = ws.cell(row=r, column=c, value="=" + expr.lstrip("+"))
                    cell.font, cell.number_format = Font(bold=True), NUM_FMT
            r += 1
        if stmt == "bs":
            r += 1
            ws.cell(row=r, column=2, value="BS Check").font = Font(italic=True, color="C00000")
            for p, c in col_of.items():
                col = get_column_letter(c)
                cell = ws.cell(row=r, column=c,
                               value=f"={col}{row_of['total_assets']}-{col}{row_of['total_equity_and_liabilities']}")
                cell.number_format, cell.font = NUM_FMT, Font(italic=True, color="C00000")
        ws.column_dimensions["A"].width = 4
        ws.column_dimensions["B"].width = 46
        for c in range(3, last + 1):
            ws.column_dimensions[get_column_letter(c)].width = 11
        ws.freeze_panes = f"C{FSA_HEAD + 1}"
    wb.save(path)
    return path


# ----------------------------------------------------------------------------- main entry
MASTER_SHEET = "Master Data"
MASTER_FIRST_ROW = 7
MASTER_LAST_ROW = 2000
FSA_HEAD = _cells_map.row("fsa.header")              # GT's FSA period header row
FACE_TOTAL = "Face total"       # a face line broken down by its note: the FSA sheets add up the note lines, not this          # SUMIFS ranges stop here
_YEAR_CHAIN = re.compile(r"^=\s*\$?([A-Z]{1,3})\$?(\d+)\s*\+\s*1\s*$")


def fsa_keys() -> dict[str, str]:
    """fsa id -> the text used in Master Data's "FSA line" column (unique; repeated GT labels get a qualifier)."""
    labels = [li.label.lower() for li in fsa.catalog() if not li.is_subtotal and not li.writes_to]
    out = {}
    for li in fsa.items(inputs_only=True):
        if li.writes_to:
            continue
        text = li.label                   # SUMIFS ignores case: repeated labels need a qualifier
        if labels.count(li.label.lower()) > 1:
            text += " (current)" if li.section.startswith("current") else " (non-current)"
        out[li.id] = text
    return out


def _period_columns(ws, hrow: int, actual: list[str], proj: list[str], report: "WriteReport",
                    blocks: dict | None = None) -> dict[str, int]:
    """period label -> column. GT's header row holds one typed year (C10) and '=C10+1' chains; the actual
    block ends at the LTM/YTD column, projections start after it. The latest actual year is placed in the
    last actual column (the first projection column is that year + 1), so C10 = latest actual - (n-1)."""
    first = None
    chain: dict[int, int] = {}            # column -> column it adds 1 to
    split_col = None
    for c in range(2, min(ws.max_column, 80) + 1):
        cell = ws.cell(row=hrow, column=c)
        v = cell.value
        if isinstance(v, (int, float)) and not isinstance(v, bool) and 1990 < v < 2100 and first is None:
            first = c
        elif isinstance(v, str) and (m := _YEAR_CHAIN.match(v)) and int(m.group(2)) == hrow:
            chain[c] = ord(m.group(1)[-1]) - 64 if len(m.group(1)) == 1 else \
                (ord(m.group(1)[0]) - 64) * 26 + ord(m.group(1)[1]) - 64
        elif isinstance(v, str) and re.search(r"\b(ltm|ytd)\b", v, re.I) and split_col is None:
            split_col = c
    if first is None:                     # a header with readable years (generated template)
        _, pcols = _header_row(ws, {"period_header_row": hrow})
        out = {}
        for c, (fy, kind) in pcols.items():
            lab = next((p for p in actual + proj if parse_period(p).fy == fy and (kind is None or p.endswith(kind))), None)
            if lab:
                out[lab] = c
        return out
    # offsets from the first year column
    offset = {first: 0}
    for _ in range(len(chain) + 1):
        for c, ref in chain.items():
            if ref in offset and c not in offset:
                offset[c] = offset[ref] + 1
    act_cols = sorted(c for c in offset if split_col is None or c < split_col)
    proj_cols = sorted(c for c in offset if split_col is not None and c > split_col)
    if blocks is not None:
        blocks["actual"], blocks["projected"] = act_cols, proj_cols
    years_a = sorted({parse_period(p).fy for p in actual})
    if len(years_a) > len(act_cols):
        report.notes.append(f"{ws.title}: {len(years_a)} actual years but {len(act_cols)} actual columns; "
                            f"the latest {len(act_cols)} are used.")
        years_a = years_a[-len(act_cols):]
    if years_a:
        start = years_a[-1] - (len(act_cols) - 1)
    else:
        years_p = sorted({parse_period(p).fy for p in proj})
        start = (years_p[0] - len(act_cols)) if years_p else None
    if start is None:
        return {}
    cell = ws.cell(row=hrow, column=first)
    if not is_formula(cell) and cell.value != start:
        cell.value = start                 # the one typed year; every other header follows by formula
        report.year_cell = f"{ws.title}!{cell.coordinate} = {start}"
    year_of = {c: start + offset[c] for c in offset}
    out = {}
    for p in actual:
        fy = parse_period(p).fy
        c = next((c for c in act_cols if year_of[c] == fy), None)
        if c:
            out[p] = c
    for p in proj:
        fy = parse_period(p).fy
        c = next((c for c in proj_cols if year_of[c] == fy), None)
        if c:
            out[p] = c
        else:
            report.notes.append(f"{ws.title}: no column for projection {p}.")
    return out


_REF_COL = re.compile(r"(?<![A-Za-z0-9_!'.$])\$?([A-Z]{1,3})\$?\d+(?![A-Za-z0-9_(])")


def _complete_subtotals(ws, cols: list[int], first_row: int, report: "WriteReport") -> None:
    """GT's template has subtotal formulas (Total Revenue, EBITDA, PAT...) only in some year columns of a
    block. Where a row has a formula in the block, every *empty* cell of that block on the same row gets the
    same formula, translated from the nearest formula column (as Excel's fill-left/right would). Cells that
    hold anything (inputs, 'Na', text) are never touched; rows without any formula are left alone."""
    if len(cols) < 2:
        return
    for r in range(first_row, ws.max_row + 1):
        src = [c for c in cols if is_formula(ws.cell(row=r, column=c))]
        if not src:
            continue
        for c in cols:
            cell = ws.cell(row=r, column=c)
            if cell.value is not None:
                continue
            near = min(src, key=lambda s: (abs(s - c), s))
            origin = ws.cell(row=r, column=near)
            f = Translator(origin.value, origin=origin.coordinate).translate_formula(cell.coordinate)
            # a first-year 'change' formula would point at the label column: GT left it blank on purpose
            if "#REF!" in f or any(column_index_from_string(m) < cols[0] for m in _REF_COL.findall(f)):
                continue
            cell.value = f
            report.completed.append(f"{ws.title}!{cell.coordinate}")


def _build_missing_totals(ws, stmt: str, rows: dict[str, int], cols: list[int], report: "WriteReport") -> None:
    """A total row GT left with no formula in any year (e.g. Total Current liabilities) gets one in GT's
    own style, =SUM over its component rows (ranges where rows are consecutive), from the catalog's
    subtotal definition. Only when the row is empty in every year and every component row is found, and
    only for plain sums; a cell holding anything is never touched."""
    for li in fsa.items(stmt):
        if not li.is_subtotal or not li.formula or li.id not in rows:
            continue
        r = rows[li.id]
        if not cols or any(ws.cell(row=r, column=c).value is not None for c in cols):
            continue
        if any(sign < 0 for sign, _ in li.formula):
            continue
        parts = [rows.get(cid) for _, cid in li.formula]
        if any(x is None for x in parts):
            continue
        parts = sorted(set(parts))
        runs, start = [], parts[0]
        for a, b in zip(parts, parts[1:] + [None]):
            if b != a + 1:
                runs.append((start, a))
                start = b
        for c in cols:
            L = get_column_letter(c)
            refs = ",".join(f"{L}{a}" if a == b else f"{L}{a}:{L}{b}" for a, b in runs)
            ws.cell(row=r, column=c).value = f"=SUM({refs})"
            report.completed.append(f"{ws.title}!{L}{r}")


def export(state: DealState, upload_dir: Path, out_path: Path, previous: Path | None = None) -> WriteReport:
    """GT's workbook + a Master Data sheet. FSA input cells become SUMIFS links to Master Data, so the FSA
    sheets always equal the client lines listed there. Nothing in GT's sheets is moved, renamed or
    restyled; only input cells (never formulas), the first-year cell and the revenue segment labels."""
    fin = state.financials
    actual, proj = list(fin.periods_actual), list(fin.periods_estimate)
    closing_key = _add_closing_balance_sheet(state)
    ytd_key = _add_ytd_pnl(state)
    extra = [k for k in (ytd_key, closing_key) if k]
    periods = actual + sorted(set(extra)) + proj
    out_path.parent.mkdir(parents=True, exist_ok=True)
    tpl = _resolve_template(state, upload_dir)
    if tpl is not None:
        shutil.copyfile(tpl, out_path)
        report = WriteReport(template=tpl.name)
    else:
        build_default_template(out_path, periods, state.deal.target or state.deal.name, fin.unit or state.deal.base_unit)
        report = WriteReport(template="generated GT-style FSA layout")
    wb = load_workbook(out_path)
    tmap = template_map()
    keys = fsa_keys()
    masters = fin.master_rows or []
    # years GT's DCF reads that the client's figures do not reach: Master Data columns and rows, never GT's sheets
    # runs on GT's FSA template too: Master Data is built there and copied into the model whole
    ext = _extension(masters, actual, proj) if tpl is not None else None
    if ext:
        masters = masters + ext["rows"]
        proj = proj + ext["added"]
        periods = periods + ext["added"]
    # GT's sheets are found before any client tab exists: a client's own "Balance Sheet" is never taken for GT's
    fsa_ws = {stmt: _find_sheet(wb, stmt, (tmap.get("fsa") or {}).get(stmt) or {}) for stmt in ("pnl", "bs")}
    gt_sheets = len(wb.sheetnames)

    # the client's files as tabs, then Master Data linked to them: one column per period, in GT's order
    clients = client_sheets.ClientBook(wb, state, upload_dir).build()
    trace: list[dict] = []
    md = _master_sheet(wb, state, masters, periods, keys, clients, trace)
    col_of_period = {p: 6 + i for i, p in enumerate(periods)}
    report.index[md.title] = {"header": MASTER_FIRST_ROW - 1, "label_col": 3, "cells": {
        f"{get_column_letter(col_of_period[p])}{MASTER_FIRST_ROW + n}": [r["fsa_id"], p, "line", r["label"]]
        for n, r in enumerate(masters) if r.get("fsa_id") and r.get("role") == "input" for p in periods}}
    have = defaultdict(set)              # fsa id -> periods with a figure in Master Data
    for r in masters:
        if r.get("fsa_id"):
            have[r["fsa_id"]] |= {p for p, v in r["values"].items() if v is not None}
    for i, y, _ in (ext["cells"] if ext else []):
        have[masters[i]["fsa_id"]].add(ext["label"][y])
    placed: dict[str, tuple] = {}

    for stmt in ("pnl", "bs"):
        spec = (tmap.get("fsa") or {}).get(stmt) or {}
        ws = fsa_ws[stmt]
        if ws is None:
            continue
        hrow, _ = _header_row(ws, spec)
        if not hrow:
            hrow = spec.get("period_header_row") or 10
        blocks: dict = {}
        pcol = _period_columns(ws, hrow, [p for p in actual], [p for p in proj], report, blocks)
        if stmt == "bs" and closing_key:
            ytd = next((c for c in range(2, min(ws.max_column, 80) + 1)
                        if isinstance(ws.cell(hrow, c).value, str)
                        and re.search(r"\b(ytd\s+bs|ytd.*period)\b", ws.cell(hrow, c).value, re.I)), None)
            if ytd: pcol[closing_key] = ytd
        if stmt == "pnl" and ytd_key:
            ytd = next((c for c in range(2, min(ws.max_column, 80) + 1)
                        if isinstance(ws.cell(hrow, c).value, str)
                        and re.search(r"\bytd\b", ws.cell(hrow, c).value, re.I)
                        and not re.search(r"\bbs\b", ws.cell(hrow, c).value, re.I)), None)
            if ytd: pcol[ytd_key] = ytd
        if tpl is not None and spec.get("complete_subtotals", stmt == "pnl"):
            for block in ("actual", "projected"):
                _complete_subtotals(ws, blocks.get(block) or [], hrow + 1, report)
        rows = _row_index(ws, stmt, hrow, spec)
        placed[stmt] = (ws, pcol, rows)
        if tpl is not None and spec.get("build_missing_totals", True):
            _build_missing_totals(ws, stmt, rows, (blocks.get("actual") or []) + (blocks.get("projected") or []),
                                  report)
        report.index[ws.title] = {"header": hrow, "label_col": 2, "cells": {
            f"{get_column_letter(c)}{rows[li.id]}": [
                li.id, p, "total" if li.is_subtotal or is_formula(ws.cell(row=rows[li.id], column=c)) else "input"]
            for li in fsa.items(stmt) if li.id in rows and not li.writes_to for p, c in pcol.items()}}
        for li in fsa.items(stmt, inputs_only=True):
            if li.writes_to or li.memo:
                continue
            r = rows.get(li.id)
            if r is None:
                if have.get(li.id):
                    report.unplaced.append(li.id)
                continue
            for p, c in pcol.items():
                if p not in have.get(li.id, set()):
                    continue
                cell = ws.cell(row=r, column=c)
                ref = f"{ws.title}!{cell.coordinate}"
                if is_formula(cell):
                    report.skipped_formula.append(ref)
                    continue
                mcol = get_column_letter(col_of_period[p])
                lvl = get_column_letter(len(periods) + 8)          # Master Data's Level column, after Review
                cell.value = (f"=SUMIFS('{md.title}'!${mcol}${MASTER_FIRST_ROW}:${mcol}${MASTER_LAST_ROW},"
                              f"'{md.title}'!$E${MASTER_FIRST_ROW}:$E${MASTER_LAST_ROW},\"{keys[li.id]}\","
                              f"'{md.title}'!${lvl}${MASTER_FIRST_ROW}:${lvl}${MASTER_LAST_ROW},\"<>{FACE_TOTAL}\")")
                if tpl is None:
                    cell.number_format = NUM_FMT
                report.written += 1
        # GT's "Revenue Segment 1/2/3" labels are placeholders for the target's revenue streams
        if stmt == "pnl" and spec.get("name_segments", True):
            for sid, name in (fin.segment_labels or {}).items():
                r = rows.get(sid)
                cell = _label_cell(ws, r, sid, spec) if r else None
                if cell is None or is_formula(cell) or not name or cell.value == name:
                    continue
                cell.value = name
                report.renamed.append(f"{ws.title}!{cell.coordinate}")
    if ext:
        _write_extension(wb, md, masters, ext, placed, col_of_period, report)
    _finish_links(wb, state, md, periods, clients, trace, report, gt_sheets)
    _write_tallies(state, wb, clients, actual + ([closing_key] if closing_key else []), report, closing_key)
    if closing_key:
        report.notes.append(f"Closing balance sheet: {state.financials.closing_balance_sheet.get('date')} from "
                            f"{state.financials.closing_balance_sheet.get('file')}.")
    elif state.financials.closing_balance_sheet:
        report.notes.append("Closing balance sheet: no statement found for the valuation date.")
    wb.save(out_path)
    # store each formula's result too, so previews and Protected View show figures instead of 0
    from ppa.excel import calc
    try:
        st = calc.cache_values(out_path, wb)
        report.notes.append(f"Stored results for {st['cached'] + st['errors']} formula cell(s)"
                            + (f"; {st['skipped']} left for Excel to compute" if st["skipped"] else "") + ".")
    except Exception as exc:                       # the formulas are intact either way; Excel recalculates on open
        report.notes.append(f"Could not store formula results ({type(exc).__name__}); open in desktop Excel.")
    if clients.tabs:
        _prove_links(wb, state, md, trace, report)
    return report


# ------------------------------------------------------------------------------------------------ extended years
DCF_YEARS = 6               # GT's DCF reads FSA-PL J:O and FSA -BS I:N: six years after the last actual year
EXT_FILL = PatternFill("solid", fgColor="DDEBF7")
_NOT_WORKING_CAPITAL = {"cash_and_cash_equivalents", "current_investments", "loan_receivables_current",
                        "short_term_borrowings", "lease_liabilities_current", "derivative_liabilities_current"}


def _fy(p: str) -> int | None:
    got = parse_period(p) if isinstance(p, str) and not p.startswith("I:") else None
    return got.fy if got else None


def _extension(masters: list[dict], actual: list[str], proj: list[str]) -> dict | None:
    """What fills the years GT's DCF reads beyond the client's figures, by the template's own rules (DCF column I):
    revenue growth moves halfway to the long-term growth rate each year, and every P&L line keeps its share of
    revenue. Working capital lines keep their share of revenue; other balance sheet lines stay as last given.
    Property, plant and equipment rolls forward in each projected year the client gives none: last year's PPE plus
    the plan's capital expenditure less depreciation, or unchanged when no capital expenditure is given (GT's DCF
    then takes capex equal to depreciation, as it does in its terminal year). Nothing here is a figure the code
    computes: every cell is a formula in Master Data, linked by GT's own SUMIFS like any client line."""
    by_id = fsa.by_id()
    years_a = sorted({y for p in actual if (y := _fy(p))})
    if not years_a:
        return None
    last_a = years_a[-1]
    need = list(range(last_a + 1, last_a + 1 + DCF_YEARS))
    label = {y: p for p in actual + proj if (y := _fy(p))}
    inputs = [(i, m) for i, m in enumerate(masters)
              if m.get("role") == "input" and m.get("level") != FACE_TOTAL and m.get("fsa_id") in by_id
              and not by_id[m["fsa_id"]].is_subtotal and not by_id[m["fsa_id"]].writes_to]

    def years(m) -> set[int]:
        return {y for p, v in m["values"].items() if v is not None and (y := _fy(p))}
    pl_years = set().union(*(years(m) for _, m in inputs if by_id[m["fsa_id"]].statement == "pnl"))
    if not any(y > last_a for y in pl_years):
        return None                          # no projection at all: the DCF asks for one
    pl_last = max(y for y in pl_years if y <= need[-1])
    added = [y for y in need if y not in label]
    for y in added:
        label[y] = f"FY{y % 100:02d}E"
    cells: list[tuple[int, int, str]] = []   # (master row index, year, "grow" | "flat")
    for i, m in inputs:
        li = by_id[m["fsa_id"]]
        if li.statement == "pnl" and pl_last in years(m):
            cells += [(i, y, "grow") for y in need if y > pl_last]
    bs_rows = [(i, m) for i, m in inputs if by_id[m["fsa_id"]].statement == "bs"
               and not by_id[m["fsa_id"]].memo and m["fsa_id"] != "ppe"]
    bs_years = set().union(*(years(m) for _, m in bs_rows)) if bs_rows else set()
    bs_last = max((y for y in bs_years if y <= need[-1]), default=None)
    if bs_last is not None:
        for i, m in bs_rows:
            li = by_id[m["fsa_id"]]
            if bs_last in years(m):
                kind = "grow" if li.section.startswith("current") and li.id not in _NOT_WORKING_CAPITAL else "flat"
                cells += [(i, y, kind) for y in need if y > bs_last]
    ppe_years = set().union(*(years(m) for _, m in inputs if m["fsa_id"] == "ppe")) if inputs else set()
    roll = [y for y in need if y not in ppe_years] if ppe_years else []
    capex = [i for i, m in enumerate(masters) if m.get("fsa_id") == "capex" and m.get("role") == "input"]
    grow_years = sorted({y for _, y, k in cells if k == "grow"})
    rows: list[dict] = []
    growth_at = roll_at = ltg_at = None
    if grow_years:
        ltg_at = len(masters) + len(rows)
        rows.append({"statement": "pnl", "label": "Long-term growth (used where the plan ends)", "fsa_id": None,
                     "role": "reference", "values": {}, "review": ""})
        growth_at = len(masters) + len(rows)
        rows.append({"statement": "pnl", "label": "Revenue growth for extended years", "fsa_id": None,
                     "role": "reference", "values": {}, "review": ""})
    if roll:
        roll_at = len(masters) + len(rows)
        rows.append({"statement": "bs", "label": "Property, plant and equipment (rolled forward)", "fsa_id": "ppe",
                     "role": "input", "values": {}, "review": ""})
        cells += [(roll_at, y, "roll") for y in roll]
    return {"added": [label[y] for y in added], "label": label, "cells": cells, "rows": rows,
            "growth_at": growth_at, "roll_at": roll_at, "ltg_at": ltg_at, "grow_years": grow_years, "pl_last": pl_last,
            "capex": capex}


def _write_extension(wb, md, masters, ext, placed, col_of_period, report) -> None:
    label = ext["label"]

    def mcol(y):
        p = label.get(y)
        return get_column_letter(col_of_period[p]) if p in col_of_period else None

    def mrow(i):
        return MASTER_FIRST_ROW + i

    def at(stmt, fid, y):
        """'Sheet'!A1 of an FSA line in a year, or None."""
        if stmt not in placed:
            return None
        ws, pcol, rows = placed[stmt]
        col = next((c for p, c in pcol.items() if _fy(p) == y and not p.startswith("I:")), None)
        if col is None or rows.get(fid) is None:
            return None
        return f"'{ws.title}'!{get_column_letter(col)}{rows[fid]}"

    # the rate growth settles to after the plan's last year: a nominal default from gt_policy.yaml, typed in
    # Master Data so the analyst can change it. GT's DCF keeps its own terminal growth (DCF!C51).
    ltg = "0"
    first = next((mcol(y) for y in ext["grow_years"] if mcol(y)), None)
    if ext.get("ltg_at") is not None and first:
        cell = md[f"{first}{mrow(ext['ltg_at'])}"]
        cell.value = float(config.load_yaml("gt_policy").get("extension_long_term_growth", 0.02))
        cell.number_format, cell.font = "0.0%", Font(color=client_sheets.TYPED_FONT)
        ltg = f"${first}${mrow(ext['ltg_at'])}"
    written = 0

    def put(i, y, formula):
        nonlocal written
        col = mcol(y)
        if col is None:
            return
        c = md[f"{col}{mrow(i)}"]
        c.value, c.number_format, c.fill = formula, NUM_FMT, EXT_FILL
        written += 1
    g = ext["growth_at"]
    for y in ext["grow_years"]:
        now, before, two = (at("pnl", "total_operating_revenue", x) for x in (y, y - 1, y - 2))
        if y <= ext["pl_last"] and now and before:
            put(g, y, f"=IFERROR({now}/{before}-1,0)")             # the plan's own growth that year
        elif before and two:
            put(g, y, f"=IFERROR(({before}/{two}-1+{ltg})/2,{ltg})")
        else:
            put(g, y, f"={ltg}")
        if mcol(y):
            md[f"{mcol(y)}{mrow(g)}"].number_format = "0.0%"
    for i, y, kind in ext["cells"]:
        prev = mcol(y - 1)
        if kind == "roll":
            ppe_before, dep = at("bs", "ppe", y - 1), at("pnl", "d_and_a", y)
            spend = [f"ABS({mcol(y)}{mrow(k)})" for k in ext["capex"]
                     if masters[k]["values"].get(label[y]) is not None and mcol(y)]
            if ppe_before is None:
                continue
            put(i, y, f"={ppe_before}+{'+'.join(spend)}-{dep or 0}" if spend else f"={ppe_before}")
        elif prev is None:
            continue
        elif kind == "grow" and g is not None and mcol(y):
            put(i, y, f"={prev}{mrow(i)}*(1+{mcol(y)}${mrow(g)})")
        else:
            put(i, y, f"={prev}{mrow(i)}")
    if written:
        report.notes.append(f"Master Data: {written} cell(s) extend the figures to the years the DCF reads.")


def _effective_date(state):
    try:
        from ppa.state.dates import effective_valuation_date
        result = effective_valuation_date(state)
        return result[0] if isinstance(result, tuple) else result
    except (ImportError, AttributeError):
        pass
    if state.deal.valuation_date:
        return str(state.deal.valuation_date)[:10]
    periods = [p for p in (state.financials.periods_actual or []) if re.fullmatch(r"FY\d{2}A", p)]
    if not periods: return None
    year = 2000 + max(int(p[2:4]) for p in periods)
    month, day = (state.deal.fiscal_year_end or "03-31").split("-")
    return f"{year:04d}-{int(month):02d}-{int(day):02d}"


def _add_closing_balance_sheet(state):
    """Add the selected closing date to Master Data as an interim key; never relabel it as a year."""
    from datetime import date
    fin = state.financials
    records = [r for r in fin.statement_tables or [] if r.get("kind") == "bs"]
    target_text = _effective_date(state)
    try: target = date.fromisoformat(target_text) if target_text else None
    except ValueError: target = None
    month, day = (state.deal.fiscal_year_end or "03-31").split("-")
    def fy_end(y):
        return date(y, int(month), int(day))
    options = []
    for rec in records:
        as_at = rec.get("as_at")
        try: parsed = date.fromisoformat(str(as_at)[:10]) if as_at else None
        except ValueError: parsed = None
        period = None
        if parsed is None:
            candidates = []
            for p in rec.get("periods", []):
                m = re.fullmatch(r"FY(\d{2})A", p)
                if m: candidates.append((fy_end(2000 + int(m.group(1))), p))
                elif re.fullmatch(r"I:\d{4}-\d{2}-\d{2}", p):
                    candidates.append((date.fromisoformat(p[2:]), p))
            if candidates:
                for d, p in candidates: options.append((d, rec, p))
            continue
        period = next(iter(rec.get("periods", [])), None)
        if period: options.append((parsed, rec, period))
    chosen = None
    if target:
        exact = [x for x in options if x[0] == target]
        fy_year = target.year if target >= fy_end(target.year) else target.year - 1
        same_fy = [x for x in options if fy_end(fy_year - 1) < x[0] <= target]
        if exact: chosen = exact[0]
        elif same_fy: chosen = max(same_fy, key=lambda x: x[0])
        elif target == fy_end(target.year) or target == fy_end(target.year - 1):
            prior = [x for x in options if x[0] <= target and x[0] == fy_end(x[0].year)]
            if prior: chosen = max(prior, key=lambda x: x[0])
    else:
        year_ends = [x for x in options if x[0] == fy_end(x[0].year)]
        if year_ends: chosen = max(year_ends, key=lambda x: x[0])
    if not chosen:
        fin.closing_balance_sheet = {"status": "missing"}
        return None
    close_date, rec, source_period = chosen
    key = "I:" + close_date.isoformat()
    fsa_keys_map = fsa_keys()
    for row in rec.get("rows", []):
        amount = (row.get("values") or {}).get(source_period)
        if amount is None: continue
        fid = row.get("master_fsa_id") or row.get("fsa_id")
        mapped = fid in fsa_keys_map
        multiplier = float(row.get("client_multiplier") or 1.0)
        value = round(float(amount) * multiplier, 6)
        source = {"file": rec.get("file"), "sheet": rec.get("sheet"), "page": rec.get("page"),
                  "cell": row.get("cells", {}).get(source_period), "period": source_period,
                  "value": value, "multiplier": multiplier}
        master_key = f"bs:{mapper.normalise_label(row.get('label', ''))}:{rec.get('file')}"
        state.financials.master_rows.append({"key": master_key, "statement": "bs", "fsa_id": fid if mapped else None,
            "label": row.get("label") or "", "heading": row.get("heading") or "",
            "sources": rec.get("file", "") + (f" p.{rec.get('page')}" if rec.get("page") else ""),
            "review": "Closing balance sheet", "role": "input" if mapped and not row.get("is_total") else "total",
            "values": {key: value}, "value_sources": {key: [source]}})
    fin.closing_balance_sheet = {"status": "selected", "date": close_date.isoformat(),
                                 "file": rec.get("file"), "page": rec.get("page")}
    return key



def _add_ytd_pnl(state) -> str | None:
    """The part-year P&L (six months, nine months) for GT's YTD column: the latest part-year period on or before the
    valuation date (else the latest), from the statements that give it. Added to Master Data under its own dated
    key; it never sits in a fiscal-year column."""
    from datetime import date
    fin = state.financials
    target_text = _effective_date(state)
    try:
        target = date.fromisoformat(target_text) if target_text else None
    except ValueError:
        target = None
    options = []
    for rec in fin.statement_tables or []:
        if rec.get("kind") != "pnl":
            continue
        for p in rec.get("periods", []):
            if re.fullmatch(r"I:\d{4}-\d{2}-\d{2}", p):
                options.append((date.fromisoformat(p[2:]), rec, p))
    if not options:
        return None
    before = [x for x in options if target is None or x[0] <= target]
    when, _, key = max(before or options, key=lambda x: x[0])
    fsa_keys_map = fsa_keys()
    for _, rec, p in [x for x in options if x[2] == key]:
        for row in rec.get("rows", []):
            amount = (row.get("values") or {}).get(p)
            if amount is None:
                continue
            fid = row.get("master_fsa_id") or row.get("fsa_id")
            mapped = fid in fsa_keys_map
            value = round(float(amount) * float(row.get("client_multiplier") or 1.0), 6)
            fin.master_rows.append({
                "key": f"pnl:{mapper.normalise_label(row.get('label', ''))}:{rec.get('file')}:{key}",
                "statement": "pnl", "fsa_id": fid if mapped else None, "label": row.get("label") or "",
                "heading": row.get("heading") or "", "level": "Face",
                "sources": rec.get("file", "") + (f" p.{rec.get('page')}" if rec.get("page") else ""),
                "review": "", "role": "input" if mapped and not row.get("is_total") else "total",
                "values": {key: value},
                "value_sources": {key: [{"file": rec.get("file"), "sheet": rec.get("sheet"), "page": rec.get("page"),
                                         "cell": (row.get("cells") or {}).get(p), "period": p, "value": value}]}})
    fin.ytd_pnl = {"date": when.isoformat()}
    return key


def _client_total(masters: list[dict], kind: str, period: str):
    patterns = {
        "pat": re.compile(r"\bprofit\b.*\b(?:year|period)\b|\bprofit after tax\b|\bnet profit\b", re.I),
        "total_assets": re.compile(r"\btotal\s+assets\b", re.I),
        "total_equity_liabilities": re.compile(r"\btotal\s+(?:equity\s*(?:and|&)\s*liabilit|liabilit\s*(?:and|&)\s*equity)", re.I),
    }
    rows = [m for m in masters if m.get("role") == "total" and m.get("statement") ==
            ("pnl" if kind == "pat" else "bs") and patterns[kind].search(m.get("label", ""))]
    if kind == "pat":
        rows = [m for m in rows if not re.search(
            r"comprehensive|attributable|owners?|non.controlling|nci", m.get("label", ""), re.I)]
        rows.sort(key=lambda m: (0 if re.search(r"profit for (the )?year", m.get("label", ""), re.I) else 1))
    return next((m for m in rows if period in (m.get("values") or {})), None)


def _write_tallies(state, wb, clients, periods, report, closing_key=None):
    """Add checks to the explicitly blank GT cells and record their outcomes in deal state. The client's own total
    is a link to its cell on the client tab (C1, C2, ...) when that cell gives exactly the figure read."""
    from ppa.intake import fsa
    fin = state.financials
    rows_by_id = {}
    for stmt in ("pnl", "bs"):
        ws = wb[SHEET_NAMES[stmt]]
        rows_by_id.update(_row_index(ws, stmt, 10, {}))
    results = []
    mapping = (("pat", "pnl", "pat", "PAT check", "pat"),
               ("total_assets", "bs", "total_assets", "Total assets check", "total_assets"),
               ("total_equity_liabilities", "bs", "total_equity_and_liabilities",
                "Total equity and liabilities check", "total_equity_liabilities"))
    for key, stmt, fsa_id, row_label, client_key in mapping:
        ws = wb[SHEET_NAMES[stmt]]
        fsa_row = rows_by_id.get(fsa_id)
        check_row = None
        if key == "pat":
            check_row = next((r for r in range(1, ws.max_row + 1)
                              if mapper.normalise_label(str(ws.cell(r, 2).value or "")) == "pat check"), None)
        else:
            last_used = max((r for r in range(1, ws.max_row + 1)
                             if any(ws.cell(r, c).value is not None for c in range(1, ws.max_column + 1))),
                            default=0)
            check_row = last_used + 1
            ws.cell(check_row, 2, row_label)
        for p in periods:
            pcol = _period_columns(ws, FSA_HEAD, [x for x in periods if not str(x).startswith("I:")], [], report).get(p)
            if stmt == "bs" and p == closing_key:
                pcol = next((c for c in range(2, min(ws.max_column, 80) + 1)
                             if isinstance(ws.cell(FSA_HEAD, c).value, str)
                             and re.search(r"\b(ytd\s+bs|ytd.*period)\b", ws.cell(FSA_HEAD, c).value, re.I)), None)
            client = _client_total(fin.master_rows or [], client_key, p)
            if client is None or not fsa_row or not pcol or not check_row:
                results.append({"check": key, "period": p, "fsa": None, "client": None, "diff": None,
                                "status": "not_checked", "client_cell": "", "likely": []})
                continue
            cell = ws.cell(check_row, pcol)
            if key == "pat" and cell.value is not None:
                # Template inputs are allowed only when blank; preserve any GT content.
                continue
            parts = (client.get("parts") or {}).get(p) or []
            linked, _ = clients.link(parts, client["values"][p], True) if parts else (None, "")
            fsa_cell = ws.cell(fsa_row, pcol).coordinate
            client_expr = linked or repr(round(client["values"][p], 6))
            cell.value = f"={fsa_cell}-({client_expr})"
            cell.number_format = NUM_FMT
            at = clients.cell_of(parts[0]) if parts else None
            client_cell = f"{at[0].title}!{at[1]}" if at else ""
            if str(p).startswith("I:"):
                raw = defaultdict(float)
                for mr in fin.master_rows or []:
                    if mr.get("role") == "input" and mr.get("fsa_id") and p in (mr.get("values") or {}):
                        raw[mr["fsa_id"]] += mr["values"][p]
                calc = fsa.compute_subtotals(dict(raw))
            else:
                calc = fsa.compute_subtotals({fid: value.value for fid, val in fin.historicals.items()
                                              if (value := val.get(p)) is not None})
            fsa_value = calc.get(fsa_id)
            client_value = client["values"][p]
            diff = None if fsa_value is None else fsa_value - client_value
            tolerance = min(0.001 * abs(client_value), 0.5)
            status = "not_checked" if diff is None else ("pass" if abs(diff) <= tolerance else "fail")
            results.append({"check": key, "period": p, "fsa": fsa_value, "client": client_value,
                            "diff": diff, "status": status, "client_cell": client_cell, "likely": []})
    for check in {x["check"] for x in results}:
        failed = [x for x in results if x["check"] == check and x["status"] == "fail"]
        if not failed: continue
        stmt = "pnl" if check == "pat" else "bs"
        candidates = [(i, r) for i, r in enumerate(fin.master_rows or [], 1)
                      if r.get("role") == "unused" and r.get("statement") == stmt]
        target = {x["period"]: abs(x["diff"]) for x in failed}
        tolerances = {x["period"]: min(0.001 * abs(x["client"] or 0), 0.5) for x in failed}
        likely = []
        for n, (i, row) in enumerate(candidates):
            groups = [[(i, row)]]
            groups.extend([[(i, row), (j, other)] for j, other in candidates[n + 1:]])
            for group in groups:
                if all(abs(sum(abs((r.get("values") or {}).get(p, 0)) for _, r in group) - amount)
                       <= tolerances[p] + 1e-9 for p, amount in target.items()):
                    likely.append({"rows": [r.get("key") or f"{r.get('statement')}:{mapper.normalise_label(r.get('label', ''))}:{r.get('sources')}"
                                               for _, r in group],
                                   "labels": [r.get("label") for _, r in group]})
                    if len(likely) >= 20: break
            if len(likely) >= 20: break
        for row in results:
            if row["check"] == check and row["status"] == "fail": row["likely"] = likely
    fin.tallies = results


def _finish_links(wb, state, md, periods, clients, trace, report, gt_sheets: int) -> None:
    """Link Check and Client Files, the tab order (GT's sheets, Master Data, checks, client tabs) and the cell
    index that makes client cells clickable in the preview."""
    typed = [t for t in trace if t["status"] == "typed"]
    report.links = {"linked": sum(1 for t in trace if t["status"] == "linked"), "tabs": len(clients.tabs),
                    "changed": sum(1 for t in trace if t["status"] == "changed"),
                    "typed": [f"{t['label']} {t['period']}: {t['why']}" for t in typed], "wrong": []}
    if not clients.tabs:
        return
    cells = {(w[0], w[1]): f"{sheet}!{ref}" for sheet, spec in report.index.items() for ref, w in spec["cells"].items()
             if w[2] != "line"}
    by_id = fsa.by_id()
    clients.write_check(md.title, periods, trace, cells, {k: v.label for k, v in by_id.items()},
                        {k: v.template_sign for k, v in by_id.items()})
    clients.write_index()
    front = [md, wb[clients.check_title], wb[clients.index_title]]
    ours = wb._sheets[gt_sheets:]
    wb._sheets[gt_sheets:] = front + [ws for ws in ours if ws not in front]
    at = {t["ref"]: t for t in trace}
    report.index[md.title]["links"] = {t["ref"]: t["client"] for t in trace if t["client"]}
    for t in clients.tabs:
        report.index[t.title] = {"header": 0, "label_col": 0 if t.sheet is not None else 3, "client": {"file": t.file, "places": t.places, "how": t.how}, "cells": {
            ref: [at[to[0]]["fid"], at[to[0]]["period"], "client", at[to[0]]["label"], [f"{md.title}!{x}" for x in to]]
            for (tab, ref), to in clients.feeds.items() if tab == t.title}}


def _prove_links(wb, state, md, trace, report) -> None:
    """Work the finished workbook out from the client tabs up (ppa/excel/calc.py) and compare with the figures
    the agent read: every linked Master Data cell, and every FSA input cell. Any difference is reported."""
    from ppa.excel import calc
    sums, fin = calc.Calc(wb), state.financials
    wrong = report.links["wrong"]

    def check(sheet: str, ref: str, want: float, what: str) -> None:
        col, row = re.match(r"([A-Z]+)(\d+)$", ref).groups()
        try:
            got = sums.value(sheet, int(row), column_index_from_string(col))
        except (calc.XlError, calc.Unsupported) as exc:
            got = str(exc)
        if not isinstance(got, (int, float)) or abs(got - want) > 0.001 + 1e-9 * abs(want):
            wrong.append(f"{sheet}!{ref} {what}: shows {got}, expected {want:,.4f}")

    for t in trace:
        if t["read"] is not None and t["status"] == "linked":
            check(md.title, t["ref"], t["read"], t["label"])
    n = 0
    skipped = set(report.skipped_formula)
    for sheet, spec in report.index.items():
        for ref, w in spec["cells"].items():
            if w[2] != "input" or f"{sheet}!{ref}" in skipped:
                continue
            vals = [r["values"][w[1]] for r in fin.master_rows
                    if r.get("fsa_id") == w[0] and (r.get("values") or {}).get(w[1]) is not None]
            if vals:
                n += 1
                check(sheet, ref, sum(vals), f"{w[0]} {w[1]}")
    report.links["fsa_cells"] = n
    report.notes.append(f"Link check: {report.links['linked']} client figures and {n} FSA cells worked out from the client tabs; "
                        + (f"{len(wrong)} do not match: " + "; ".join(wrong[:5]) if wrong else "all match the figures read") + ".")


def _gap_formula(m: dict, p: str, masters: list[dict], col: str, clients) -> tuple[str | None, str]:
    """'Client's figure less its lines' = the client's total cell minus the Master Data rows under that total."""
    by_id = fsa.by_id()
    leaf: dict[str, int] = {}

    def walk(sid: str, sign: int) -> None:
        for s, rid in by_id[sid].formula:
            if by_id[rid].is_subtotal:
                walk(rid, sign * s)
            elif not by_id[rid].writes_to:          # its figures already sit on the row it is shown on
                leaf[rid] = leaf.get(rid, 0) + sign * s
    walk(m["gap_of"], 1)
    parts = (m.get("parts") or {}).get(p) or []
    text, why = clients.link(parts, None)
    if text is None:
        return None, why
    total = sum(x["sign"] * x["value"] * clients.factor(x, False) for x in parts)
    rows = [(leaf[r["fsa_id"]], MASTER_FIRST_ROW + n, r["values"][p]) for n, r in enumerate(masters)
            if r.get("role") == "input" and leaf.get(r.get("fsa_id")) and r["values"].get(p) is not None]
    edited = any(p in (r.get("original") or {}) or r.get("adjustment") for r in masters)
    if not edited and abs(total - sum(s * v for s, _, v in rows) - m["values"][p]) > 0.011:
        return None, "worked out by the agent from several lines"
    return text + "-(" + "".join(("-" if s < 0 else "+") + f"{col}{r}" for s, r, _ in rows).lstrip("+") + ")", ""


def _master_head(ws, state: DealState, periods: list[str]) -> None:
    """Master Data's title and column headings: the same before any figure is read and after."""
    fin = state.financials
    unit = units.LABELS.get(fin.unit or "", fin.unit or "")
    ws["A1"] = "Master Data: client line items feeding FSA-PL and FSA -BS"
    ws["A1"].font = Font(bold=True, size=13)
    ws["A2"] = f"{state.deal.target or state.deal.name} · figures in {unit} · expenses shown as positive numbers"
    _issue_notes(ws, state)
    head = ["#", "Statement", "Client line item", "Heading in client file", "FSA line"] + \
           [_fy_head(p) for p in periods] + ["Source", "Review", "Level"]
    for i, h in enumerate(head, 1):
        c = ws.cell(row=MASTER_FIRST_ROW - 1, column=i, value=h)
        c.fill, c.font = HEAD_FILL, HEAD_FONT
        c.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)


def blank_master(wb, state: DealState) -> None:
    """Master Data laid out before data entry has read anything, so the sheet is in the workbook from the start.
    Its years come with the figures."""
    if MASTER_SHEET in wb.sheetnames:
        return
    ws = wb.create_sheet(MASTER_SHEET)
    _master_head(ws, state, [])
    for col, width in (("A", 6), ("B", 10), ("C", 44), ("D", 30), ("E", 40), ("F", 30), ("G", 40), ("H", 12)):
        ws.column_dimensions[col].width = width
    ws.freeze_panes = f"F{MASTER_FIRST_ROW}"


def _master_sheet(wb, state: DealState, masters: list[dict], periods: list[str], keys: dict[str, str],
                  clients: "client_sheets.ClientBook", trace: list[dict]):
    """Every client line item: statement, label, heading, FSA line (dropdown), figures per period, source,
    review note. Column E drives the FSA sheets; change it to move a line to another FSA row."""
    from openpyxl.worksheet.datavalidation import DataValidation
    name = MASTER_SHEET
    if name in wb.sheetnames:            # never touch an existing template sheet
        name = f"{MASTER_SHEET} (PPA)"
    ws = wb.create_sheet(name)
    _master_head(ws, state, periods)
    hr = MASTER_FIRST_ROW - 1
    grey = Font(color="808080", italic=True)
    flag = PatternFill("solid", fgColor="FFF2CC")
    src_col, rev_col = 6 + len(periods), 7 + len(periods)
    for n, m in enumerate(masters, 1):
        r = hr + n
        stmt = "P&L" if m["statement"] == "pnl" else "BS"
        ws.cell(row=r, column=1, value=n)
        ws.cell(row=r, column=2, value=stmt)
        ws.cell(row=r, column=3, value=m["label"])
        ws.cell(row=r, column=4, value=m.get("heading") or None)
        ws.cell(row=r, column=5, value=keys.get(m.get("fsa_id") or "", None))
        for i, p in enumerate(periods):
            v = m["values"].get(p)
            if v is None:
                continue
            c = ws.cell(row=r, column=6 + i, value=round(v, 6))
            c.number_format = NUM_FMT
            parts = (m.get("parts") or {}).get(p) or []
            own_unit = m.get("role") == "reference" and not m.get("gap_of")
            t = {"ref": c.coordinate, "label": m["label"], "period": p, "fid": m.get("fsa_id"),
                 "fsa": ws.cell(row=r, column=5).value or {"total": "(client total, check only)", "split": "(check only)",
                                                           "reference": "(reference)"}.get(m.get("role"), "(not used)"),
                 "client": [], "read": round(v, 6), "status": "linked", "why": ""}
            trace.append(t)
            if m.get("adjustment") or p in (m.get("original") or {}):     # typed over by the analyst
                c.fill = EDIT_FILL
                t.update(status="changed", why="Typed by the analyst; the reason is in Master Data",
                         read=None if m.get("adjustment") else m["original"][p])
                if parts and clients.link(parts, t["read"], own_unit)[0]:
                    t["client"] = [f"{tab.title}!{ref}" for tab, ref in map(clients.cell_of, parts)]
                continue
            text, why = (_gap_formula(m, p, masters, get_column_letter(6 + i), clients) if m.get("gap_of")
                         else clients.link(parts, v, own_unit))
            if text is None:
                t.update(status="typed", why=f"Typed, not linked: {why}")
                continue
            c.value = "=" + text
            t["client"] = clients.used(parts, c.coordinate, m.get("role") == "input")
            if m.get("gap_of"):
                t["read"] = None if state.figure_edits else t["read"]
        ws.cell(row=r, column=src_col, value=m.get("sources") or None)
        ws.cell(row=r, column=rev_col, value=m.get("review") or None)
        ws.cell(row=r, column=rev_col + 1, value=m.get("level") or None)
        for i in range(len(periods) if clients.tabs else 0):
            c = ws.cell(row=r, column=6 + i)
            if c.value is not None:
                c.font = Font(color=client_sheets.LINK_FONT if is_formula(c) else client_sheets.TYPED_FONT)
        if m.get("role") != "input":
            for c in range(1, rev_col + 1):
                if not 6 <= c < 6 + len(periods) or not clients.tabs:
                    ws.cell(row=r, column=c).font = grey
        elif m.get("review"):
            ws.cell(row=r, column=rev_col).fill = flag
    # dropdown of FSA lines (list kept in a hidden column of this sheet)
    lc = rev_col + 4
    lcl = get_column_letter(lc)
    for i, text in enumerate(keys.values(), 1):
        ws.cell(row=i, column=lc, value=text)
    ws.column_dimensions[lcl].hidden = True
    dv = DataValidation(type="list", formula1=f"${lcl}$1:${lcl}${len(keys)}", allow_blank=True)
    dv.error, dv.errorTitle = "Pick an FSA line from the list (or leave blank).", "FSA line"
    ws.add_data_validation(dv)
    dv.add(f"E{MASTER_FIRST_ROW}:E{MASTER_LAST_ROW}")
    widths = [5, 9, 46, 28, 34] + [12] * len(periods) + [40, 40, 11]
    for i, w in enumerate(widths, 1):
        ws.column_dimensions[get_column_letter(i)].width = w
    ws.freeze_panes = ws.cell(row=MASTER_FIRST_ROW, column=6)
    ws.auto_filter.ref = f"A{hr}:{get_column_letter(rev_col + 1)}{hr + max(len(masters), 1)}"
    return ws


def _issue_notes(ws, state: DealState) -> None:
    """Row 5: a balance sheet that does not balance, and every gap the analyst accepted, with the reason."""
    from ppa.state import issues
    found = issues.build(state)
    bal = issues.balance_note(state, found)
    lines = [bal[0]] if bal else []
    lines += [f"{i.title} ({', '.join(f'{g.period} {g.diff:,.2f}' for g in i.gaps if g.diff)}). Accepted by the analyst: "
              f"{i.accepted.reason}".replace(" ()", "") for i in found if i.accepted and i.kind != issues.BALANCE]
    if not lines:
        return
    ws["A5"] = "\n".join(lines)
    ws["A5"].alignment = Alignment(wrap_text=True, vertical="top")
    ws["A5"].font = Font(bold=True, color="C00000" if bal and not bal[1] else "7F6000")
    ws.merge_cells(start_row=5, start_column=1, end_row=5, end_column=10)
    ws.row_dimensions[5].height = 16 * sum(1 + len(x) // 150 for x in lines)


def _fy_head(p: str) -> str:
    if str(p).startswith("I:"):
        from datetime import date
        d = date.fromisoformat(p[2:])
        return d.strftime("%-d %b %Y") if __import__("os").name != "nt" else d.strftime("%d %b %Y").lstrip("0")
    return f"FY{p[2:4]} " + ("Actual" if p.endswith("A") else "Projected")


def _sheet(wb, title: str, headers: list[str], widths: list[int]):
    name = title
    i = 2
    while name in wb.sheetnames:            # never touch an existing template sheet
        name = f"{title} ({i})"
        i += 1
    ws = wb.create_sheet(name)
    ws.append(headers)
    for i, w in enumerate(widths, 1):
        ws.cell(row=1, column=i).fill, ws.cell(row=1, column=i).font = HEAD_FILL, HEAD_FONT
        ws.column_dimensions[get_column_letter(i)].width = w
    ws.freeze_panes = "A2"
    return ws


def _append_sheets(wb, state: DealState) -> None:
    fin = state.financials
    if fin.checks:
        ws = _sheet(wb, "Checks", ["Status", "Check", "Period", "Expected", "Actual", "Difference", "Detail"],
                    [8, 34, 9, 14, 14, 12, 90])
        for c in sorted(fin.checks, key=lambda c: (c.status == "pass", c.id)):
            ws.append([c.status.upper(), c.name, c.period, c.expected, c.actual, c.diff, c.message])
            if c.status == "fail":
                ws.cell(row=ws.max_row, column=1).fill = PatternFill("solid", fgColor="F8CBAD")
        for row in ws.iter_rows(min_row=2, min_col=4, max_col=6):
            for cell in row:
                cell.number_format = NUM_FMT
    if state.mapping_log:
        ws = _sheet(wb, "Mapping", ["Source file", "Sheet / page", "Cell", "Source label", "FSA line", "Method",
                                    "Confidence", "Reasoning"], [32, 22, 8, 40, 32, 13, 11, 70])
        for d in state.mapping_log:
            li = fsa.by_id().get(d.fsa_id or "")
            ws.append([d.source.file, d.source.sheet or (f"p.{d.source.page}" if d.source.page else ""), d.source.cell,
                       d.source_label, li.label if li else (d.fsa_id or "unmapped"), d.method, d.confidence,
                       d.reasoning])
    if state.questions:
        ws = _sheet(wb, "Questions", ["Agent", "Blocking", "Question", "Answer", "Answered by"], [12, 9, 100, 40, 14])
        for q in sorted(state.questions, key=lambda q: (q.answer is not None, not q.blocking)):
            ws.append([q.agent, "yes" if q.blocking else "", q.text, q.answer, q.answered_by])
            ws.cell(row=ws.max_row, column=3).alignment = Alignment(wrap_text=True, vertical="top")
    con = state.consideration
    if con.items or con.parties:
        ws = _sheet(wb, "Consideration", ["Component", "Amount", "Unit", "Timing / conditions", "Clause", "Page",
                                          "Quote", "Status"], [26, 14, 10, 50, 9, 6, 70, 12])
        for k, v in con.parties.items():
            ws.append([k.title(), v])
        for label, val in (("Signing date", con.signing_date), ("Closing date", con.closing_date)):
            if val and val.value:
                s = val.sources[0] if val.sources else None
                ws.append([label, val.value, None, None, s.clause if s else None, s.page if s else None,
                           s.quote if s else None, val.status])
        if con.pct_acquired and con.pct_acquired.value is not None:
            s = con.pct_acquired.sources[0] if con.pct_acquired.sources else None
            ws.append(["% acquired", con.pct_acquired.value, "%", None, s.clause if s else None,
                       s.page if s else None, s.quote if s else None, con.pct_acquired.status])
        ws.append([])
        for it in con.items:
            s = it.amount.sources[0] if it.amount.sources else None
            ws.append([it.description or it.type, it.amount.value, units.LABELS.get(it.amount.unit or "", it.amount.unit),
                       "; ".join(x for x in (it.timing, it.conditions) if x), s.clause if s else None,
                       s.page if s else None, s.quote if s else None,
                       "FAIR VALUE NEEDED" if it.needs_fair_value else it.amount.status])
            ws.cell(row=ws.max_row, column=2).number_format = NUM_FMT
        ws.append([])
        for label, val in (("Total excl. contingent (Python sum)", con.total_excl_contingent),
                           ("Earn-out maximum (face value, not fair value)", con.contingent_max)):
            if val and val.value is not None:
                ws.append([label, val.value, units.LABELS.get(val.unit or "", val.unit), val.reasoning])
                ws.cell(row=ws.max_row, column=1).font = Font(bold=True)
                ws.cell(row=ws.max_row, column=2).number_format = NUM_FMT
