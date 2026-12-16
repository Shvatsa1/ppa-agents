"""Deals list, deal workspace, panels, runs, run log and downloads."""
from __future__ import annotations

from datetime import date

from fastapi import APIRouter, Form, HTTPException, Request
from fastapi.responses import FileResponse, HTMLResponse, RedirectResponse

from app.web import choose_step, not_final, templates, waiting, workspace_context
from ppa.agents.registry import active_agents
from ppa.orchestrator import runner
from ppa.orchestrator.graph import downstream, readers_of
from ppa.state import issues, store
from ppa.state.models import DealMeta, RunEvent

router = APIRouter()

PANELS = {"files", "mappings", "questions", "agents", "workbook", "fsa", "consideration", "summary", "checks", "results",
          "dealbar", "agent_panel"}


def _load(deal_id: str):
    try:
        return store.load(deal_id)
    except (FileNotFoundError, ValueError):
        raise HTTPException(404, "Deal not found")


def react_page(request: Request) -> HTMLResponse:
    """The workbench, drawn in the browser (ui/src/app/). The Jinja pages below stay at /classic for now."""
    from app.icons import PATHS
    return templates.TemplateResponse(request, "react.html", {"icon_paths": PATHS})


@router.get("/", response_class=HTMLResponse)
def home(request: Request):
    return react_page(request)


@router.get("/deals/{deal_id}", response_class=HTMLResponse)
def deal_page(request: Request, deal_id: str):
    _load(deal_id)
    return react_page(request)


@router.get("/classic", response_class=HTMLResponse)
def deals_page(request: Request):
    rows = []
    for meta in store.list_deals():
        try:
            st = store.load(meta.id)
        except Exception:      # a corrupt deal must not break the deals page
            continue
        de = st.agents.get("data_entry")
        rows.append({"id": meta.id, "name": meta.name, "target": meta.target, "standard": meta.standard,
                     "base_unit": meta.base_unit, "created": meta.created_at, "files": len(st.files),
                     "status": de.status if de else "not_run",
                     "open_q": waiting(st)["open"]})
    return templates.TemplateResponse(request, "deals.html", {"deals": rows})


@router.post("/deals")
def create_deal(name: str = Form(...), target: str = Form(""), acquirer: str = Form(""),
                client: str = Form(""), standard: str = Form("INDAS103"),
                currency: str = Form("INR"), base_unit: str = Form("INR_mn"),
                valuation_date: str = Form("")):
    meta = DealMeta(id=store.new_deal_id(name), name=name.strip(), target=target.strip(),
                    acquirer=acquirer.strip(), standard=standard,
                    # no client code is asked for: mapping fixes are remembered per target company
                    client=(client or target).strip(),
                    currency=currency, base_unit=base_unit, valuation_date=valuation_date or None)
    store.create_deal(meta)
    return RedirectResponse(f"/deals/{meta.id}", status_code=303)


DEMOS = {
    "minimal": ("Demo: Acme (messy single workbook)", ["acme_minimal"]),
    "full": ("Demo: Acme (full pack + SPA)", ["acme_full"]),
}


@router.post("/demo")
def create_demo(kind: str = Form("full")):
    """One click: a deal pre-loaded with the synthetic fixtures (no client data)."""
    from ppa.config import ROOT
    from ppa.intake.uploads import add_local_file
    if kind not in DEMOS:
        raise HTTPException(400, "unknown demo")
    name, folders = DEMOS[kind]
    meta = DealMeta(id=store.new_deal_id(name), name=name, target="Acme Components Pvt Ltd",
                    acquirer="Zenith Holdings Inc", client="acme-demo", standard="INDAS103",
                    currency="INR", base_unit="INR_mn")
    store.create_deal(meta)
    for folder in folders:
        src = ROOT / "fixtures" / "synthetic" / folder
        if not src.exists():
            raise HTTPException(500, "Synthetic fixtures missing: run python -m ppa.tools.make_synthetic")
        for f in sorted(src.iterdir()):
            if f.is_file() and not f.name.startswith("."):
                rec = add_local_file(meta.id, f)
        if kind == "full":   # the SPA exists as PDF and Word: keep the PDF as the SPA, park the copy
            with store.edit(meta.id) as state:
                for r in state.files:
                    if r.kind == "word" and r.role == "spa":
                        r.role = "other"
    return RedirectResponse(f"/deals/{meta.id}", status_code=303)


@router.get("/deals/{deal_id}/classic", response_class=HTMLResponse)
def workspace(request: Request, deal_id: str, step: str = "", tab: str = "", fid: str = "", period: str = "",
              mid: str = "", agent: str = ""):
    """One step of the deal (?step=documents|workspace|mapping). ?fid=&period= opens the workspace on that
    figure's cell; ?mid= opens the evidence for one client line."""
    from urllib.parse import urlencode
    from app.sheet import ensure_indexed
    state = ensure_indexed(_load(deal_id))
    ctx = workspace_context(state)
    ctx["goto"] = ctx["cell_refs"].get((fid, period), "")
    if ctx["goto"]:
        step = step or "workspace"
    elif fid and period:                     # a line with no cell of its own on GT's sheet
        ctx["open_ev"] = f"/deals/{deal_id}/evidence/cell?" + urlencode({"fid": fid, "period": period})
        step = step or "workspace"
    elif mid:
        ctx["open_ev"] = f"/deals/{deal_id}/evidence/mapping?" + urlencode({"mid": mid})
        step = step or "mapping"
    ctx["step"] = choose_step(state, step, ctx["running"])
    ctx["tab"] = tab
    if ctx["step"] == "agents" and agent:
        from app.web import agent_detail
        ctx["agent"] = next((a for a in ctx["board"] if a["name"] == agent), None)
        ctx["detail"] = agent_detail(agent) if ctx["agent"] else None
        ctx["only"] = agent if ctx["agent"] else ""
    return templates.TemplateResponse(request, "workspace.html", ctx)


@router.get("/deals/{deal_id}/panel/{panel}", response_class=HTMLResponse)
def panel(request: Request, deal_id: str, panel: str):
    if panel not in PANELS:
        raise HTTPException(404)
    ctx = workspace_context(_load(deal_id))
    ctx["tab"] = request.query_params.get("tab", "")
    ctx["step"] = request.query_params.get("step", "")
    ctx["only"] = request.query_params.get("only", "")
    resp = templates.TemplateResponse(request, f"partials/{panel}.html", ctx)
    # The agent board polls while a run is live; on the first poll after it ends, tell the other
    # panels (questions, mappings, workbook) to refresh.
    if panel in ("agents", "dealbar") and request.query_params.get("polling") and not ctx["running"]:
        resp.headers["HX-Trigger"] = "agents-done"
    return resp


@router.post("/deals/{deal_id}/run", response_class=HTMLResponse)
def run(request: Request, deal_id: str, agent: str = Form("")):
    state = _load(deal_id)
    only = {agent} if agent else None
    started = runner.start_run(deal_id, only)
    if not started:
        store.log_event(state, RunEvent(kind="info", message="run already in progress"))
        store.save(state)
    if not request.headers.get("HX-Request"):      # the deal bar's button: a plain form post from any step
        return RedirectResponse(f"/deals/{deal_id}?step=workspace", status_code=303)
    ctx = workspace_context(store.load(deal_id))
    ctx["running"] = ctx["running"] or started
    resp = templates.TemplateResponse(request, "partials/agents.html", ctx)
    resp.headers["HX-Trigger-After-Settle"] = "run-started"   # summary strip starts polling
    return resp


@router.post("/deals/{deal_id}/valuation-date")
def set_valuation_date(deal_id: str, valuation_date: str = Form(...)):
    """The analyst's valuation date. The SPA reader fills it from the closing date when it is empty, and leaves
    a date set here alone. Agents that use the date and have already run are run again."""
    try:
        new = date.fromisoformat(valuation_date.strip()).isoformat()
    except ValueError:
        raise HTTPException(400, "valuation date must be YYYY-MM-DD")
    state = _load(deal_id)
    if runner.is_running(deal_id):
        raise HTTPException(409, "a run is in progress")
    if new != state.deal.valuation_date:
        with store.edit(deal_id) as saved:
            store.log_event(saved, RunEvent(kind="override", message=f"valuation date {new}"))
            saved.deal.valuation_date = new
            ran = {n for n, a in saved.agents.items() if a.last_run}
        agents = active_agents()
        again = downstream(agents, readers_of(agents, ["deal.valuation_date"]))
        if ran & again:
            runner.start_run(deal_id, again)
    return RedirectResponse(f"/deals/{deal_id}", status_code=303)


@router.get("/deals/{deal_id}/log", response_class=HTMLResponse)
def run_log(request: Request, deal_id: str):
    state = _load(deal_id)
    events = list(reversed(store.run_log(deal_id, last=500)))
    llm_calls = [e for e in events if e.kind == "llm_call"]
    return templates.TemplateResponse(request, "runlog.html",
                                      {"deal": state.deal, "events": events, "llm_calls": llm_calls})


@router.get("/deals/{deal_id}/download")
def download(deal_id: str, draft: int = 0):
    state = _load(deal_id)
    if not draft:                                # no "final" while something blocks it; the draft is always there
        why = not_final(state)
        if why:
            raise HTTPException(409, f"The final workbook is not ready: {why} Download the draft instead.")
    note = issues.balance_note(state)
    tag = "" if not draft else ("_DRAFT_does-not-balance" if note and not note[1] else "_DRAFT")
    from ppa.excel.model import newest_model_file
    newest = newest_model_file(deal_id)
    if newest is not None:
        return FileResponse(newest, filename=f"{state.deal.id}{tag}_model.xlsx")
    report = state.output_report or {}
    model = report.get("model") or {}
    if model.get("path"):
        folder = store.deal_dir(deal_id).resolve()
        path = (folder / model["path"]).resolve()
        if folder in path.parents and path.is_file():
            return FileResponse(path, filename=f"{state.deal.id}{tag}_model.xlsx")
    if state.output_workbook and "model" not in report:
        folder = store.deal_dir(deal_id).resolve()
        path = (folder / state.output_workbook).resolve()
        if folder in path.parents and path.is_file():
            return FileResponse(path, filename=f"{state.deal.id}{tag}_output.xlsx")
    from ppa.excel.attrition_cr import model_template

    path = model_template(state, store.upload_dir(deal_id))
    if not path.is_file():
        raise HTTPException(404)
    return FileResponse(path, filename=f"{state.deal.id}{tag}_model.xlsx")
