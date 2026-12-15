"""Compact case screens for the current deal state and workbook interface."""
from __future__ import annotations

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse

from app.web import fsa_option_labels, templates
from app.case_view import attention_view, status_label, match_label
from ppa.state import store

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
    built = (wb / "base.xlsx").is_file() or bool(state.output_workbook)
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
    return templates.TemplateResponse(request, "case.html", {
        "deal": state.deal, "state": state, "mode": mode, "built": built,
        "running": running, "agents": agent_rows, "selected_agent": agent,
        "selected_questions": selected_questions, "show_mapping": agent == "data_entry",
        "files": state.files, "questions": [q for q in state.questions if not q.answer],
        "mapping_count": len(state.mapping_log), "status_label": status_label,
        "match_label": match_label,
        "mapping_options": fsa_option_labels(state),
        "selected_result": selected_result,
        "attention": attention_view(state),
        "mappings": state.mapping_log,
        "roles": (("client_data", "Financial statements"), ("customer_list", "Customer revenue"),
                  ("spa", "Share purchase agreement"), ("market_data", "Market data"),
                  ("other", "Other")),
    })


@router.post("/deals/{deal_id}/build")
def build_case(deal_id: str):
    from ppa.orchestrator import runner
    _state(deal_id)
    runner.start_run(deal_id)
    return RedirectResponse(f"/deals/{deal_id}?view=build", status_code=303)


@router.get("/deals/{deal_id}/old", response_class=HTMLResponse)
def old_case(request: Request, deal_id: str):
    from app.routes.deals import workspace
    return workspace(request, deal_id)
