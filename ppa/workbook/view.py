"""A sheet as the screen draws it: results, formats and what each cell is."""
from __future__ import annotations

import colorsys
import re
from datetime import date, datetime
from xml.etree import ElementTree

from openpyxl.formula.tokenizer import Token, Tokenizer
from openpyxl.styles.colors import COLOR_INDEX
from openpyxl.styles.numbers import is_date_format
from openpyxl.utils import get_column_letter
from openpyxl.utils.cell import range_boundaries
from openpyxl.utils.datetime import from_excel, to_excel

from ppa.excel import look
from ppa.workbook import rows
from ppa.excel import cells
from ppa.workbook.session import IRR, MASTER, MASTER_FIRST, Case, is_client, is_formula

LONG = 700                # sheets longer than this show only the rows the model reads, with the rest hidden
AROUND = 12
BORDERS = {"thin": 1, "hair": 2, "dotted": 3, "dashed": 4, "dashDot": 5, "dashDotDot": 6, "double": 7, "medium": 8,
           "mediumDashed": 9, "mediumDashDot": 10, "mediumDashDotDot": 11, "slantDashDot": 12, "thick": 13}
ALIGN = {"left": 1, "center": 2, "centerContinuous": 2, "right": 3}


# ------------------------------------------------------------------------------------------------ figures as text
def shown(value, number_format: str = "General") -> str:
    """Close to what Excel prints, for the places outside the grid."""
    if value is None:
        return ""
    if isinstance(value, bool):
        return "TRUE" if value else "FALSE"
    fmt = number_format or "General"
    if value == 0 and fmt.count(";") >= 2 and not fmt.split(";")[2].strip():
        return ""                                     # the format leaves nothing blank
    if isinstance(value, (datetime, date)):
        return value.strftime("%d-%b-%Y")
    if isinstance(value, str):
        return value
    if is_date_format(fmt) and 0 < value < 200000:
        return from_excel(value).strftime("%d-%b-%Y")
    if "%" in fmt:
        places = len(m.group(1)) if (m := re.search(r"\.(0+)", fmt)) else 0
        return f"{value * 100:,.{places}f}%"
    if fmt == "General":
        return f"{round(value, 4):,}" if abs(value) >= 1e-3 or not value else f"{value:.4g}"
    places = len(m.group(1)) if (m := re.search(r"0\.(0+)", fmt.split(";")[0])) else 0
    text = f"{abs(value):,.{places}f}"
    if "," not in fmt:
        text = text.replace(",", "")
    if value < 0 and float(text.replace(",", "")) != 0:
        text = f"({text})" if "(" in fmt else f"-{text}"
    prefix = re.match(r'"([^"]*)"', fmt)
    return (prefix.group(1) + " " if prefix else "") + text


# ------------------------------------------------------------------------------------------------ colours and styles
def _theme(wb) -> list[str]:
    if getattr(wb, "_theme_colours", None) is None:
        found = []
        try:
            root = ElementTree.fromstring(wb.loaded_theme)
            scheme = next(e for e in root.iter() if e.tag.endswith("}clrScheme"))
            found = [next(iter(c)).get("lastClr") or next(iter(c)).get("val") for c in scheme]
            found[0:4] = [found[1], found[0], found[3], found[2]]       # Excel counts light before dark
        except Exception:
            pass
        wb._theme_colours = found
    return wb._theme_colours


def _colour(wb, colour) -> str | None:
    if colour is None:
        return None
    kind, base = colour.type, None
    if kind == "rgb" and isinstance(colour.rgb, str):
        base = colour.rgb[-6:]                          # "00000000" is black: Excel ignores the first two digits
    elif kind == "theme":
        theme = _theme(wb)
        base = theme[colour.theme] if colour.theme < len(theme) else None
    elif kind == "indexed" and colour.indexed < len(COLOR_INDEX):
        base = COLOR_INDEX[colour.indexed][-6:]
    if not base:
        return None
    if tint := float(colour.tint or 0):
        h, l, s = colorsys.rgb_to_hls(*(int(base[i:i + 2], 16) / 255 for i in (0, 2, 4)))
        l = l * (1 + tint) if tint < 0 else l * (1 - tint) + tint
        base = "".join(f"{round(x * 255):02X}" for x in colorsys.hls_to_rgb(h, max(0, min(1, l)), s))
    return "#" + base


def _style(wb, cell) -> dict:
    font, fill, border, align = cell.font, cell.fill, cell.border, cell.alignment
    out: dict = {"ff": font.name or "Calibri", "fs": font.sz or 11}
    if font.b:
        out["bl"] = 1
    if font.i:
        out["it"] = 1
    if font.u:
        out["ul"] = {"s": 1}
    if colour := _colour(wb, font.color):
        out["cl"] = {"rgb": colour}
    if fill.fill_type == "solid" and (colour := _colour(wb, fill.fgColor)):
        out["bg"] = {"rgb": colour}
    edges = {}
    for key, side in (("t", border.top), ("b", border.bottom), ("l", border.left), ("r", border.right)):
        if side is not None and side.style:
            edges[key] = {"s": BORDERS.get(side.style, 1), "cl": {"rgb": _colour(wb, side.color) or "#000000"}}
    if edges:
        out["bd"] = edges
    if align.horizontal in ALIGN:
        out["ht"] = ALIGN[align.horizontal]
    out["vt"] = {"top": 1, "center": 2}.get(align.vertical, 3)
    if align.wrap_text:
        out["tb"] = 3
    if cell.number_format and cell.number_format != "General":
        out["n"] = {"pattern": ("[$-409]" if "mmm" in cell.number_format else "") + cell.number_format}
    return out


# ------------------------------------------------------------------------------------------------ formulas
def references(text: str, sheet: str) -> list[tuple[str, str]]:
    out = []
    for t in Tokenizer(text).items:
        if t.type == Token.OPERAND and t.subtype == Token.RANGE:
            prefix, bang, addr = t.value.rpartition("!")
            out.append((rows.sheet_of(prefix) if bang else sheet, addr.replace("$", "")))
    return out


def first_precedent(case: Case, sheet: str, text: str) -> list | None:
    """Where Ctrl+[ goes. A total of matching lines goes to the first line that matches, not to the whole column."""
    names = {n.casefold(): n for n in case.wb.sheetnames}
    refs = [(names[s.casefold()], a) for s, a in references(text, sheet) if s.casefold() in names]
    if not refs:
        return None
    literal = [t.value[1:-1].replace('""', '"') for t in Tokenizer(text).items
               if t.type == Token.OPERAND and t.subtype == Token.TEXT]
    if re.match(r"=SUMIFS?\(", text, re.I) and len(refs) >= 2 and literal:
        (target, summed), (_, lookup) = refs[0], refs[1]
        c1, r1, _, r2 = range_boundaries(lookup)
        col = range_boundaries(summed)[0]
        ws = case.wb[target]
        fallback = None
        for r in range(r1, min(r2, ws.max_row) + 1):
            if str(ws.cell(r, c1).value or "").casefold() == literal[0].casefold():
                if ws.cell(r, col).value is not None:
                    return [target, f"{get_column_letter(col)}{r}"]
                fallback = fallback or [target, f"{get_column_letter(c1)}{r}"]
        if fallback:
            return fallback
    s, a = refs[0]
    return [s, a.split(":")[0]]


# ------------------------------------------------------------------------------------------------ one sheet
def _rows_shown(case: Case, ws) -> tuple[int, set[int]]:
    last = max((r for (r, _), c in ws._cells.items() if c.value is not None), default=1)
    if last <= LONG:
        return last, set()
    near = {r for (sheet, r, _) in case.read_by if sheet == ws.title and r <= last}
    if len(near) > LONG:                              # a whole column is read: show the start only
        near = set(range(1, LONG))
    near |= set(range(1, 16)) | {c.row for c, _, _ in case.first.values() if c.parent is ws}
    keep = set()
    for r in near:
        keep.update(range(max(1, r - AROUND), min(last, r + AROUND) + 1))
    return last, set(range(1, last + 1)) - keep


def _first_text(case: Case, cell, value) -> str:
    if is_formula(value):
        try:
            value = case._engine().formula(cell.parent.title, value)
        except Exception:
            return ""
    return shown(value, cell.number_format)


def text_of(case: Case, sheet: str):
    """What each cell of a sheet shows, for fitting its column."""
    return lambda cell: shown(case.value(sheet, cell.row, cell.column), cell.number_format)


def cell_record(case: Case, sheet: str, row: int, col: int, waiting: set, no_irr: set) -> dict:
    """v value · f formula · k kind · ch changed by a person · att waiting for a figure · nc needs an IRR first."""
    cell = case.wb[sheet]._cells.get((row, col))
    raw = cell.value if cell is not None else None
    value = case.value(sheet, row, col)
    rec: dict = {"v": to_excel(value) if isinstance(value, (datetime, date)) else value}
    if is_formula(raw):
        rec["f"], rec["k"] = raw, "formula"
    if (sheet, row, col) in no_irr:
        rec["v"], rec["nc"] = "Not calculated", 1
    if case.is_input(sheet, row, col):
        rec["k"] = "input"
        if raw is None and (sheet, f"{get_column_letter(col)}{case.base_row(sheet, row)}") in waiting:
            rec["att"] = 1
    first = case.first.get(id(cell)) if cell is not None else None
    if (first is not None and first[1] != raw) or (raw is not None and (row in case.added.get(sheet, ()) or col in case.added_cols.get(sheet, ()))):
        rec["ch"] = 1
    return rec


def irr_waiting(case: Case) -> set[tuple]:
    """Cells that mean nothing until an IRR is typed."""
    if IRR[0] not in case.wb.sheetnames:
        return set()
    try:
        sheet, row, col = case.at("dcf.irr")
    except cells.Gone:
        return set()
    return set() if case.wb[sheet].cell(row, col).value is not None else case.dependents({(sheet, row, col)})


def waiting_cells(case: Case) -> set[tuple[str, str]]:
    """Inputs still waiting for a figure, where they are in this case (the list holds GT's addresses)."""
    out = set()
    for p in case.inputs.get("pending", []):
        try:
            out.add((p["sheet"], cells.shift(p["sheet"], p["cell"], case)))
        except cells.Gone:
            continue
    return out


def sheet(case: Case, name: str, full: bool = False) -> dict:
    ws = case.wb[name]
    last, hidden = _rows_shown(case, ws)
    if full:
        hidden = set()
    last_col = min(max((c for (_, c), x in ws._cells.items() if x.value is not None), default=1) + 2, 200)
    waiting, no_irr = waiting_cells(case), irr_waiting(case)
    styles: list[dict] = []
    known: dict = {}
    cells: dict[str, dict] = {}
    for (r, c), cell in list(ws._cells.items()):
        if r > last + 5 or c > last_col or r in hidden or (cell.value is None and not cell.has_style):
            continue
        key = tuple(cell._style) if cell.has_style else ()
        if key not in known:
            known[key] = len(styles)
            styles.append(_style(case.wb, cell))
        rec = cell_record(case, name, r, c, waiting, no_irr)
        rec["s"] = known[key]
        cells.setdefault(str(r), {})[str(c)] = {k: v for k, v in rec.items() if v is not None}
    for s, coord in waiting:                          # blank inputs with no format of their own
        if s == name:
            c, r, _, _ = range_boundaries(coord)
            here = next((x for x in range(r, r + 200) if case.base_row(name, x) == r), None)
            if here and str(c) not in cells.get(str(here), {}) and here not in hidden:
                rec = cell_record(case, name, here, c, waiting, no_irr)
                if rec.get("att"):
                    cells.setdefault(str(here), {})[str(c)] = {k: v for k, v in rec.items() if v is not None}
    widths = {}
    for dim in ws.column_dimensions.values():
        for c in range(dim.min or 0, min(dim.max or 0, last_col) + 1):
            widths[c] = 0 if dim.hidden else round((dim.width or 8.43) * 7 + 5)
    if last <= LONG:                                  # every figure in full; long client sheets keep their own widths
        text = text_of(case, name)
        need = look.widths(ws, text, last + 5)
        widths.update({c: round(w * 7 + 5) for c, w in need.items() if widths.get(c) != 0})
    heights = {r: round(d.height * 4 / 3) for r, d in ws.row_dimensions.items() if d.height and r <= last + 5}
    if last <= LONG:
        heights.update({r: round(h * 4 / 3) for r, h in look.heights(ws, text, lambda c: need.get(c, 8.43)).items()})
    closed = {r for r, d in ws.row_dimensions.items() if d.hidden and r <= last}
    freeze = range_boundaries(ws.freeze_panes) if ws.freeze_panes else None
    base_width = ws.sheet_format.defaultColWidth or 8.43
    return {"name": name, "rows": last + 5, "cols": last_col, "cells": cells, "styles": styles, "widths": widths,
            "default_width": round(base_width * 7 + 5), "heights": heights,
            "hidden": sorted(hidden | closed), "shortened": bool(hidden),
            "merges": [[m.min_row, m.min_col, m.max_row, m.max_col] for m in ws.merged_cells.ranges
                       if m.min_col <= last_col],
            "freeze": [freeze[1] - 1, freeze[0] - 1] if freeze else None,
            "gridlines": ws.sheet_view.showGridLines is not False, "client": is_client(name),
            "rows_allowed": case.rows_allowed(name), "added": sorted(case.added.get(name, ())),
            "added_cols": sorted(case.added_cols.get(name, ())), "count": case.count}


def changed_cells(case: Case, keys) -> dict[str, dict]:
    """The same records for cells that changed, by sheet."""
    waiting, no_irr = waiting_cells(case), irr_waiting(case)
    out: dict[str, dict] = {}
    for name, r, c in keys:
        out.setdefault(name, {}).setdefault(str(r), {})[str(c)] = cell_record(case, name, r, c, waiting, no_irr)
    return out


def detail(case: Case, name: str, row: int, col: int) -> dict:
    """What the strip above the grid says about one cell."""
    ws = case.wb[name]
    cell = ws._cells.get((row, col))
    coord = f"{get_column_letter(col)}{row}"
    raw = cell.value if cell is not None else None
    fmt = cell.number_format if cell is not None else "General"
    out = {"cell": coord, "formula": raw if is_formula(raw) else None, "text": shown(case.value(name, row, col), fmt),
           "input": case.is_input(name, row, col)}
    out["override"] = (case.may_override(name, row, col) and row not in case.added.get(name, ())
                       and col not in case.added_cols.get(name, ()))
    if is_formula(raw):
        out["goto"] = first_precedent(case, name, raw)
    if name == MASTER and row >= MASTER_FIRST:
        head = {str(ws.cell(MASTER_FIRST - 1, c).value): c for c in range(1, ws.max_column + 1)}
        text = str(ws.cell(row, head["Source"]).value or "") if "Source" in head else ""
        if text:
            page = re.search(r"\bp\.(\d+)", text)
            out["source"] = {"text": text, "page": int(page.group(1)) if page else None,
                             "file": re.split(r" p\.\d+|;| › ", text)[0].strip()}
        if col == 5 and out["input"]:
            out["options"] = case.fsa_lines()
    elif is_formula(raw) and (fed := _master_rows_fed(case, str(raw))):
        out["source"] = {"text": "Master Data " + _row_list(fed), "sheet": MASTER, "cell": f"A{fed[0]}"}
    elif is_client(name) and (where := _client_place(case, name, row)):
        out["source"] = where
    else:
        at = cells.unshift(name, f"{get_column_letter(col)}{row}", case)       # sources are kept at GT's address
        for rec in case.inputs.get("sources", {}).get(f"{name}!{at}", [])[:1] if at else []:
            parts = (rec.get("file"), rec.get("sheet"), rec.get("cell"), f"p.{rec['page']}" if rec.get("page") else None)
            out["source"] = {"text": " · ".join(str(x) for x in parts if x), "page": rec.get("page"), "file": rec.get("file")}
    first = case.first.get(id(cell)) if cell is not None else None
    if first is not None and first[1] != raw:
        out["first"] = _first_text(case, cell, first[1]) or "blank"
    return out


_SUMIFS_KEY = re.compile(r"SUMIFS\('?" + re.escape(MASTER) + r"'?!\$?([A-Z]+)\$?\d+:\$?[A-Z]+\$?\d+,'?" + re.escape(MASTER)
                         + r"'?!\$?E\$?\d+:\$?E\$?\d+,\"([^\"]*)\"", re.I)


def _master_rows_fed(case: Case, formula: str) -> list[int]:
    """The Master Data rows an FSA cell adds up: same FSA line, not a face total kept for checking."""
    if MASTER not in case.wb.sheetnames:
        return []
    keys = {k.lower() for _, k in _SUMIFS_KEY.findall(formula)}
    if not keys:
        return []
    ws = case.wb[MASTER]
    head = {str(ws.cell(MASTER_FIRST - 1, c).value): c for c in range(1, ws.max_column + 1)}
    level = head.get("Level")
    return [r for r in range(MASTER_FIRST, ws.max_row + 1)
            if str(ws.cell(r, 5).value or "").strip().lower() in keys
            and not (level and str(ws.cell(r, level).value or "") == "Face total")]


def _row_list(rows_: list[int]) -> str:
    if len(rows_) == 1:
        return f"row {rows_[0]}"
    shown = ", ".join(str(r) for r in rows_[:8])
    return f"rows {shown}" + (f" and {len(rows_) - 8} more" if len(rows_) > 8 else "")


def _client_place(case: Case, name: str, row: int) -> dict | None:
    """A client tab's cell: the file it came from and, for a PDF, the page."""
    index = next((s for s in case.wb.sheetnames if s.startswith("Client Files")), None)
    if index is None:
        return None
    ws = case.wb[index]
    found = next(((ws.cell(r, 2).value, ws.cell(r, 3).value) for r in range(6, ws.max_row + 1)
                  if str(ws.cell(r, 1).value or "") == name), None)
    if not found or not found[0]:
        return None
    file, places = str(found[0]), str(found[1] or "")
    tab = case.wb[name]
    page = tab.cell(row, 1).value if str(tab.cell(4, 1).value or "") == "Page" else None
    if isinstance(page, (int, float)) and not isinstance(page, bool):
        return {"text": f"{file} · page {int(page)}", "file": file, "page": int(page)}
    return {"text": f"{file} · {places}" if places and not places.startswith("page") else file, "file": file, "page": None}


def headline(case: Case) -> list[dict]:
    """Summary's figures with a name, for showing what an update moves."""
    if "Summary" not in case.wb.sheetnames:
        return []
    ws, out = case.wb["Summary"], []
    for r in range(1, ws.max_row + 1):
        label = ws.cell(r, 2).value
        if isinstance(label, str) and is_formula(ws.cell(r, 5).value):
            value = case.value("Summary", r, 5)
            good = isinstance(value, (int, float))
            out.append({"label": label.strip(), "value": value if good else None, "cell": f"E{r}",
                        "text": shown(value, "#,##0") if good else "Not calculated"})
    return out
