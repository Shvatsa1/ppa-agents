"""The workbook of a case: sheets, edits, changes, versions and updates, as JSON for the grid."""
from __future__ import annotations

import io
import re
from urllib.parse import quote, unquote

from fastapi import APIRouter, Request, Response
from fastapi.responses import FileResponse, JSONResponse
from openpyxl import load_workbook
from openpyxl.utils.cell import range_boundaries

from ppa.excel import look
from ppa.state import store as deals
from ppa.workbook import changes, layout, store, update, view
from ppa.workbook.session import MASTER, MASTER_FIRST, Case, EditRefused, from_json, get, is_formula, keep

router = APIRouter(prefix="/deals/{deal_id}/workbook")
PERSON = "ppa_case_person"


class Busy(Exception):
    pass


def _user(request: Request) -> str:
    return unquote(request.cookies.get(PERSON) or "").strip()[:60] or "Analyst"


def _no(status: int, message: str) -> JSONResponse:
    return JSONResponse({"message": message}, status_code=status)


def _open(deal_id: str) -> Case:
    if not store.exists(deal_id):
        raise EditRefused("The workbook is not built yet.")
    return get(deal_id)


def _guarded(deal_id: str, work):
    """Run `work` with the case held, turning a refusal into a message on the screen."""
    try:
        with store.lock(deal_id):
            return work()
    except Busy as exc:
        return _no(409, str(exc))
    except EditRefused as exc:
        return _no(422, str(exc))


def _may_edit(deal_id: str, user: str) -> None:
    _first_build_over(deal_id)
    holder = store.editor(deal_id)
    if holder and holder != user:
        raise Busy(f"Being edited by {holder}.")
    if changes.current(deal_id)["status"] == "Approved":
        changes.set_status(deal_id, "Draft")          # a change after approval needs approving again
    store.take_lock(deal_id, user)


def _first_build_over(deal_id: str) -> None:
    """Agents fill the workbook during the first run; it can be edited once that run ends, however it ended."""
    from ppa.orchestrator import runner
    if not store.building(deal_id):
        return
    if not (store.read(deal_id, "building.json") or {}).get("path") and not runner.is_running(deal_id):
        return                       # GT's template only, no agent's work yet: editable, and the first run still fills it
    if runner.is_running(deal_id):
        raise Busy("Agents are still filling the workbook. You can edit it when they finish.")
    (store.folder(deal_id) / "building.json").unlink(missing_ok=True)
    if not changes.versions(deal_id):
        changes.new_version(Case(deal_id), "", "First build", with_changes=False)


def _running(deal_id: str) -> bool:
    from ppa.orchestrator import runner
    return runner.is_running(deal_id)


def _meta(deal_id: str, case: Case, user: str) -> dict:
    row = changes.current(deal_id)
    done, undone = store.effective(case.records)
    flags: dict[str, int] = {}
    for sheet, coord in view.waiting_cells(case):
        if sheet in case.wb.sheetnames:
            c, r, _, _ = range_boundaries(coord)       # a waiting input can be one cell or a range
            here = next((x for x in range(r, r + 200) if case.base_row(sheet, x) == r), r)
            if case.wb[sheet].cell(here, c).value is None:
                flags[sheet] = flags.get(sheet, 0) + 1
    holder = store.editor(deal_id)
    return {"tabs": [{"name": ws.title, "flags": flags.get(ws.title, 0),
                      "dark": bool(ws.sheet_properties.tabColor) and ws.sheet_properties.tabColor.rgb == look.BLACK,
                      "client": bool(re.match(r"C\d+ ", ws.title))} for ws in case.wb
                     if ws.sheet_state == "visible"],
            "version": row["n"], "status": row["status"], "edited": changes.edited_since(deal_id),
            "editor": holder if holder and holder != user else None, "count": case.count,
            "base": f"{(store.folder(deal_id) / 'base.xlsx').stat().st_mtime_ns // 1000}.{case.taken}",
            "changes": len(changes.listing(case, effects=False)), "can_undo": bool(done), "can_redo": bool(undone),
            "update": update.waiting(deal_id), "running": _running(deal_id),
            "filling": store.building(deal_id) and _running(deal_id), "summary": view.headline(case)}


def _after(deal_id: str, case: Case, changed, user: str) -> dict:
    """What the grid needs after an edit: the cells that moved, or `reload` when rows moved."""
    keep(deal_id)
    meta = _meta(deal_id, case, user)
    return {**meta, "reload": changed is None, "cells": {} if changed is None else view.changed_cells(case, changed)}


@router.get("")
def home(deal_id: str, request: Request):
    return _guarded(deal_id, lambda: _meta(deal_id, _open(deal_id), _user(request)))


@router.get("/inputs")
def inputs(deal_id: str):
    """Variable inputs and recreated client-data sheets, each with whether the user has confirmed it."""
    from ppa.workbook import confirm
    return _guarded(deal_id, lambda: {"items": confirm.items(_open(deal_id))})


@router.post("/inputs/confirm")
async def confirm_input(deal_id: str, request: Request):
    from ppa.workbook import confirm
    body = await request.json()
    user = _user(request)

    def work():
        case = _open(deal_id)
        try:
            confirm.confirm(case, str(body.get("key") or ""), user, undo=bool(body.get("undo")))
        except KeyError:
            raise EditRefused("This input is not in the workbook.")
        return {"items": confirm.items(case)}
    return _guarded(deal_id, work)


@router.get("/sheet/{name:path}")
def sheet(deal_id: str, name: str, full: int = 0):
    def work():
        case = _open(deal_id)
        if name not in case.wb.sheetnames:
            raise EditRefused("This sheet is not in the workbook.")
        return layout.on_view(deal_id, view.sheet(case, name, bool(full)))
    return _guarded(deal_id, work)


@router.get("/cell")
def cell(deal_id: str, sheet: str, row: int, col: int):
    def work():
        case = _open(deal_id)
        if sheet not in case.wb.sheetnames:
            raise EditRefused("This sheet is not in the workbook.")
        out = view.detail(case, sheet, row, col)
        source = out.get("source")
        if source and source.get("file"):
            name = next((f.name for f in deals.load(deal_id).files
                         if source["file"] in (f.name, f.original_name)), None)
            if name:
                page = f"?page={source['page']}" if source.get("page") else ""
                source["href"] = f"/deals/{quote(deal_id)}/docs/{quote(name)}{page}"
        return out
    return _guarded(deal_id, work)


def _do(deal_id: str, request: Request, work):
    user = _user(request)

    def inner():
        _open(deal_id)
        _may_edit(deal_id, user)
        case = _open(deal_id)
        return _after(deal_id, case, work(case, user), user)
    return _guarded(deal_id, inner)


@router.post("/edit")
async def edit(deal_id: str, request: Request):
    body = await request.json()
    return _do(deal_id, request, lambda case, user: case.act(
        {"type": "set", "sheet": str(body.get("sheet")), "cell": str(body.get("cell")), "value": body.get("value"),
         "reason": body.get("reason")}, user))


@router.post("/layout")
async def set_layout(deal_id: str, request: Request):
    body = await request.json()

    def work():
        case = _open(deal_id)
        name = str(body.get("sheet"))
        if name not in case.wb.sheetnames:
            raise EditRefused("This sheet is not in the workbook.")
        shown = view.sheet(case, name)
        layout.change(deal_id, name, body, (shown["hidden"], [c for c, w in shown["widths"].items() if w == 0]))
        return {"ok": True}
    return _guarded(deal_id, work)


@router.post("/rows")
async def add_rows(deal_id: str, request: Request):
    body = await request.json()
    kind = body.get("type") if body.get("type") in ("delete_rows", "insert_cols", "delete_cols") else "insert_rows"
    return _do(deal_id, request, lambda case, user: case.act(
        {"type": kind, "sheet": str(body.get("sheet")), "before": int(body.get("before") or 0),
         "count": int(body.get("count") or 1)}, user))


@router.post("/fsa-line")
async def fsa_line(deal_id: str, request: Request):
    body = await request.json()
    return _do(deal_id, request, lambda case, user: case.act(
        {"type": "fsa_line", "sheet": str(body.get("sheet")), "before": int(body.get("before") or 0),
         "name": body.get("name")}, user))


@router.post("/undo")
def undo(deal_id: str, request: Request):
    return _do(deal_id, request, lambda case, user: case.undo(user)[1])


@router.post("/redo")
def redo(deal_id: str, request: Request):
    return _do(deal_id, request, lambda case, user: case.redo(user)[1])


@router.get("/lines")
def lines(deal_id: str):
    """The FSA line each client line goes to, as the workbook has it now."""
    def work():
        case = _open(deal_id)
        if MASTER not in case.wb.sheetnames:
            return {"rows": [], "options": []}
        ws = case.wb[MASTER]
        return {"options": case.fsa_lines(),
                "rows": [{"row": r, "label": ws.cell(r, 3).value, "statement": ws.cell(r, 2).value,
                          "fsa": ws.cell(r, 5).value} for r in range(MASTER_FIRST, ws.max_row + 1) if ws.cell(r, 3).value]}
    return _guarded(deal_id, work)


@router.post("/map")
async def map_line(deal_id: str, request: Request):
    """Change the FSA line of a client line: Master Data changes and the model recalculates. No agent runs."""
    from ppa.excel.writer import fsa_keys
    body = await request.json()
    mid, target = str(body.get("id")), str(body.get("fsa_id") or "")
    names = fsa_keys()

    def work(case, user):
        item = next((m for m in deals.load(deal_id).mapping_log if m.id == mid), None)
        if item is None or MASTER not in case.wb.sheetnames:
            raise EditRefused("This line is not in the workbook.")
        if target in names or target in ("", "unmapped", "ignore"):
            line = names.get(target)
        else:
            raise EditRefused("Choose a line that is not a total.")
        ws = case.wb[MASTER]
        same = [r for r in range(MASTER_FIRST, ws.max_row + 1) if ws.cell(r, 3).value == item.source_label]
        was = names.get(item.fsa_id or "")
        hit = [r for r in same if ws.cell(r, 5).value == was] or same
        if not hit:
            raise EditRefused("This line is not in the workbook.")
        changed: set = set()
        for r in hit:
            changed |= case.act({"type": "set", "sheet": MASTER, "cell": f"E{r}", "value": line}, user) or set()
        with deals.edit(deal_id) as saved:
            m = next(x for x in saved.mapping_log if x.id == mid)
            m.fsa_id = target or None
            m.method, m.confidence, m.status = "user", "high", "overridden"
        return changed
    return _do(deal_id, request, work)


# ------------------------------------------------------------------------------------------------ changes and versions
@router.get("/changes")
def list_changes(deal_id: str):
    return _guarded(deal_id, lambda: {"changes": changes.listing(_open(deal_id))})


@router.post("/reason")
async def reason(deal_id: str, request: Request):
    body = await request.json()

    def work():
        changes.set_reason(deal_id, str(body.get("id")), str(body.get("reason") or ""))
        return {"ok": True}
    return _guarded(deal_id, work)


def _need_reasons(case: Case) -> None:
    missing = [c["label"] for c in changes.listing(case, effects=False) if c["needs_reason"] and not c["reason"]]
    if missing:
        raise EditRefused(f"Add a reason for {missing[0]}.")


@router.get("/versions")
def versions(deal_id: str):
    return {"versions": list(reversed(changes.versions(deal_id)))}


@router.post("/version/{action}")
async def version(deal_id: str, action: str, request: Request):
    raw = await request.body()
    body = await request.json() if raw else {}
    user = _user(request)

    def work():
        case = _open(deal_id)
        if action == "restore":
            _may_edit(deal_id, user)
            row = changes.restore(deal_id, int(body.get("n") or 0), user)
            return {"version": row["n"], "status": row["status"]}
        if action == "send":
            _need_reasons(case)
            if changes.edited_since(deal_id):
                changes.new_version(case, user, str(body.get("note") or "")[:200] or "Edits", "In review")
            changes.set_status(deal_id, "In review")
            store.release_lock(deal_id)               # the reviewer can edit straight away
        elif action == "approve":
            _need_reasons(case)
            if changes.edited_since(deal_id):
                changes.new_version(case, user, "Edits in review", "Approved")
            changes.set_status(deal_id, "Approved")
        elif action == "return":
            changes.set_status(deal_id, "Changes requested")
            store.release_lock(deal_id)
        else:
            raise EditRefused("This action is not available.")
        row = changes.current(deal_id)
        return {"version": row["n"], "status": row["status"]}
    return _guarded(deal_id, work)


@router.get("/download")
def download(deal_id: str, request: Request, draft: int = 0):
    user = _user(request)

    def work():
        case = _open(deal_id)
        name = re.sub(r"[^\w\- ]+", "", deals.load(deal_id).deal.name).strip() or "Valuation"
        if draft:
            return changes.draft_file(case), f"{name} - draft.xlsx"
        _need_reasons(case)
        if changes.edited_since(deal_id):
            changes.new_version(case, user, "Edits")
        n = changes.current(deal_id)["n"]
        return store.folder(deal_id) / f"v{n}" / "model.xlsx", f"{name} - v{n}.xlsx"
    got = _guarded(deal_id, work)
    if isinstance(got, Response):
        return got
    return FileResponse(got[0], filename=got[1],
                        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")


# ------------------------------------------------------------------------------------------------ new files
@router.get("/update")
def see_update(deal_id: str):
    def work():
        _open(deal_id)
        return update.preview(deal_id)
    return _guarded(deal_id, work)


@router.post("/update")
async def take_update(deal_id: str, request: Request):
    body = await request.json()
    user = _user(request)

    def work():
        _may_edit(deal_id, user)
        row = update.apply(deal_id, body.get("choices") or {}, user)
        return {"version": row["n"], "status": row["status"]}
    return _guarded(deal_id, work)


@router.post("/upload")
async def upload(deal_id: str, request: Request):
    """Inputs typed in a downloaded copy. Only input cells are read; formulas stay GT's."""
    raw = await request.body()
    user = _user(request)

    def work():
        case = _open(deal_id)
        try:
            other = load_workbook(io.BytesIO(raw))
        except Exception as exc:
            raise EditRefused("This file could not be opened.") from exc
        props = other.custom_doc_props
        if "Case" not in props.names or props["Case"].value != deal_id:
            raise EditRefused("This file was not downloaded from this case.")
        if props["Version"].value not in (0, changes.current(deal_id)["n"]) or changes.edited_since(deal_id):
            raise EditRefused("The workbook has changed since this file was downloaded.")
        _may_edit(deal_id, user)
        found = []
        for ws in case.wb:
            if ws.title not in other.sheetnames:
                continue
            theirs = other[ws.title]
            for key, c in theirs._cells.items():
                mine = ws._cells.get(key)
                was = mine.value if mine is not None else None
                if c.value != was and not is_formula(c.value) and case.is_input(ws.title, *key):
                    found.append((ws.title, c.coordinate, c.value))
        changed: set | None = set()
        for name, coord, value in found:
            got = case.act({"type": "set", "sheet": name, "cell": coord, "value": from_json(value)}, user)
            changed |= got or set()
        return {**_after(deal_id, case, changed, user), "taken": len(found)}
    return _guarded(deal_id, work)


# ------------------------------------------------------------------------------------------------ one editor at a time
@router.post("/lock")
def lock(deal_id: str, request: Request):
    user = _user(request)

    def work():
        holder = store.editor(deal_id)
        if holder and holder != user:
            raise Busy(f"Being edited by {holder}.")
        store.take_lock(deal_id, user)
        return {"user": user}
    return _guarded(deal_id, work)


@router.delete("/lock")
def unlock(deal_id: str, request: Request):
    def work():
        if store.editor(deal_id) == _user(request):
            store.release_lock(deal_id)
        return {"ok": True}
    return _guarded(deal_id, work)
