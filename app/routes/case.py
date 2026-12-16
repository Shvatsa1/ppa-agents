"""Decisions taken on checks, and the old address of a deal's page."""
from __future__ import annotations

import json

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import HTMLResponse

from ppa.state import store

router = APIRouter()


def _state(deal_id: str):
    try:
        return store.load(deal_id)
    except (FileNotFoundError, ValueError):
        raise HTTPException(404, "Case not found")


# The deals list and a deal's page are the workspace pages (app/routes/deals.py); the React grid is mounted
# inside the workbook pane (workspace.html, ui/src/embed.jsx).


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


@router.get("/deals/{deal_id}/old", response_class=HTMLResponse)
def old_case(request: Request, deal_id: str, fid: str = "", period: str = "", mid: str = ""):
    from app.routes.deals import workspace
    return workspace(request, deal_id, fid=fid, period=period, mid=mid)
