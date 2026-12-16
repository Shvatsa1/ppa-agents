"""The output workbook as an Excel-style preview: the real cells of output.xlsx, read only.

Nothing is calculated here. Figures are the results stored in the file by ppa/excel/calc.py, shown in each
cell's own number format; formulas are the file's own text. cells.json, written next to the workbook by the
writer, says which FSA line and year a cell holds, and that is what makes a cell clickable.
"""
from __future__ import annotations

import datetime as dt
import json
import re
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path
from xml.etree import ElementTree

from openpyxl import load_workbook
from openpyxl.utils import get_column_letter
from openpyxl.utils.cell import coordinate_from_string, column_index_from_string

from ppa.orchestrator import runner
from ppa.orchestrator.runner import CELL_INDEX
from ppa.state import edits, lines, store
from ppa.state.models import DealState

MAX_ROWS, MAX_COLS = 1500, 120


# ----------------------------------------------------------------------------- number formats
_COND = re.compile(r"\[[^\]]*\]")


def _sections(fmt: str) -> list[str]:
    out, cur, quoted, i = [], "", False, 0
    while i < len(fmt):
        ch = fmt[i]
        if ch == "\\" and not quoted and i + 1 < len(fmt):
            cur += fmt[i:i + 2]
            i += 2
            continue
        if ch == '"':
            quoted = not quoted
        if ch == ";" and not quoted:
            out.append(cur)
            cur = ""
        else:
            cur += ch
        i += 1
    return out + [cur]


def format_number(v: float, fmt: str | None) -> str:
    """A number in an Excel format: thousands, decimals, %, brackets for negatives, "-" for zero, quoted
    text, and the _x / *x spacing of accounting formats. Unknown parts are shown as General."""
    if not fmt or fmt == "General" or fmt == "@":
        if v == int(v) and abs(v) < 1e15:
            return str(int(v))
        return f"{v:.10g}"
    secs = _sections(fmt)
    neg = v < 0
    if neg and len(secs) > 1:
        sec, x = secs[1], -v
    elif v == 0 and len(secs) > 2:
        sec, x = secs[2], 0.0
    else:
        sec, x = secs[0], abs(v)
    sec = _COND.sub("", sec)
    out, num, i, quoted = [], "", 0, False         # out: text parts, None marks where the number goes
    while i < len(sec):
        ch = sec[i]
        if quoted:
            if ch == '"':
                quoted = False
            else:
                out.append(ch)
        elif ch == '"':
            quoted = True
        elif ch == "\\" and i + 1 < len(sec):
            out.append(sec[i + 1])
            i += 1
        elif ch in "_*" and i + 1 < len(sec):
            i += 1
        elif ch in "0#?.,":
            if not num:
                out.append(None)
            num += ch
        else:
            out.append(ch)
        i += 1
    if num and not any(c in "0#" for c in num):      # "-"?? : spacing only
        num, out = "", [o for o in out if o is not None]
    text = ""
    if num:
        pct = "%" in [o for o in out if o]
        body = num.rstrip(",")
        x = x / 1000 ** (len(num) - len(body)) * (100 if pct else 1)
        whole, _, dec = body.partition(".")
        places = sum(1 for c in dec if c in "0#?")
        text = f"{x:,.{places}f}" if "," in whole else f"{x:.{places}f}"
        if "0" not in whole and text.startswith("0."):
            text = text[1:]
    s = "".join(text if o is None else o for o in out)
    if neg and len(secs) == 1 and re.search(r"[1-9]", text):
        s = "-" + s
    return re.sub(r"\s+", " ", s).strip()


def _is_date(fmt: str) -> bool:
    f = re.sub(r'"[^"]*"|\\.|\[[^\]]*\]', "", fmt or "")
    return bool(re.search(r"[dyh]|mmm", f, re.I))


def display(v, fmt: str | None) -> tuple[str, bool]:
    """(text, is it a number)"""
    if v is None or v == "":
        return "", False
    if isinstance(v, bool):
        return str(v).upper(), False
    if isinstance(v, (int, float)):
        if _is_date(fmt or ""):
            try:
                return (dt.datetime(1899, 12, 30) + dt.timedelta(days=float(v))).strftime("%d-%b-%Y"), True
            except (OverflowError, ValueError):
                pass
        return format_number(float(v), fmt), True
    if hasattr(v, "strftime"):
        return v.strftime("%d-%b-%Y"), True
    return str(v), False


# ----------------------------------------------------------------------------- the file's own look
_THEME_ORDER = ["lt1", "dk1", "lt2", "dk2", "accent1", "accent2", "accent3", "accent4", "accent5", "accent6", "hlink",
                "folHlink"]
_THEME_DEFAULT = ["FFFFFF", "000000", "EEECE1", "1F497D", "4F81BD", "C0504D", "9BBB59", "8064A2", "4BACC6", "F79646",
                  "0000FF", "800080"]


def _theme(wb) -> list[str]:
    try:
        root = ElementTree.fromstring(wb.loaded_theme)
        ns = {"a": "http://schemas.openxmlformats.org/drawingml/2006/main"}
        sch = root.find(".//a:clrScheme", ns)
        out = []
        for name, dflt in zip(_THEME_ORDER, _THEME_DEFAULT):
            el = sch.find(f"a:{name}", ns)
            kid = el[0] if el is not None and len(el) else None
            out.append((kid.get("lastClr") or kid.get("val") or dflt) if kid is not None else dflt)
        return [c if re.fullmatch(r"[0-9A-Fa-f]{6}", c) else d for c, d in zip(out, _THEME_DEFAULT)]
    except Exception:            # a file without a theme uses Office's
        return _THEME_DEFAULT


def _colour(c, theme: list[str]) -> str | None:
    if c is None:
        return None
    if c.type == "rgb" and isinstance(c.rgb, str) and len(c.rgb) == 8:
        rgb = c.rgb[2:]
    elif c.type == "theme" and c.theme is not None and c.theme < len(theme):
        rgb = theme[c.theme]
    elif c.type == "indexed":
        from openpyxl.styles.colors import COLOR_INDEX
        if c.indexed >= len(COLOR_INDEX):
            return None
        rgb = COLOR_INDEX[c.indexed][2:]
    else:
        return None
    t = c.tint or 0
    if t:
        ch = [int(rgb[i:i + 2], 16) for i in (0, 2, 4)]
        ch = [round(x * (1 + t)) if t < 0 else round(x + (255 - x) * t) for x in ch]
        rgb = "".join(f"{max(0, min(255, x)):02X}" for x in ch)
    return "#" + rgb


def _style(cell, theme) -> str:
    css = []
    f = cell.font
    if f.b:
        css.append("font-weight:600")
    if f.i:
        css.append("font-style:italic")
    col = _colour(f.color, theme)
    if col and col.upper() != "#000000":
        css.append(f"color:{col}")
    if cell.fill.fill_type == "solid":
        bg = _colour(cell.fill.fgColor, theme)
        if bg and bg.upper() != "#FFFFFF":
            css.append(f"background-color:{bg}")
    a = cell.alignment
    if a.horizontal in ("center", "right", "left", "centerContinuous"):
        css.append("text-align:" + ("center" if a.horizontal.startswith("center") else a.horizontal))
    if a.indent:
        css.append(f"padding-left:{4 + int(a.indent * 8)}px")
    for side, name in ((cell.border.top, "top"), (cell.border.bottom, "bottom")):
        if side is not None and side.style:
            css.append(f"border-{name}:{'3px double' if side.style == 'double' else '1px solid'} #52525b")
    return ";".join(css)


# ----------------------------------------------------------------------------- reading the file
@lru_cache(maxsize=6)
def _book(path: str, mtime: float) -> dict:
    """Every sheet as display cells. Cached per file version, so moving between tabs is instant."""
    wf, wv = load_workbook(path), load_workbook(path, data_only=True)
    theme = _theme(wf)
    out = {}
    for ws in wf.worksheets:
        if ws.sheet_state != "visible":
            continue
        wsv = wv[ws.title]
        filled = [(r, c) for (r, c), cell in ws._cells.items() if cell.value is not None and c <= MAX_COLS]
        last_r = min(max((r for r, _ in filled), default=1) + 3, MAX_ROWS)
        hidden, width = set(), {}
        for key, d in ws.column_dimensions.items():
            lo = d.min or column_index_from_string(key)
            for c in range(lo, min(d.max or lo, MAX_COLS) + 1):
                if d.hidden:
                    hidden.add(c)
                if d.width:
                    width[c] = d.width
        default_w = ws.sheet_format.defaultColWidth or 9.1
        last_c = max((c for _, c in filled if c not in hidden), default=1)
        cols = [c for c in range(1, last_c + 1) if c not in hidden]
        covered, spans = set(), {}
        for m in ws.merged_cells.ranges:
            if m.min_col > last_c:
                continue
            vis = [c for c in range(m.min_col, min(m.max_col, last_c) + 1) if c not in hidden]
            spans[(m.min_row, m.min_col)] = (len(vis), m.max_row - m.min_row + 1)
            covered |= {(r, c) for r in range(m.min_row, m.max_row + 1) for c in range(m.min_col, m.max_col + 1)}
            covered.discard((m.min_row, m.min_col))
        styles: dict[str, str] = {}
        rows = []
        for r in range(1, last_r + 1):
            if ws.row_dimensions[r].hidden:
                continue
            cells = []
            for c in cols:
                if (r, c) in covered:
                    continue
                cell = ws._cells.get((r, c))
                ref = f"{get_column_letter(c)}{r}"
                if cell is None:
                    cells.append({"ref": ref, "v": "", "n": False, "f": None, "s": "", "wrap": False, "span": None, "raw": None})
                    continue
                is_f = cell.data_type == "f"
                val = wsv._cells[(r, c)].value if (r, c) in wsv._cells else None
                text, num = display(val if is_f else cell.value, cell.number_format)
                css = _style(cell, theme)
                f = cell.value if is_f else None
                cells.append({"ref": ref, "v": text, "n": num, "f": str(getattr(f, "text", f)) if is_f else None,
                              "s": styles.setdefault(css, f"s{len(styles)}") if css else "",
                              "wrap": bool(cell.alignment.wrap_text), "span": spans.get((r, c)),
                              "raw": val if is_f else cell.value})
            rows.append({"n": r, "cells": cells})
        out[ws.title] = {"title": ws.title, "rows": rows, "styles": [(n, css) for css, n in styles.items()],
                         "cols": [{"c": c, "l": get_column_letter(c),
                                   "w": max(28, min(560, round(width.get(c, default_w) * 7 + 5)))} for c in cols]}
    return out


@lru_cache(maxsize=32)
def _sheet_names(path: str, mtime: float) -> list[str]:
    """The visible sheets, read from the workbook's table of contents only: reading every cell of a workbook
    with the client's files as tabs takes tens of seconds, and a page only needs the names."""
    wb = load_workbook(path, read_only=True)
    try:
        return [ws.title for ws in wb.worksheets if ws.sheet_state == "visible"]
    finally:
        wb.close()


_warming: set[tuple[str, float]] = set()


def _warm(path: str, mtime: float) -> None:
    """Read every cell in the background, so the first cell card does not wait for it."""
    import threading
    key = (path, mtime)
    if key in _warming:
        return
    _warming.add(key)

    def work():
        try:
            _book(path, mtime)
        except Exception:
            _warming.discard(key)
    threading.Thread(target=work, name="warm-book", daemon=True).start()


@dataclass
class Workbook:
    path: Path
    index: dict                       # sheet -> {"header", "label_col", "cells"}
    sheets: list[str]
    refs: dict = field(default_factory=dict)        # (fsa id, period) -> "sheet!cell" on the FSA sheets


def open_workbook(state: DealState) -> Workbook | None:
    if not state.output_workbook:
        return None
    path = store.deal_dir(state.deal.id) / state.output_workbook
    if not path.exists():
        return None
    ix = path.with_name(CELL_INDEX)
    index = json.loads(ix.read_text(encoding="utf-8")) if ix.exists() else {}
    mtime = path.stat().st_mtime
    wb = Workbook(path, index, _sheet_names(str(path), mtime))
    _warm(str(path), mtime)
    for sheet, spec in index.items():
        for ref, what in spec["cells"].items():
            if what[2] not in ("line", "client"):
                wb.refs.setdefault((what[0], what[1]), f"{sheet}!{ref}")
    return wb


_indexing: set[str] = set()


def ensure_indexed(state: DealState) -> DealState:
    """A workbook written before the preview existed has no cell index: write it again once, from the saved state.
    That takes as long as writing the workbook (every client file becomes tabs), so it runs in the background and
    the page opens at once; cell cards appear when it is done."""
    import threading
    deal_id = state.deal.id
    wb = open_workbook(state)
    if wb is None or wb.index or runner.is_running(deal_id) or deal_id in _indexing:
        return state
    _indexing.add(deal_id)

    def work():
        try:
            runner.rewrite_workbook(deal_id)
        except Exception:                       # the page works without the index; a re-run writes it
            pass
        finally:
            _indexing.discard(deal_id)
    threading.Thread(target=work, name=f"index-{deal_id}", daemon=True).start()
    return state


def what(wb: Workbook, sheet: str, ref: str) -> list | None:
    return (wb.index.get(sheet) or {}).get("cells", {}).get(ref)


def cell_at(wb: Workbook, sheet: str, ref: str) -> dict | None:
    book = _book(str(wb.path), wb.path.stat().st_mtime)
    try:
        _, r = coordinate_from_string(ref)
    except Exception:
        return None
    row = next((x for x in (book.get(sheet) or {"rows": []})["rows"] if x["n"] == r), None)
    return next((c for c in row["cells"] if c["ref"] == ref), None) if row else None


def failing(state: DealState) -> dict[tuple[str, str], str]:
    """FSA totals that fail a check (and are not accepted): (fsa id, period) -> what is wrong."""
    from ppa.state import issues
    settled = {cid for i in issues.build(state) if i.accepted for cid in i.check_ids} if state.accepted_checks else set()
    out: dict[tuple[str, str], str] = {}
    for c in state.financials.checks:
        if c.status != "fail" or not c.period or c.id in settled:
            continue
        if c.id.startswith("sub:"):
            out.setdefault((c.id.split(":")[1], c.period), c.message)
        elif c.id.startswith("bal:"):
            for fid in ("total_assets", "total_equity_and_liabilities"):
                out[(fid, c.period)] = c.message
    return out


def grid(state: DealState, wb: Workbook, sheet: str | None) -> dict:
    """One sheet ready to draw, with the cells that can be clicked, need review, fail or were changed marked."""
    book = _book(str(wb.path), wb.path.stat().st_mtime)
    name = sheet if sheet in book else wb.sheets[0]
    sh, spec = book[name], wb.index.get(name) or {"header": 0, "label_col": 0, "cells": {}}
    fin = state.financials
    bad = failing(state)
    changed = edits.edited(state)
    marks: dict[str, tuple[str, str]] = {}
    counts = {"review": 0, "fail": 0, "edit": 0}
    for ref, w in spec["cells"].items():
        fid, period, kind = w[0], w[1], w[2]
        if kind == "client":
            marks[ref] = ("k-client", "Feeds " + ", ".join(w[4]))
            continue
        v = (fin.historicals if period.endswith("A") else fin.projections).get(fid, {}).get(period)
        cls, tip = ["k-" + kind], ""
        if kind == "line":
            key = edits.line_key(w[3])
            hit = [e for e in changed.get((fid, period), [])
                   if e.line == key or (e.line is None and len(edits.feeding_rows(state, fid, period)) == 1)]
            if hit or (w[3].startswith(edits.ADJUSTMENT) and changed.get((fid, period))):
                cls.append("m-edit")
                tip = "Changed by you" if hit else ""
        else:
            if kind == "input" and v is not None:
                cls.append("has")
            if changed.get((fid, period)):
                cls.append("m-edit")
                tip = "Changed by you"
                counts["edit"] += 1
            elif v is not None and v.confidence == "low" and v.status != "overridden":
                cls.append("m-review")
                tip = "Needs review: the agent was unsure which FSA line this belongs to"
                counts["review"] += 1
            if (fid, period) in bad:
                cls.append("m-fail")
                tip = bad[(fid, period)]
                counts["fail"] += 1
        marks[ref] = (" ".join(cls), tip)
    return {**sh, "header": spec["header"], "label_col": spec["label_col"], "marks": marks, "counts": counts}


# ----------------------------------------------------------------------------- the card for a clicked cell
def cell_card(state: DealState, wb: Workbook, sheet: str, ref: str) -> dict | None:
    """What the side panel shows for one cell: what it holds, what feeds it, what is wrong with it."""
    from ppa.intake import fsa
    cell = cell_at(wb, sheet, ref)
    if cell is None:
        return None
    fin = state.financials
    out = {"sheet": sheet, "ref": ref, "text": cell["v"], "formula": cell["f"], "kind": "other", "rows": [], "parts": [],
           "edits": [], "fail": None, "questions": [], "label": None}
    w = what(wb, sheet, ref)
    if w is None:
        return out
    fid, period, kind = w[0], w[1], w[2]
    if kind == "client":                  # a cell of the client's own file: where its figure goes
        out.update(kind=kind, label=w[3], period=period, value=cell["raw"], tab=wb.index[sheet]["client"])
        for ref_ in w[4]:
            ms, mref = ref_.rsplit("!", 1)
            m = what(wb, ms, mref)
            c = cell_at(wb, ms, mref) or {}
            out["rows"].append({"ref": ref_, "label": m[3] if m else w[3], "value": c.get("raw"),
                                "fsa_ref": wb.refs.get((m[0], m[1])) if m else None,
                                "fsa_label": ((fin.segment_labels or {}).get(m[0]) or fsa.by_id()[m[0]].label) if m else None})
        return out
    li = fsa.by_id()[fid]
    name = (fin.segment_labels or {}).get(fid) or li.label
    v = (fin.historicals if period.endswith("A") else fin.projections).get(fid, {}).get(period)
    out.update(kind=kind, fid=fid, period=period, label=name, statement=li.statement,
               projection=period.endswith("E"), fsa_ref=wb.refs.get((fid, period)),
               value=cell["raw"] if isinstance(cell["raw"], (int, float)) else None,
               edits=edits.edited(state).get((fid, period), []), fail=failing(state).get((fid, period)))
    from ppa.state import issues
    found = issues.build(state)
    hit = [i for i in found if any(c.id in i.check_ids and c.period == period and fid in (
        c.id.split(":")[1], *(("total_assets", "total_equity_and_liabilities") if c.id.startswith("bal:") else ()))
        for c in fin.checks if c.status == "fail")]
    out["issue"] = next((i for i in hit if not i.accepted), None)
    out["accepted"] = next((i.accepted for i in hit if i.accepted), None)
    about_checks = {qid for i in found for qid in i.question_ids}
    out["questions"] = [q for q in state.questions if not q.answer and q.id not in about_checks and fid in q.field_path.split(".")]
    if kind == "total":
        vals = {k: per[period].value for g in (fin.historicals, fin.projections) for k, per in g.items()
                if period in per and per[period].value is not None}
        sub = fsa.compute_subtotals(vals)
        for sign, rid in li.formula:
            r = fsa.by_id()[rid]
            out["parts"].append({"sign": sign, "label": (fin.segment_labels or {}).get(rid) or r.label, "total": r.is_subtotal,
                                 "value": sub.get(rid), "ref": wb.refs.get((rid, period)) or wb.refs.get((r.writes_to, period))})
        out["sum"] = sub.get(fid)
        return out
    rows = [r for r in fin.master_rows if r.get("fsa_id") == fid and r.get("role") == "input"]
    if kind == "line":
        key = edits.line_key(w[3])
        rows = [r for r in rows if edits.line_key(r["label"]) == key]
        out["label"], out["fsa_label"] = w[3], name
        out["adjustment"] = bool(rows and rows[0].get("adjustment"))
        out["edits"] = [e for e in out["edits"] if e.line == key or (e.line is None and (period in (rows[0].get("original") or {})
                                                                                      if rows else False))]
    master = next((s for s in wb.index if any(x[2] == "line" for x in wb.index[s]["cells"].values())), None)
    at = {(x[0], x[1], edits.line_key(x[3])): f"{master}!{c}" for c, x in wb.index[master]["cells"].items()} if master else {}
    to_client = (wb.index.get(master) or {}).get("links", {}) if master else {}
    behind = {id(r): ms for r, ms in zip(fin.master_rows, lines.decisions(state)[0])}
    for r in rows:
        if kind == "input" and (r.get("values") or {}).get(period) is None:
            continue
        m = next(iter(behind.get(id(r), [])), None)
        mine = at.get((fid, period, edits.line_key(r["label"])))
        out["rows"].append({"client": to_client.get((mine or "").rsplit("!", 1)[-1], []),
                            "label": r["label"], "heading": r.get("heading"), "value": (r.get("values") or {}).get(period),
                            "original": (r.get("original") or {}).get(period), "sources": r.get("sources") or "",
                            "adjustment": r.get("adjustment"), "m": m, "changed": period in (r.get("original") or {}),
                            "ref": mine,
                            "review": bool(m and m.confidence == "low" and m.method != "user")})
    out["confidence"] = v.confidence if v else None
    return out
