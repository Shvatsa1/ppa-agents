"""What people changed, and the versions and downloads made from the workbook."""
from __future__ import annotations

import re
import shutil
import tempfile
from pathlib import Path

from openpyxl.packaging.custom import IntProperty, StringProperty
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils import get_column_letter

from ppa.excel import calc, look
from ppa.workbook import layout, store, view
from ppa.workbook.session import FSA, MASTER, MASTER_FIRST, Case, EditRefused, forget, is_formula, to_json

# inputs a reviewer will ask about: changing one needs a reason
JUDGEMENT = re.compile(r"premium|add-?on|attrition|growth|royalty|useful life|tax rate|renewal|cost of debt|"
                       r"discount rate|fixed cost|WACC|workforce|goodwill|productivity|risk", re.I)
CARRIED = ("base.xlsx", "base_inputs.json", "edits.jsonl", "reasons.json")


def describe(case: Case, cell) -> str:
    """A cell in words: its line and its column heading."""
    sheet, row, col = cell.parent.title, cell.row, cell.column
    ws = case.wb[sheet]
    if sheet == MASTER:
        return f"{ws.cell(row, 3).value}: {ws.cell(MASTER_FIRST - 1, col).value}"
    label = case.label_of(sheet, row, col) or cell.coordinate
    for r in range(row - 1, 0, -1):
        if (r, col) not in ws._cells:
            continue
        head = case.value(sheet, r, col)
        if sheet in FSA and isinstance(head, (int, float)) and 1990 < head < 2100:
            return f"{label}: FY{int(head) % 100:02d}"
        if isinstance(head, str) and head.strip() and not head.startswith("#"):
            return label if sheet == "Inputs_v2" or len(head) > 40 else f"{label}: {head.strip()}"
    return label


def listing(case: Case, effects: bool = True) -> list[dict]:
    out = []
    reasons = store.read(case.deal_id, "reasons.json", {}) or {}
    goodwill = _goodwill(case)
    for cell, first, op in list(case.first.values()):
        sheet = cell.parent.title
        if first == cell.value or case.wb[sheet]._cells.get((cell.row, cell.column)) is not cell:
            continue
        label = describe(case, cell)
        out.append({"id": op["id"], "label": label, "sheet": sheet, "cell": cell.coordinate,
                    "first": view._first_text(case, cell, first) or "blank",
                    "value": view.shown(case.value(sheet, cell.row, cell.column), cell.number_format) or "blank",
                    "by": op["user"], "reason": reasons.get(op["id"]) or op.get("reason", ""),
                    "needs_reason": bool(op.get("override")) or (sheet not in (MASTER, *FSA) and bool(JUDGEMENT.search(label))),
                    "restore": to_json(first) if is_formula(first) else None,
                    "effect": _effect(case, cell, first, goodwill) if effects and len(out) < 25 else ""})
    for op in store.effective(case.records)[0]:
        if op["type"] in ("fsa_line", "insert_rows", "insert_cols"):
            label = (f"Line added: {op['name']}" if op["type"] == "fsa_line" else
                     ("Column added" if op["count"] == 1 else f"{op['count']} columns added") if op["type"] == "insert_cols" else
                     "Row added" if op["count"] == 1 else f"{op['count']} rows added")
            out.append({"id": op["id"], "label": label, "sheet": op["sheet"], "cell": (f"{get_column_letter(op['before'])}1" if op["type"] == "insert_cols" else f"B{op['before']}"), "first": "",
                        "value": "", "by": op["user"], "reason": "", "needs_reason": False, "effect": ""})
    return out


def _goodwill(case: Case):
    row = next((h for h in view.headline(case) if "goodwill" in h["label"].casefold()), None)
    return row["value"] if row else None


def _effect(case: Case, cell, first, goodwill) -> str:
    """How goodwill moves because of this one edit, measured by taking it out and putting it back."""
    if goodwill is None:
        return "Not calculated"
    key, now = {(cell.parent.title, cell.row, cell.column)}, cell.value
    cell.value = first
    case._recalculate_from(key)
    without = _goodwill(case)
    cell.value = now
    case._recalculate_from(key)
    if without is None:
        return "Not calculated"
    moved = goodwill - without
    return "No effect" if abs(moved) < 0.5 else f"{moved:+,.0f}"


def set_reason(deal_id: str, edit_id: str, reason: str) -> None:
    reasons = store.read(deal_id, "reasons.json", {}) or {}
    reasons[edit_id] = reason.strip()[:500]
    store.write(deal_id, "reasons.json", reasons)


# ------------------------------------------------------------------------------------------------ files
def save_workbook(case: Case, path: Path, version: int | None, with_changes: bool = False) -> None:
    """The workbook with every result stored, so it opens complete even where Excel does not recalculate."""
    rows = listing(case) if with_changes else []
    wb = case.wb
    for ws in wb:
        if ws.max_row <= view.LONG:
            text = view.text_of(case, ws.title)
            look.fit(ws, text)
            for r, h in look.heights(ws, text, lambda c, at=ws: at.column_dimensions[get_column_letter(c)].width).items():
                ws.row_dimensions[r].height = h
    layout.on_book(case.deal_id, wb)
    sheet = _changes_sheet(wb, rows) if rows else None
    props = wb.custom_doc_props
    for name in ("Case", "Version"):
        if name in props.names:
            del props[name]
    props.append(StringProperty(name="Case", value=case.deal_id))
    props.append(IntProperty(name="Version", value=version or 0))
    wb.calculation.fullCalcOnLoad = True
    wb.calculation.iterate = True
    from ppa.workbook import confirm
    try:
        stamped = confirm.stamp(case)
    except Exception:                       # the record of confirmations must never stop a save
        stamped = None
    try:
        wb.save(path)
    finally:
        confirm.unstamp(stamped)
        if sheet is not None:
            wb.remove(sheet)
    results: dict[str, dict[str, object]] = {}
    for (name, r, c), v in case.results.values.items():
        error = isinstance(v, str) and v.startswith("#")
        results.setdefault(name, {})[f"{get_column_letter(c)}{r}"] = calc.XlError(v) if error else v
    calc._inject(path, results)


def _changes_sheet(wb, rows: list[dict]):
    ws = wb.create_sheet("Changes" if "Changes" not in wb.sheetnames else "Changes made")
    ws.append(["Input", "Tab", "Cell", "First build", "Now", "Goodwill moves by", "Reason", "By"])
    for c in ws[1]:
        c.font, c.fill = Font(bold=True, color="FFFFFF"), PatternFill("solid", fgColor="000000")
    for r in rows:
        ws.append([r["label"], r["sheet"], r["cell"], r["first"], r["value"], r["effect"], r["reason"], r["by"]])
    for letter, width in zip("ABCDEFGH", (48, 18, 9, 18, 18, 18, 50, 16)):
        ws.column_dimensions[letter].width = width
    for row in ws.iter_rows(min_row=2):
        for c in row:
            c.alignment = Alignment(vertical="top", wrap_text=True)
            if is_formula(c.value):
                c.data_type = "s"                     # typed text, never a live formula
    ws.freeze_panes = "A2"
    return ws


def versions(deal_id: str) -> list[dict]:
    return store.read(deal_id, "versions.json", []) or []


def current(deal_id: str) -> dict:
    rows = versions(deal_id)
    return rows[-1] if rows else {"n": 0, "status": "Draft", "note": "", "by": "", "created": ""}


def new_version(case: Case, by: str, note: str, status: str = "Draft", with_changes: bool = True) -> dict:
    deal_id = case.deal_id
    n = current(deal_id)["n"] + 1
    place = store.folder(deal_id) / f"v{n}"
    place.mkdir(parents=True, exist_ok=True)
    save_workbook(case, place / "model.xlsx", n, with_changes)
    for name in CARRIED:
        if (store.folder(deal_id) / name).exists():
            shutil.copyfile(store.folder(deal_id) / name, place / name)
    row = {"n": n, "created": store.now(), "by": by, "note": note, "status": status, "edits": case.count}
    store.write(deal_id, "versions.json", versions(deal_id) + [row])
    return row


def set_status(deal_id: str, status: str) -> None:
    rows = versions(deal_id)
    if rows and rows[-1]["status"] != status:
        rows[-1]["status"] = status
        store.write(deal_id, "versions.json", rows)


def edited_since(deal_id: str) -> bool:
    return len(store.log(deal_id)) != current(deal_id).get("edits", 0)


def restore(deal_id: str, n: int, by: str) -> dict:
    place = store.folder(deal_id) / f"v{int(n)}"
    if not (place / "base.xlsx").exists():
        raise EditRefused("This version is not available.")
    if edited_since(deal_id):                         # nothing typed since the last version is lost
        new_version(Case(deal_id), by, f"Before restoring v{int(n)}")
    for name in CARRIED:
        if (place / name).exists():
            store.copy_in(place / name, deal_id, name)
        else:
            (store.folder(deal_id) / name).unlink(missing_ok=True)
    forget(deal_id)
    return new_version(Case(deal_id), by, f"Restored from v{int(n)}")


def draft_file(case: Case) -> Path:
    drafts = store.folder(case.deal_id) / "drafts"
    shutil.rmtree(drafts, ignore_errors=True)
    drafts.mkdir(parents=True, exist_ok=True)
    path = Path(tempfile.mkdtemp(dir=drafts)) / "draft.xlsx"
    save_workbook(case, path, None, with_changes=True)
    return path
