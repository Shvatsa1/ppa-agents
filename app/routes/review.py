"""Questions (answer -> downstream re-run) and mapping overrides."""
from __future__ import annotations

from fastapi import APIRouter, Form, HTTPException, Request
from fastapi.responses import HTMLResponse

from app.web import templates, workspace_context
from ppa.orchestrator import runner
from ppa.state import store
from ppa.state.models import RunEvent

router = APIRouter()


@router.post("/deals/{deal_id}/questions/{qid:path}/answer", response_class=HTMLResponse)
def answer(request: Request, deal_id: str, qid: str, answer: str = Form(...)):
    answer = answer.strip()
    if not answer:
        raise HTTPException(400, "empty answer")
    state = store.load(deal_id)
    q = next((q for q in state.questions if q.id == qid), None)
    if q is None:
        raise HTTPException(404)
    changed = runner.answer_question(deal_id, qid, answer)
    from ppa.workbook import store as workbook
    if workbook.exists(deal_id):
        workbook.write(deal_id, "answering.json", {"question": qid})
    runner.start_run(deal_id, runner.targets_after_answer(q.agent, changed))
    resp = templates.TemplateResponse(request, "partials/questions.html", workspace_context(store.load(deal_id)))
    resp.headers["HX-Trigger"] = "agents-changed"
    return resp


@router.post("/deals/{deal_id}/mappings/{mid:path}", response_class=HTMLResponse)
def override_mapping(request: Request, deal_id: str, mid: str, fsa_id: str = Form(...)):
    with store.edit(deal_id) as state:
        m = next((m for m in state.mapping_log if m.id == mid), None)
        if m is None:
            raise HTTPException(404)
        m.fsa_id = fsa_id or None
        m.method, m.confidence, m.status = "user", "high", "overridden"
        store.log_event(state, RunEvent(kind="override", agent="data_entry",
                                        message=f"{m.source_label} → {fsa_id or 'unmapped'}"))
    runner.start_run(deal_id, runner.targets_after_answer("data_entry", ["mapping_log"]))
    resp = templates.TemplateResponse(request, "partials/mappings.html", workspace_context(store.load(deal_id)))
    resp.headers["HX-Trigger"] = "agents-changed"
    return resp
