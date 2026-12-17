"""New agent results after the first build: shown as differences, applied only when the user says so.

Agents never touch the current workbook. Their model becomes the new base and every recorded edit is put back on it.
"""
from __future__ import annotations

import json
import threading
from pathlib import Path

from openpyxl.utils import get_column_letter

from openpyxl.utils.cell import coordinate_to_tuple

from ppa.excel import cells
from ppa.excel.ownership import OWNERSHIP
from ppa.state import store as deals
from ppa.workbook import changes, store, view
from ppa.workbook.session import (FSA, FSA_FIRST, MASTER, MASTER_FIRST, Case, EditRefused, adopt, forget, warm, from_json, get, is_client,
                                  is_formula)

LISTS = {"Attrition": "Customer list", "CIQ": "Peer list", "Order book details": "Order book", "Appendix 2": "Workforce"}
DIVIDER = "Client data >>"


def _side_data(folder: Path) -> dict:
    """What each written cell came from, and which inputs are still blank."""
    def cells(name):
        p = folder / name
        return (json.loads(p.read_text(encoding="utf-8")).get("cells") or []) if p.exists() else []
    return {"sources": {f"{c['sheet']}!{c['cell']}": c["sources"] for c in cells("model_inputs.json") if c.get("sources")},
            "pending": [{"sheet": c["sheet"], "cell": c["cell"]} for c in cells("pending_inputs.json")]}


def open_template(deal) -> None:
    """Start a case's workbook from GT's linked template, before any agent has finished."""
    deal_id = deal.deal.id
    with store.lock(deal_id):
        if store.exists(deal_id):
            return
        store.write(deal_id, "building.json", {"path": None, "at": store.now()})
        from ppa.excel.model import assemble
        blank = deal.model_copy(deep=True)
        blank.output_workbook = None
        wb = assemble(blank, deals.upload_dir(deal_id), include_attrition=False)
        from ppa.excel.writer import blank_master
        blank_master(wb, blank)
        store.write(deal_id, "base_inputs.json", {"sources": {}, "pending": [
            {"sheet": c["sheet"], "cell": c["cell"]} for c in wb.assemble_report.get("pending") or []]})
        wb.save(store.folder(deal_id) / "base.tmp.xlsx")
        (store.folder(deal_id) / "base.tmp.xlsx").replace(store.folder(deal_id) / "base.xlsx")
        forget(deal_id)


_early: dict[str, threading.Thread] = {}


def open_soon(deal) -> None:
    """GT's template as the case's workbook as soon as the deal is opened, in the background, so the grid is there
    before any run. The first run then fills this workbook as it would one it opened itself."""
    deal_id = deal.deal.id
    if store.exists(deal_id) or (deal_id in _early and _early[deal_id].is_alive()):
        return

    def go():
        try:
            open_template(deal)
        except Exception:              # the first run opens it again, and records why it could not
            pass
    _early[deal_id] = threading.Thread(target=go, daemon=True, name=f"open-{deal_id}")
    _early[deal_id].start()


def cells_written(deal, agent: str) -> None:
    """During the first run: one agent's cells go into the workbook that is open, and what reads them recalculates."""
    from ppa.excel import model
    writes = model.header_writes(deal) + model.agent_writes(deal, agent)
    with store.lock(deal.deal.id):
        if not store.building(deal.deal.id):
            return
        from ppa.excel.attrition_cr import model_template
        with model._holding:
            template = model.template_workbook(model_template(deal, deals.upload_dir(deal.deal.id)))
            get(deal.deal.id).take(writes, template)


def model_written(deal_id: str, relative: str, final: bool = True) -> None:
    """Called when a run has written a model. The first run's models start the workbook: it can be read while that
    run goes on, and edited once it ends. A later run's model waits to be applied."""
    path = deals.deal_dir(deal_id) / relative
    with store.lock(deal_id):
        if not store.exists(deal_id) or store.building(deal_id):
            store.write(deal_id, "building.json", {"path": relative, "at": store.now()})
            store.copy_in(path, deal_id, "base.xlsx")
            store.write(deal_id, "base_inputs.json", _side_data(path.parent))
            forget(deal_id)
            if final:
                case = Case(deal_id)
                changes.new_version(case, "", "First build", with_changes=False)
                (store.folder(deal_id) / "building.json").unlink(missing_ok=True)
                adopt(deal_id, case)
            else:
                warm(deal_id)
            return
        if not final:
            return
        store.write(deal_id, "candidate.json", {"path": relative, "at": store.now(),
                                                "version": changes.current(deal_id)["n"]})
        answering = store.read(deal_id, "answering.json") is not None
        (store.folder(deal_id) / "answering.json").unlink(missing_ok=True)
        rows = preview(deal_id)["rows"]
        if not rows or answering and not any(r["typed"] for r in rows):
            apply(deal_id, {}, "", version=False)     # nothing to decide, or only what the user just answered


def waiting(deal_id: str) -> bool:
    return store.read(deal_id, "candidate.json") is not None


def _same(a, b) -> bool:
    if isinstance(a, (int, float)) and isinstance(b, (int, float)):
        return abs(a - b) <= 1e-6 * max(1.0, abs(a), abs(b))
    return (a or None) == (b or None) if isinstance(a, (str, type(None))) and isinstance(b, (str, type(None))) else a == b


def _rows_filled(case: Case, name: str) -> int:
    return len({k[0] for k, c in case.wb[name]._cells.items() if c.value is not None and not is_formula(c.value)})


def _compare(old: Case, new: Case) -> list[dict]:
    out = []
    for name in new.wb.sheetnames:
        if name in (MASTER, DIVIDER) or is_client(name) or name not in old.wb.sheetnames:
            continue
        a, b, found = old.wb[name], new.wb[name], []
        for key in {k for ws in (a, b) for k, c in ws._cells.items() if c.value is not None}:
            x, y = (ws._cells[key].value if key in ws._cells else None for ws in (a, b))
            if is_formula(x) and is_formula(y) or name in FSA and (is_formula(x) or is_formula(y)):
                continue                              # a link to Master Data: the line itself is listed there
            va, vb = old.value(name, *key), new.value(name, *key)
            coord = f"{get_column_letter(key[1])}{key[0]}"
            if not _same(va, vb) and ((name, coord) in OWNERSHIP or not isinstance(vb, str)):
                found.append((key, coord, va, vb))
        if name in LISTS and len(found) > 8:
            out.append({"what": LISTS[name], "sheet": name, "cell": None, "typed": False,
                        "current": f"{_rows_filled(old, name)} rows", "new": f"{_rows_filled(new, name)} rows"})
            continue
        for key, coord, va, vb in sorted(found, key=lambda f: f[0]):
            cell = b.cell(*key)
            out.append({"what": changes.describe(new, cell), "sheet": name, "cell": coord, "typed": False,
                        "current": view.shown(va, cell.number_format) or "blank",
                        "new": view.shown(vb, cell.number_format) or "blank"})
    return out + _compare_master(old, new)


def _lines(case: Case) -> dict[tuple, dict]:
    if MASTER not in case.wb.sheetnames:
        return {}
    ws, out, seen = case.wb[MASTER], {}, {}
    heads = {c: str(ws.cell(MASTER_FIRST - 1, c).value) for c in range(5, ws.max_column + 1)
             if ws.cell(MASTER_FIRST - 1, c).value not in (None, "Source", "Review", "Level")}
    for r in range(MASTER_FIRST, ws.max_row + 1):
        key = tuple(case.line_key(r))
        if key[1]:
            nth = seen[key] = seen.get(key, -1) + 1
            out[(*key, nth)] = {h: (f"{get_column_letter(c)}{r}", case.value(MASTER, r, c)) for c, h in heads.items()}
    return out


def _compare_master(old: Case, new: Case) -> list[dict]:
    a, b, out = _lines(old), _lines(new), []
    for key in [*b, *(k for k in a if k not in b)]:
        for head in dict.fromkeys([*b.get(key, {}), *a.get(key, {})]):
            ca, va = a.get(key, {}).get(head, (None, None))
            cb, vb = b.get(key, {}).get(head, (None, None))
            if not _same(va, vb):
                out.append({"what": f"{key[1]}: {head}", "sheet": MASTER, "cell": cb or ca, "old_cell": ca, "typed": False,
                            "line": [*key[:3], head], "current": view.shown(va, "#,##0.0") or "blank",
                            "new": view.shown(vb, "#,##0.0") or "blank"})
    return out


def _bases(deal_id: str) -> tuple[Case, Case, Path]:
    cand = store.read(deal_id, "candidate.json")
    if not cand:
        raise EditRefused("There is nothing new to update.")
    path = deals.deal_dir(deal_id) / cand["path"]
    return Case(deal_id, records=[]), Case(deal_id, base=path, records=[]), path


def _row_label(case: Case, sheet: str, row: int, col: int) -> str | None:
    """The label of a GT row in the case, read left of where a deleted column stood."""
    try:
        r, c = cells.at(sheet, f"{get_column_letter(max(col - 1, 1))}{row}", case)
    except cells.Gone:
        return None
    return case.label_of(sheet, r, c + 1 if col > 1 else c)


def preview(deal_id: str) -> dict:
    old, new, path = _bases(deal_id)
    rows = _compare(old, new)
    now = Case(deal_id)
    typed = {}
    for op in store.effective(now.records)[0]:
        if op["type"] == "set":
            line = op.get("line")
            # a typed cell is matched by its address in GT's template: the candidate was built on that layout
            key = json.dumps([*line["row"], line["column"]]) if line else now.in_template.get(op["id"])
            if key is not None:                        # a cell in a row the analyst added has no place in GT's layout
                typed[(op["sheet"], key)] = op
    for r in rows:
        # the candidate's address is GT's; the case's own may have moved with the analyst's inserts
        r["gt_cell"] = r.get("cell")
        if r["cell"] and r["sheet"] != MASTER:
            try:
                r["cell"] = cells.shift(r["sheet"], r["cell"], now)
            except cells.Gone:
                r["gone"] = True
                held = now.held_at(r["sheet"], r["gt_cell"]) or {}
                r["current"] = held.get("value") or "blank"
                g_row, g_col = coordinate_to_tuple(r["gt_cell"])
                if (r["sheet"], "row", g_row) in now.deleted:
                    r["what"] = f"{held.get('label') or r['gt_cell']} row was deleted (it held {r['current']})"
                elif (r["sheet"], "col", g_col) in now.deleted:
                    label = held.get("label") or _row_label(now, r["sheet"], g_row, g_col)
                    r["what"] = f"{label or r['gt_cell']} column was deleted (it held {r['current']})"
                continue                               # shown, never kept or applied: there is nowhere to put it
        key = json.dumps(r["line"]) if r.get("line") else r["gt_cell"]
        op = typed.get((r["sheet"], key)) if key is not None else None      # a list's summary row has no cell
        if op:
            r["typed"], r["edit"] = True, op["id"]
            fmt = "#,##0.0" if r["sheet"] == MASTER else new.wb[r["sheet"]][r["gt_cell"]].number_format
            r["current"] = view.shown(from_json(op["value"]), "0.00%" if op.get("percent") else fmt) or "blank"
    after = Case(deal_id, base=path, records=now.records)
    before = {h["label"]: h["text"] for h in view.headline(now)}
    moves = [{"label": h["label"], "current": before.get(h["label"], ""), "new": h["text"]}
             for h in view.headline(after) if before.get(h["label"]) != h["text"]]
    return {"rows": rows, "summary": moves, "lost": sum(1 for op in after.unplaced if op["type"] == "set")}


def apply(deal_id: str, choices: dict[str, str], user: str, version: bool = True) -> dict | None:
    """`choices`: "Tab!Cell" -> "keep" or "new". A typed figure is kept unless the user chose the new one."""
    old, new, path = _bases(deal_id)
    if problem := _guard(old, new):
        raise EditRefused(problem)
    drop, keep = [], []
    for r in preview(deal_id)["rows"] if choices else []:
        if r.get("gone"):
            continue
        choice = choices.get(f"{r['sheet']}!{r['cell']}")
        if r["typed"] and choice == "new":
            drop.append(r["edit"])
        elif not r["typed"] and choice == "keep" and r["cell"]:
            keep.append(r)
    store.copy_in(path, deal_id, "base.xlsx")
    store.write(deal_id, "base_inputs.json", _side_data(path.parent))
    if drop:
        store.append(deal_id, {"type": "drop", "ids": drop, "id": "drop", "user": user, "ts": store.now()})
    forget(deal_id)
    case = Case(deal_id)
    for r in keep:
        if not r.get("old_cell", r["cell"]) or r.get("gone"):
            continue                                   # a cell whose row the analyst deleted is not written
        was = old.wb[r["sheet"]][r.get("old_cell") or r["gt_cell"]]
        try:
            case.act({"type": "set", "sheet": r["sheet"], "cell": r["cell"],
                      "value": old.value(r["sheet"], was.row, was.column)}, user)
        except EditRefused:
            continue
    (store.folder(deal_id) / "candidate.json").unlink(missing_ok=True)
    out = changes.new_version(case, user, "New client files") if version else None
    adopt(deal_id, case)
    return out


def _guard(old: Case, new: Case) -> str | None:
    """Refuse a model whose formulas are not GT's, or that breaks a link."""
    for name in old.wb.sheetnames:
        if name in (MASTER, DIVIDER) or is_client(name):
            continue
        if name not in new.wb.sheetnames:
            return f"The new workbook has no {name} tab, so it was not used."
        a, b = old.wb[name], new.wb[name]
        for key, cell in a._cells.items():
            if (not is_formula(cell.value) or (name, cell.coordinate) in OWNERSHIP
                    or (name in FSA and key[0] >= FSA_FIRST and "SUMIFS" in cell.value.upper()) or name == "Attrition"):
                continue
            other = b._cells.get(key)
            if other is None or other.value != cell.value:
                return f"A formula differs at {name} {cell.coordinate}, so the new workbook was not used."
    before = {k for k, v in old.results.values.items() if v == "#REF!"}
    broken = [k for k, v in new.results.values.items() if v == "#REF!" and k not in before]
    if broken:
        return f"A link is broken at {broken[0][0]} row {broken[0][1]}, so the new workbook was not used."
    return None
