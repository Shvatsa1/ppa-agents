"""Evidence: where every figure came from, shown on the source document itself.

For an FSA cell (line item × period) this builds what a reviewer needs to verify it:
  * the Master Data rows the workbook's SUMIFS adds up for that cell (subtotals: GT's formula and its parts)
  * each source: file, sheet and cell or PDF page and line, the figure as printed, how it was mapped
  * a preview of the source: the spreadsheet around the cell, or the PDF page, with the spot highlighted

Nothing here recomputes a valuation figure: it reads the deal state and the uploaded files as they are.
"""
from __future__ import annotations

import csv
import re
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path

from openpyxl.utils import column_index_from_string, get_column_letter

from ppa.intake import fsa, units
from ppa.intake.tables import parse_number
from ppa.state import store
from ppa.state.models import DealState, FileRecord, SourceRef

_PDF_LOC = re.compile(r"^p(\d+)\s+line\s+(\d+)$")
_PDF_KEY = re.compile(r"\|p(\d+)\|L(\d+)$")
_CELL = re.compile(r"^\$?([A-Z]{1,3})\$?(\d+)$")
_NUM_IN_QUOTE = re.compile(r":\s*(-?\(?[\d,]+(?:\.\d+)?\)?)")
MAX_ROWS, MAX_COLS = 400, 40
PNG_DPI = 110


# ----------------------------------------------------------------------------- locations
@dataclass
class Loc:
    kind: str                      # excel | pdf | other
    file: str                      # display name (original file name)
    sheet: str | None = None
    cell: str | None = None        # "C5"
    row: int | None = None
    col: int | None = None
    page: int | None = None
    line: int | None = None        # 1-based, as recorded by the PDF reader
    quote: str | None = None

    @property
    def label(self) -> str:
        if self.kind == "excel":
            return f"{self.sheet} › {self.cell}" if self.sheet else (self.cell or "")
        if self.kind == "pdf":
            return f"page {self.page}" + (f", line {self.line}" if self.line else "")
        return ""


def loc_of(ref: SourceRef, key: str | None = None) -> Loc:
    """A source reference as a location. `key` is a mapping id ("file|p2|L17" / "file|sheet|B4")."""
    q = ref.quote
    m = _PDF_LOC.match(ref.cell or "")
    if m:
        return Loc("pdf", ref.file, page=int(m.group(1)), line=int(m.group(2)), quote=q)
    if key and (m := _PDF_KEY.search(key)):
        return Loc("pdf", ref.file, page=int(m.group(1)), line=int(m.group(2)), quote=q)
    if ref.page and not ref.sheet:
        return Loc("pdf", ref.file, page=ref.page, quote=q)
    c = _CELL.match((ref.cell or "").split(":")[0].upper())
    if c:
        return Loc("excel", ref.file, sheet=ref.sheet, cell=f"{c.group(1)}{c.group(2)}",
                   row=int(c.group(2)), col=column_index_from_string(c.group(1)), quote=q)
    return Loc("other", ref.file, sheet=ref.sheet, quote=q)


def file_record(state: DealState, name: str) -> FileRecord | None:
    return next((f for f in state.files if name in (f.original_name, f.name)), None)


def file_path(state: DealState, rec: FileRecord) -> Path | None:
    base = store.upload_dir(state.deal.id).resolve()
    p = (base / Path(rec.name).name).resolve()
    return p if p.parent == base and p.exists() else None


def printed_figure(quote: str | None) -> float | None:
    m = _NUM_IN_QUOTE.search(quote or "")
    return parse_number(m.group(1)) if m else None


# ----------------------------------------------------------------------------- what came from where
@dataclass
class Mark:
    """One extracted figure (or line label) on a source document."""
    loc: Loc
    fid: str | None
    fsa_label: str
    period: str | None = None
    value: float | None = None          # in the deal unit
    kind: str = "value"                 # value | label
    confidence: str | None = None
    method: str | None = None
    status: str = "used"                # used | total | unused


def marks_for(state: DealState, file: str) -> list[Mark]:
    by_id = fsa.by_id()
    out: list[Mark] = []
    fin = state.financials
    for grid in (fin.historicals, fin.projections):
        for fid, per in grid.items():
            li = by_id.get(fid)
            for period, v in per.items():
                for ref in v.sources:
                    if ref.file == file:
                        out.append(Mark(loc_of(ref), fid, li.label if li else fid, period, v.value,
                                        confidence=v.confidence))
    for m in state.mapping_log:
        if m.source.file != file:
            continue
        li = by_id.get(m.fsa_id or "")
        if li and not li.is_subtotal:
            status, lab = "used", li.label
        elif li:
            status, lab = "total", f"{li.label} (total: check only)"
        elif m.fsa_id == "ignore":
            status, lab = "unused", "Ignored"
        else:
            status, lab = "unused", "Not mapped"
        out.append(Mark(loc_of(m.source, m.id), m.fsa_id, lab, kind="label", confidence=m.confidence,
                        method=m.method, status=status))
    return out


# ----------------------------------------------------------------------------- spreadsheet previews
@lru_cache(maxsize=6)
def _workbook(path: str, mtime: float):
    from openpyxl import load_workbook
    return load_workbook(path, data_only=True, read_only=False)


def sheet_names(path: Path) -> list[str]:
    ext = path.suffix.lower()
    if ext in (".xlsx", ".xlsm"):
        return [ws.title for ws in _workbook(str(path), path.stat().st_mtime).worksheets]
    if ext == ".xls":
        import xlrd
        return [s.name for s in xlrd.open_workbook(str(path)).sheets()]
    if ext == ".csv":
        return [path.stem]
    return []


def _grid(path: Path, sheet: str | None) -> tuple[list[list], str]:
    ext = path.suffix.lower()
    if ext in (".xlsx", ".xlsm"):
        wb = _workbook(str(path), path.stat().st_mtime)
        ws = wb[sheet] if sheet in wb.sheetnames else wb.worksheets[0]
        rows = [list(r) for r in ws.iter_rows(min_row=1, max_row=min(ws.max_row, MAX_ROWS),
                                              max_col=min(ws.max_column, MAX_COLS), values_only=True)]
        return rows, ws.title
    if ext == ".xls":
        import xlrd
        book = xlrd.open_workbook(str(path))
        sh = book.sheet_by_name(sheet) if sheet in book.sheet_names() else book.sheet_by_index(0)
        return [[sh.cell_value(r, c) for c in range(min(sh.ncols, MAX_COLS))]
                for r in range(min(sh.nrows, MAX_ROWS))], sh.name
    with path.open(encoding="utf-8-sig", errors="replace", newline="") as fh:
        return [row[:MAX_COLS] for _, row in zip(range(MAX_ROWS), csv.reader(fh))], path.stem


def _fmt(v) -> tuple[str, bool]:
    if v is None or v == "":
        return "", False
    if isinstance(v, bool):
        return str(v), False
    if isinstance(v, (int, float)):
        if abs(v) >= 1000 or v != int(v):
            return (f"{v:,.2f}" if v != int(v) else f"{int(v):,}"), True
        return str(int(v)), True
    if hasattr(v, "strftime"):
        return v.strftime("%d-%b-%Y"), False
    return str(v), False


def sheet_view(path: Path, sheet: str | None, marks: list[Mark] | None = None, focus: str | None = None,
               window: int | None = None) -> dict:
    """The sheet as a grid of display strings, with extracted cells marked. window = rows either side of
    the focus cell (a preview); None = the whole used range (the document viewer)."""
    rows, title = _grid(path, sheet)
    # trim empty trailing rows / columns
    while rows and not any(c not in (None, "") for c in rows[-1]):
        rows.pop()
    ncols = max((max((i + 1 for i, c in enumerate(r) if c not in (None, "")), default=0) for r in rows), default=0)
    fr = fc = None
    if focus and (m := _CELL.match(focus.upper())):
        fr, fc = int(m.group(2)), column_index_from_string(m.group(1))
        ncols = max(ncols, fc)
    r0, r1 = 1, len(rows)
    if window is not None and fr:
        r0, r1 = max(1, fr - window), min(len(rows), fr + window)
    c1 = min(ncols, MAX_COLS) if window is None else min(ncols, max(fc or 1, 12) + 2, MAX_COLS)
    by_cell: dict[str, list[Mark]] = {}
    for mk in marks or []:
        if mk.loc.kind == "excel" and mk.loc.cell and (mk.loc.sheet in (None, title)):
            by_cell.setdefault(mk.loc.cell, []).append(mk)
    label_rows = {mk.loc.row for v in by_cell.values() for mk in v if mk.kind == "label"}
    out_rows = []
    for r in range(r0, r1 + 1):
        src = rows[r - 1] if r - 1 < len(rows) else []
        cells = []
        for c in range(1, c1 + 1):
            ref = f"{get_column_letter(c)}{r}"
            text, is_num = _fmt(src[c - 1] if c - 1 < len(src) else None)
            ms = by_cell.get(ref, [])
            cls = []
            if is_num:
                cls.append("n")
            if any(m.kind == "value" for m in ms):
                cls.append("x-val")
            elif ms:
                cls.append("x-lab x-" + ms[0].status)
            if ref == focus:
                cls.append("x-focus")
            tip = " · ".join(dict.fromkeys(
                (f"{m.fsa_label} {m.period or ''}".strip() if m.kind == "value" else f"→ {m.fsa_label}") for m in ms))
            cells.append({"ref": ref, "v": text, "cls": " ".join(cls), "tip": tip})
        out_rows.append({"n": r, "cells": cells, "focus": r == fr, "mapped": r in label_rows})
    return {"sheet": title, "cols": [get_column_letter(c) for c in range(1, c1 + 1)], "rows": out_rows,
            "focus": focus, "truncated": len(rows) >= MAX_ROWS}


# ----------------------------------------------------------------------------- PDF previews
@lru_cache(maxsize=24)
def _pdf_lines(path: str, mtime: float, page_no: int) -> tuple[float, float, list[dict]]:
    import pdfplumber
    from ppa.intake.tables import clean_page
    from ppa.intake.tables import fast_text, page_sort
    quick = fast_text(Path(path))
    with pdfplumber.open(path) as pdf:
        if not 1 <= page_no <= len(pdf.pages):
            return 1.0, 1.0, []
        page = pdf.pages[page_no - 1]
        if quick and page_no <= len(quick) and page_sort(quick[page_no - 1]) == "picture":
            return float(page.width), float(page.height), []      # a scan: the picture is shown, no text lines
        cp = clean_page(page)
        lines = []
        for ln in cp.extract_text_lines(return_chars=True):
            words, cur = [], None
            for ch in ln.get("chars", []):           # split the line into words with their boxes
                if not ch["text"].strip():
                    cur = None
                    continue
                if cur and ch["x0"] - cur["x1"] < 1.5:
                    cur["text"] += ch["text"]
                    cur["x1"] = ch["x1"]
                else:
                    cur = {"text": ch["text"], "x0": ch["x0"], "x1": ch["x1"]}
                    words.append(cur)
            lines.append({"text": ln["text"], "x0": ln["x0"], "x1": ln["x1"], "top": ln["top"],
                          "bottom": ln["bottom"], "words": words})
        return float(page.width), float(page.height), lines


def pdf_page_count(path: Path) -> int:
    import pdfplumber
    with pdfplumber.open(str(path)) as pdf:
        return len(pdf.pages)


def page_png(state: DealState, path: Path, page_no: int) -> Path | None:
    """The page as a PNG, rendered once and cached in the deal's folder."""
    cache = store.deal_dir(state.deal.id) / "previews"
    out = cache / f"{path.stem[:60]}-{int(path.stat().st_mtime)}-p{page_no}.png"
    if out.exists():
        return out
    import pdfplumber
    with pdfplumber.open(str(path)) as pdf:
        if not 1 <= page_no <= len(pdf.pages):
            return None
        cache.mkdir(parents=True, exist_ok=True)
        from ppa.intake.pdf_cache import PDFIUM_LOCK
        with PDFIUM_LOCK:
            pdf.pages[page_no - 1].to_image(resolution=PNG_DPI).original.save(out, format="PNG")
    return out


def _pct(v: float, whole: float) -> float:
    return round(100 * v / whole, 3) if whole else 0


def period_order(state: DealState, file: str, page: int) -> list[str]:
    """The years of a PDF page's table in column order, as the reader assigned them (figures are read
    right-aligned: the last N figures of a line are the N years)."""
    where = f"{file} p.{page}"
    t = next((t for t in state.financials.tables if t.get("where") == where), None)
    return list(t.get("periods") or []) if t else []


def _figure_word(words: list[dict], target: float | None, period: str | None, order: list[str], taken: set):
    nums = [w for w in words if parse_number(w["text"]) is not None]
    if order and period in order and len(nums) >= len(order):
        w = nums[len(nums) - len(order) + order.index(period)]
        if target is None or abs(abs(parse_number(w["text"])) - abs(target)) < 0.006:
            return w
    for w in nums:                                   # no column order: the first unused word with the amount
        if target is not None and id(w) not in taken and abs(abs(parse_number(w["text"])) - abs(target)) < 0.006:
            return w
    return None


def page_boxes(path: Path, page_no: int, marks: list[Mark], focus_line: int | None = None,
               focus_period: str | None = None, order: list[str] | None = None) -> dict:
    """Highlight boxes (as % of the page) for every extracted line on the page, and the printed figure
    within it: the column of the mark's year where the table's year order is known."""
    w, h, lines = _pdf_lines(str(path), path.stat().st_mtime, page_no)
    boxes: dict[int, dict] = {}
    for mk in marks:
        if mk.loc.kind != "pdf" or mk.loc.page != page_no or not mk.loc.line:
            continue
        i = mk.loc.line
        if not 1 <= i <= len(lines):
            continue
        ln = lines[i - 1]
        b = boxes.setdefault(i, {"line": i, "top": _pct(ln["top"] - 1.5, h), "left": _pct(ln["x0"] - 2, w),
                                 "width": _pct(ln["x1"] - ln["x0"] + 4, w), "height": _pct(ln["bottom"] - ln["top"] + 3, h),
                                 "tips": [], "kind": "label", "status": mk.status, "figs": [], "taken": set(),
                                 "focus": i == focus_line})
        if mk.kind == "value":
            b["kind"] = "value"
            b["status"] = "used"
            b["tips"].append(f"{mk.fsa_label} {mk.period}: {mk.value:,.2f}" if mk.value is not None else mk.fsa_label)
            wd = _figure_word(ln["words"], printed_figure(mk.loc.quote), mk.period, order or [], b["taken"])
            if wd is not None and id(wd) not in b["taken"]:
                b["taken"].add(id(wd))
                b["figs"].append({"top": _pct(ln["top"] - 1, h), "left": _pct(wd["x0"] - 1.5, w),
                                  "width": _pct(wd["x1"] - wd["x0"] + 3, w), "height": _pct(ln["bottom"] - ln["top"] + 2, h),
                                  "focus": i == focus_line and mk.period == focus_period})
        elif not b["tips"]:
            b["tips"].append(f"→ {mk.fsa_label}")
    for b in boxes.values():
        b["tip"] = " · ".join(dict.fromkeys(b["tips"]))
        del b["taken"]
    return {"boxes": sorted(boxes.values(), key=lambda b: b["line"]), "lines": len(lines),
            "text_layer": bool(lines), "aspect": f"{w:.1f} / {h:.1f}"}


# ----------------------------------------------------------------------------- the evidence drawer
@dataclass
class SourceView:
    loc: Loc
    file_known: bool
    printed: float | None = None
    mapping: dict | None = None
    preview: dict | None = None
    preview_kind: str = "none"         # sheet | pdf | none


@dataclass
class Evidence:
    fid: str
    label: str
    statement: str
    period: str
    value: float | None
    unit_label: str
    is_subtotal: bool = False
    status: str | None = None
    confidence: str | None = None
    reasoning: str | None = None
    formula: list[dict] = field(default_factory=list)     # subtotal: [{sign, fid, label, value}]
    master: list[dict] = field(default_factory=list)      # Master Data rows summed by the FSA cell
    master_total: float | None = None
    sources: list[SourceView] = field(default_factory=list)
    shown_on: str | None = None                           # no own row on GT's sheet
    questions: list = field(default_factory=list)


def _period_values(state: DealState, period: str) -> dict[str, float]:
    fin = state.financials
    vals = {fid: per[period].value for fid, per in fin.historicals.items() if period in per}
    vals.update({fid: per[period].value for fid, per in fin.projections.items() if period in per})
    return {k: v for k, v in vals.items() if v is not None}


def same_line(label: Loc, fig: Loc) -> bool:
    """Is `fig` a figure of the line whose label sits at `label`? PDF: the same line. Spreadsheet: the same
    row (years across columns) or, below the label, the same column (years down rows)."""
    if label.file != fig.file or label.kind != fig.kind:
        return False
    if label.kind == "pdf":
        return label.page == fig.page and label.line == fig.line
    if label.kind == "excel" and label.sheet == fig.sheet and label.row and fig.row:
        return label.row == fig.row or (label.col == fig.col and fig.row > label.row)
    return False


def _mapping_for(state: DealState, loc: Loc, fid: str) -> dict | None:
    """The mapping decision behind a source figure (preferring one that maps to this FSA line)."""
    li = fsa.by_id().get(fid)
    wanted = {fid, li.writes_to if li else None}
    hits = [(m, loc_of(m.source, m.id)) for m in state.mapping_log if m.source.file == loc.file]
    hits = [(m, ml) for m, ml in hits if same_line(ml, loc)]
    hits.sort(key=lambda h: (h[0].fsa_id not in wanted, h[1].row != loc.row))
    if not hits:
        return None
    m, ml = hits[0]
    return {"id": m.id, "label": m.source_label, "method": m.method, "confidence": m.confidence,
            "reasoning": m.reasoning, "status": m.status, "cell": ml.cell}


def source_view(state: DealState, loc: Loc, marks_cache: dict, preview: bool = True,
                period: str | None = None) -> SourceView:
    rec = file_record(state, loc.file)
    path = file_path(state, rec) if rec else None
    sv = SourceView(loc, path is not None, printed=printed_figure(loc.quote))
    if not (preview and path):
        return sv
    marks = marks_cache.setdefault(loc.file, marks_for(state, loc.file))
    try:
        if loc.kind == "excel":
            sv.preview = sheet_view(path, loc.sheet, marks, focus=loc.cell, window=7)
            sv.preview_kind = "sheet"
        elif loc.kind == "pdf" and loc.page:
            sv.preview = {"page": loc.page, **page_boxes(path, loc.page, marks, focus_line=loc.line,
                                                           focus_period=period,
                                                           order=period_order(state, loc.file, loc.page))}
            sv.preview_kind = "pdf"
    except Exception as exc:          # a preview must never break the evidence panel
        sv.preview, sv.preview_kind = {"error": f"{type(exc).__name__}: {exc}"}, "error"
    return sv


def cell_evidence(state: DealState, fid: str, period: str) -> Evidence:
    by_id = fsa.by_id()
    li = by_id.get(fid)
    if li is None:
        raise KeyError(fid)
    fin = state.financials
    vals = _period_values(state, period)
    unit_label = units.LABELS.get(fin.unit or "", fin.unit or "")
    ev = Evidence(fid, (fin.segment_labels or {}).get(fid) or li.label, li.statement, period, None, unit_label,
                  is_subtotal=li.is_subtotal)
    if li.is_subtotal:
        sub = fsa.compute_subtotals(vals)
        ev.value = sub.get(fid)
        for sign, ref in li.formula:
            rli = by_id.get(ref)
            ev.formula.append({"sign": sign, "fid": ref, "label": (fin.segment_labels or {}).get(ref) or (rli.label if rli else ref),
                               "value": sub.get(ref), "is_subtotal": bool(rli and rli.is_subtotal)})
        return ev
    v = (fin.historicals.get(fid) or {}).get(period) or (fin.projections.get(fid) or {}).get(period)
    if li.writes_to:
        tgt = by_id.get(li.writes_to)
        ev.shown_on = tgt.label if tgt else li.writes_to
    if v is not None:
        ev.value, ev.status, ev.confidence, ev.reasoning = v.value, v.status, v.confidence, v.reasoning
        cache: dict = {}
        for i, ref in enumerate(v.sources):
            sv = source_view(state, loc_of(ref), cache, preview=i < 6, period=period)
            sv.mapping = _mapping_for(state, sv.loc, fid)
            ev.sources.append(sv)
    target = li.writes_to or fid
    rows = [r for r in fin.master_rows if r.get("fsa_id") == target and r.get("role") == "input"
            and period in (r.get("values") or {})]
    ev.master = [{"label": r["label"], "value": r["values"][period], "sources": r.get("sources", ""),
                  "review": r.get("review", ""), "heading": r.get("heading", "")} for r in rows]
    ev.master_total = round(sum(r["value"] for r in ev.master), 6) if ev.master else None
    ev.questions = [q for q in state.questions if not q.answer and fid in q.field_path]
    return ev


def total_evidence(state: DealState, key: str, period: str) -> dict:
    """The client's own reported total behind a failed check, shown on the document: the exact cell or line for
    that year. `key` is "sub:<FSA total>" or "src:<client total row>"."""
    from ppa.state import issues
    checks = {c.period: c for c in state.financials.checks if c.period and c.id == f"{key}:{c.period}"}
    c = checks.get(period)
    if c is None:
        raise KeyError(key)
    src = key.startswith("src:")
    fid = None if src else key.split(":", 1)[1]
    ref = issues.client_ref(c)
    row = next((m for m in state.mapping_log if src and m.id == key[4:]), None)
    if ref is None and row is not None:                      # run before the year's cell was recorded: the row
        ref = row.source
    sv = None
    if ref is not None:
        loc = loc_of(ref, key[4:] if src else None)
        marks = marks_for(state, loc.file)
        label = row.source_label if row else fsa_label(fid).replace(" (total: check only)", "")
        marks.append(Mark(loc, fid, label, period, c.actual if src else c.expected))
        sv = source_view(state, loc, {loc.file: marks}, period=period)
        sv.loc.quote = None
    return {"key": key, "fid": fid, "period": period, "source": sv, "unit": "the file's unit" if src else
            units.LABELS.get(state.financials.unit or "", state.financials.unit or ""),
            "label": row.source_label if row else (fsa_label(fid).replace(" (total: check only)", "") if fid else "Client total"),
            "client": c.actual if src else c.expected, "lines": c.expected if src else c.actual,
            "gap": (c.actual or 0) - (c.expected or 0) if not src else (c.expected or 0) - (c.actual or 0),
            "years": [(p, x.status) for p, x in sorted(checks.items())]}


def mapping_evidence(state: DealState, mid: str):
    m = next((m for m in state.mapping_log if m.id == mid), None)
    if m is None:
        raise KeyError(mid)
    loc = loc_of(m.source, m.id)
    sv = source_view(state, loc, {})
    li = fsa.by_id().get(m.fsa_id or "")
    used = []
    for grid in (state.financials.historicals, state.financials.projections):
        for fid, per in grid.items():
            for period, v in per.items():
                for ref in v.sources:
                    if same_line(loc, loc_of(ref)):
                        used.append({"fid": fid, "period": period, "value": v.value,
                                     "label": fsa.by_id()[fid].label if fid in fsa.by_id() else fid})
    used.sort(key=lambda u: u["period"])
    return {"m": m, "source": sv, "fsa_label": li.label if li else None, "used": used,
            "is_subtotal": bool(li and li.is_subtotal)}


def fsa_label(fid: str | None) -> str:
    li = fsa.by_id().get(fid or "")
    if li:
        return li.label + (" (total: check only)" if li.is_subtotal else "")
    return "Ignored" if fid == "ignore" else "Not mapped"


def doc_counts(state: DealState) -> dict[str, int]:
    """Figures used in the FSA, per source document."""
    out: dict[str, int] = {}
    for grid in (state.financials.historicals, state.financials.projections):
        for per in grid.values():
            for v in per.values():
                for ref in {r.file for r in v.sources}:
                    out[ref] = out.get(ref, 0) + 1
    return out
