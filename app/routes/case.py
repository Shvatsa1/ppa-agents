"""Compact case screens for the current deal state and workbook interface."""
from __future__ import annotations

import json

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse

from app.web import asset, fsa_option_labels, templates
from app.case_view import attention_view, status_label, match_label
from ppa.state import store
from ppa.state.models import RunEvent

router = APIRouter()


def _state(deal_id: str):
    try:
        return store.load(deal_id)
    except (FileNotFoundError, ValueError):
        raise HTTPException(404, "Case not found")


@router.get("/deals/{deal_id}", response_class=HTMLResponse)
def case_page(request: Request, deal_id: str, view: str = "", agent: str = "data_entry"):
    state = _state(deal_id)
    wb = store.deal_dir(deal_id) / "workbook"
    built = (wb / "base.xlsx").is_file()
    running = any(a.status in ("running", "queued") for a in state.agents.values())
    mode = view if view in {"files", "agents", "workbook"} else ("workbook" if built else "build" if running else "files")
    from app.web import agent_board
    from app.results import results_view
    board = agent_board(state)
    agent_rows = [{**row, "href": f"/deals/{deal_id}?view=agents&agent={row['name']}",
                   "selected": row["name"] == agent, "count": row["open_questions"] or status_label(row["status"])}
                  for row in board]
    selected_questions = [q for q in state.questions if not q.answer and q.agent == agent]
    result_rows = results_view(state, board)
    selected_result = next((r for r in result_rows if r["name"] == agent), None)
    action_file = store.deal_dir(deal_id) / "screen_decisions.json"
    try:
        decisions = json.loads(action_file.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        decisions = {}
    mapping_options = fsa_option_labels(state)
    mapping_options["unmapped"] = "Not used"
    mapping_options["ignore"] = "Not used"
    return templates.TemplateResponse(request, "case.html", {
        "deal": state.deal, "state": state, "mode": mode, "built": built,
        "running": running, "agents": agent_rows, "selected_agent": agent,
        "selected_questions": selected_questions, "show_mapping": agent == "data_entry",
        "files": state.files, "no_headcount": not any(f.role == "headcount" for f in state.files), "questions": [q for q in state.questions if not q.answer],
        "mapping_count": len(state.mapping_log), "status_label": status_label,
        "match_label": match_label,
        "mapping_options": mapping_options,
        "selected_result": selected_result,
        "attention": attention_view(state, decisions),
        "mappings": state.mapping_log,
        "map_confirm_count": sum(1 for m in state.mapping_log if m.confidence != "high" and m.fsa_id not in (None, "unmapped", "ignore")),
        "map_used_count": sum(1 for m in state.mapping_log if m.fsa_id and m.fsa_id not in ("unmapped", "ignore")),
        "map_unused_count": sum(1 for m in state.mapping_log if not m.fsa_id or m.fsa_id in ("unmapped", "ignore")),
        "roles": (("client_data", "Financial statements"), ("customer_list", "Customer revenue"),
                  ("headcount", "Employee details"),
                  ("order_book", "Order book"), ("spa", "Share purchase agreement"), ("deal_doc", "Deal document"),
                  ("tax_report", "Tax report"), ("business_profile", "Business profile"),
                  ("market_data", "Market data"), ("template", "Template"), ("other", "Not needed")),
        "screen_css": asset("workbook.css"), "grid_css": asset("grid/univer.css"),
        "grid_js": asset("grid/univer.js"), "screen_js": asset("workbook.js"),
        "sheet_js": asset("sheet.js"),
    })


@router.post("/deals/{deal_id}/attention/decision")
async def attention_decision(deal_id: str, request: Request):
    _state(deal_id)
    body = await request.json()
    action, key = body.get("action"), str(body.get("key", "")).strip()
    reason = str(body.get("reason", "")).strip()
    if action not in ("client", "keep") or not key:
        raise HTTPException(400, "Choose an action for this check.")
    if action == "keep" and not reason:
        raise HTTPException(422, "Add a reason to keep this check.")
    path = store.deal_dir(deal_id) / "screen_decisions.json"
    try:
        decisions = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        decisions = {}
    decisions[key] = {"action": action, "reason": reason}
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_suffix(".tmp")
    temp.write_text(json.dumps(decisions, ensure_ascii=False, indent=2), encoding="utf-8")
    temp.replace(path)
    return {"ok": True}


@router.post("/deals/{deal_id}/build")
def build_case(deal_id: str):
    from ppa.orchestrator import runner
    _state(deal_id)
    runner.start_run(deal_id)
    return RedirectResponse(f"/deals/{deal_id}?view=build", status_code=303)


@router.get("/deals/{deal_id}/old", response_class=HTMLResponse)
def old_case(request: Request, deal_id: str, fid: str = "", period: str = "", mid: str = ""):
    from app.routes.deals import workspace
    return workspace(request, deal_id, fid=fid, period=period, mid=mid)


@router.post("/deals/{deal_id}/mappings/{mid}/confirm")
async def confirm_mapping(deal_id: str, mid: str):
    from ppa.intake.mapper import normalise_label, save_client_memory
    state = _state(deal_id)
    mapping = next((m for m in state.mapping_log if m.id == mid), None)
    if mapping is None:
        raise HTTPException(404, "Line not found.")
    if not mapping.fsa_id or mapping.fsa_id in ("unmapped", "ignore"):
        raise HTTPException(422, "Choose an FSA line first.")
    with store.edit(deal_id) as saved:
        item = next(m for m in saved.mapping_log if m.id == mid)
        item.confidence, item.status, item.method = "high", "overridden", "user"
        store.log_event(saved, RunEvent(kind="override", agent="data_entry",
                                        message=f"confirmed mapping: {item.source_label}"))
    save_client_memory(state.deal.client, {normalise_label(mapping.source_label): mapping.fsa_id})
    return {"ok": True}
