"""What the user confirms once in the workbook: variable inputs, and the client data an agent copied in.

A variable input is a typed figure the user may change that nothing in the workbook feeds: a single input cell of
GT's template (ppa.excel.ownership, outside the variable tables), such as the risk-free rate or the share of
selling and marketing expenses not needed for existing customers. It is *documented* when it has a source behind
it (an agent read it from a document or a market source) and *heuristic* otherwise (a rule of thumb).

Client data an agent recreates as a sheet (customer revenue on Attrition, the order book, the peer table, the
client's own tabs) is not a variable input: the user confirms each such sheet once, as a whole.

Not listed: Master Data (confirmed where it is entered), the FSA sheets (they read Master Data by formula), the
deal header, and every formula.

A confirmation holds while the value it confirmed is unchanged: a re-run that changes the cell clears it. A value
the user typed counts as confirmed. Kept in confirmed.json beside the case's other workbook files. Coordinates
are the template's: a row inserted above an input on the same sheet is not followed (inputs sit on sheets where
rows are not inserted).
"""
from __future__ import annotations

import hashlib

from openpyxl.utils import coordinate_to_tuple, get_column_letter

from ppa.excel import cells
from ppa.excel.ownership import OWNERSHIP, VARIABLE
from ppa.workbook import store
from ppa.workbook.session import FSA, MASTER, Case, is_client

DATA_SHEETS = ("Attrition", "Order book details", "CIQ")
DOCUMENTED_OWNERS = {"wacc"}                       # market sources: government bond yields, ERP, CRP, size premium
SKIP_OWNERS = {"deal", "data_entry"}


def _label(ws, row: int, col: int) -> str:
    for c in range(col - 1, 0, -1):
        v = ws.cell(row, c).value
        if isinstance(v, str) and v.strip() and not v.startswith("="):
            return v.strip()
    for r in range(row - 1, max(row - 6, 0), -1):
        v = ws.cell(r, col).value
        if isinstance(v, str) and v.strip() and not v.startswith("="):
            return v.strip()
    return ""


def _shown(v) -> object:
    if isinstance(v, float):
        return round(v, 6)
    return v if isinstance(v, (int, str, bool)) or v is None else str(v)


def _sheet_hash(ws) -> str:
    h = hashlib.sha1()
    for (r, c), cell in sorted(ws._cells.items()):
        if cell.value is not None:
            h.update(f"{r},{c}={cell.value!r};".encode())
    return h.hexdigest()


def _typed(case: Case) -> set[str]:
    """Cells typed by a person, at their address in GT's template (the list below is keyed that way)."""
    done, _ = store.effective(case.records)
    return {f"{op.get('sheet')}!{case.in_template.get(op['id'], op.get('cell'))}" for op in done
            if op.get("type") == "set" and op.get("cell") and case.in_template.get(op["id"], op.get("cell"))}


def items(case: Case) -> list[dict]:
    deal_id = case.deal_id
    kept = store.read(deal_id, "confirmed.json", {}) or {}
    sources = ((store.read(deal_id, "base_inputs.json", {}) or {}).get("sources")) or {}
    typed = _typed(case)
    out: list[dict] = []
    names = set(case.wb.sheetnames)
    for (sheet, cell), owner in sorted(OWNERSHIP.items(), key=lambda kv: (kv[0][0], coordinate_to_tuple(kv[0][1]))):
        if (sheet, cell) in VARIABLE or owner in SKIP_OWNERS or sheet not in names or sheet in FSA or sheet == MASTER:
            continue
        ws = case.wb[sheet]
        try:
            row, col = cells.at(sheet, cell, case)       # GT's address, moved by the analyst's inserts
        except cells.Gone:
            continue
        here = ws._cells.get((row, col))
        value = here.value if here is not None else None
        if isinstance(value, str) and value.startswith("="):
            continue
        key = f"{sheet}!{cell}"
        src = sources.get(key) or []
        documented = bool(src) or owner in DOCUMENTED_OWNERS
        held = kept.get(key)
        mine = key in typed
        out.append({"key": key, "sheet": sheet, "cell": f"{get_column_letter(col)}{row}", "label": _label(ws, row, col) or key, "value": _shown(value),
                    "kind": "documented" if documented else "heuristic", "agent": owner,
                    "source": [{"file": s.get("file"), "page": s.get("page"), "quote": s.get("quote")} for s in src[:2]
                               if isinstance(s, dict)],
                    "confirmed": mine or bool(held and held.get("v") == repr(_shown(value))),
                    "by": "typed" if mine else (held or {}).get("user"), "at": (held or {}).get("at")})
    for ws in case.wb:
        if ws.sheet_state != "visible" or not (ws.title in DATA_SHEETS or is_client(ws.title)):
            continue
        key = f"{ws.title}!*"
        held = kept.get(key)
        out.append({"key": key, "sheet": ws.title, "cell": None, "label": ws.title, "value": None, "kind": "data",
                    "agent": None, "source": [],
                    "confirmed": bool(held and held.get("v") == _sheet_hash(ws)),
                    "by": (held or {}).get("user"), "at": (held or {}).get("at")})
    return out


def confirm(case: Case, key: str, user: str, undo: bool = False) -> None:
    kept = store.read(case.deal_id, "confirmed.json", {}) or {}
    if undo:
        kept.pop(key, None)
    else:
        sheet, _, cell = key.partition("!")
        if sheet not in case.wb.sheetnames:
            raise KeyError(key)
        ws = case.wb[sheet]
        if cell == "*":
            v = _sheet_hash(ws)
        else:
            here = ws._cells.get(cells.at(sheet, cell, case))      # the key holds GT's address
            v = repr(_shown(here.value if here is not None else None))
        kept[key] = {"v": v, "user": user, "at": store.now()}
    store.write(case.deal_id, "confirmed.json", kept)


def stamp(case: Case):
    """Add a sheet listing the variable inputs confirmed on screen, with who confirmed each and when. Returns the
    sheet, so the caller removes it after saving: the record belongs to the saved file, not to the case. GT's own
    sheets are not written to, and an input nobody confirmed is not listed (the screen shows those)."""
    from openpyxl.styles import Alignment, Font, PatternFill

    from ppa.workbook.changes import describe
    rows = [i for i in items(case) if i["kind"] != "data" and i["confirmed"]]
    if not rows:
        return None
    wb = case.wb
    ws = wb.create_sheet(next(n for n in ("Confirmed inputs", "Confirmed inputs (2)", "Confirmed inputs (3)")
                              if n not in wb.sheetnames))
    ws.append(["Input", "Tab", "Cell", "Value", "Basis", "Confirmed by", "On"])
    for c in ws[1]:
        c.font, c.fill = Font(bold=True, color="FFFFFF"), PatternFill("solid", fgColor="000000")
    for i in rows:
        src = case.wb[i["sheet"]][i["cell"]]
        value = i["value"]
        ws.append([describe(case, src), i["sheet"], i["cell"],
                   str(value) if isinstance(value, bool) else value,
                   "Documented" if i["kind"] == "documented" else "Rule of thumb",
                   "Typed" if i["by"] == "typed" else (i["by"] or ""), (i["at"] or "")[:10]])
    for letter, width in zip("ABCDEFG", (48, 18, 9, 16, 16, 18, 12)):
        ws.column_dimensions[letter].width = width
    for row in ws.iter_rows(min_row=2):
        for c in row:
            c.alignment = Alignment(vertical="top", wrap_text=True)
            if isinstance(c.value, str) and c.value.startswith("="):
                c.data_type = "s"                     # typed text, never a live formula
    ws.freeze_panes = "A2"
    return ws


def unstamp(sheet) -> None:
    if sheet is not None:
        sheet.parent.remove(sheet)
