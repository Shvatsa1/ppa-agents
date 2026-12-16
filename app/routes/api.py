"""What the case screens show, as JSON. The React app in `ui/` is the only reader."""
from __future__ import annotations

import json

from fastapi import APIRouter, HTTPException, Request

from app import case_view
from app.web import UNIT_LABELS, agent_board, brand_logo, fsa_option_labels, question_links
from ppa.intake import about
from ppa.orchestrator import runner
from ppa.state import store
from ppa.state.models import DealMeta, RunEvent

router = APIRouter(prefix="/api")

STANDARDS = {"INDAS103": "Ind AS 103", "IFRS3": "IFRS 3", "ASC805": "ASC 805"}
# what a file can be used as: key -> (label, role, kind). Two kinds of statement share one role.
TYPES = {"fs_historic": ("FS - Historic", "client_data", "financial_statements"),
         "fs_projection": ("FS - Projection", "client_data", "projections"),
         "customer_list": ("Customer revenue", "customer_list", None), "headcount": ("Employee details", "headcount", None),
         "order_book": ("Order book", "order_book", None), "spa": ("Share purchase agreement", "spa", None),
         "deal_doc": ("Deal document", "deal_doc", None), "tax_report": ("Tax report", "tax_report", None),
         "business_profile": ("Business profile", "business_profile", None),
         "market_data": ("Market data", "market_data", None), "template": ("Template", "template", None),
         "model": ("GT model", "model", None), "other": ("Not needed", "other", None)}


def _load(deal_id: str):
    try:
        return store.load(deal_id)
    except (FileNotFoundError, ValueError):
        raise HTTPException(404, "Case not found")


def _type(role: str | None, kind: str | None) -> str:
    if role == "client_data":
        return "fs_projection" if kind == "projections" else "fs_historic"
    return role if role in TYPES else "other"


def _decisions(deal_id: str) -> dict:
    try:
        return json.loads((store.deal_dir(deal_id) / "screen_decisions.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def _is_note(q) -> bool:
    """Something the reader wants known about the document, with nothing to answer."""
    return ":open:" in q.id and "?" not in q.text


def _files(state) -> list[dict]:
    reading = about.is_reading(state.deal.id)
    return [{"name": f.name, "title": f.original_name, "kind": f.kind,
             "type": None if f.held else _type(f.role, f.file_kind),
             "suggested": _type(f.suggested_role, f.file_kind) if f.held and f.suggested_role else None,
             "reading": reading and about.needs_reading(f), "held": f.held, "reason": f.reason,
             "by_user": f.role_set_by == "user"} for f in state.files]


@router.get("/deals")
def deals():
    rows = []
    for meta in store.list_deals():
        try:
            st = store.load(meta.id)
        except Exception:                             # a damaged case must not hide the others
            continue
        built = (store.deal_dir(meta.id) / "workbook" / "base.xlsx").is_file()
        running = runner.is_running(meta.id)
        rows.append({"id": meta.id, "name": meta.name, "target": meta.target, "unit": UNIT_LABELS.get(meta.base_unit, meta.base_unit),
                     "standard": STANDARDS.get(meta.standard, meta.standard), "created": meta.created_at[:10],
                     "files": len(st.files), "stage": "running" if running else "built" if built else "files",
                     "questions": sum(1 for q in st.questions if not q.answer and not _is_note(q))})
    return {"deals": rows, "logo": brand_logo()}


@router.post("/deals")
async def create(request: Request):
    body = await request.json()
    name = str(body.get("name") or "").strip()
    if not name:
        raise HTTPException(422, "Enter a name for the case.")
    text = {k: str(body.get(k) or "").strip() for k in ("target", "acquirer", "client", "standard", "currency", "base_unit", "valuation_date")}
    meta = DealMeta(id=store.new_deal_id(name), name=name, target=text["target"], acquirer=text["acquirer"], client=text["client"],
                    standard=text["standard"] or "INDAS103", currency=text["currency"] or "INR",
                    base_unit=text["base_unit"] or "INR_mn", valuation_date=text["valuation_date"] or None)
    store.create_deal(meta)
    return {"id": meta.id}


@router.get("/deals/{deal_id}")
def case(deal_id: str):
    from app.results import results_view
    from ppa.workbook import store as workbook
    state = _load(deal_id)
    running = runner.is_running(deal_id)
    board = agent_board(state)
    links, titles = question_links(state), {a["name"]: a["title"] for a in board}
    results = {r["name"]: r for r in results_view(state, board)}
    started = {}
    if running:
        for e in store.run_log(deal_id, last=400):
            if e.kind == "run_start":
                started = {"run": e.ts}
            elif e.kind == "agent_start":
                started[e.agent] = e.ts
    agents = [{"name": a["name"], "title": a["title"], "what": a["plain"], "needs": a["needs"],
               "status": a["status"] if running or a["status"] not in ("running", "queued") else "not_run",
               "started": started.get(a["name"]), "questions": sum(1 for q in state.questions if q.agent == a["name"] and not q.answer and not _is_note(q)),
               "missing": case_view.missing_file(a["name"], state) if a["status"] == "blocked" else None,
               "notes": [q.text.removeprefix("From the SPA: ") for q in state.questions if q.agent == a["name"] and _is_note(q)],
               "figures": case_view.figures((results.get(a["name"]) or {}).get("body"), a["name"])}
              for a in board if a["built"]]
    maps, used = state.mapping_log, lambda m: bool(m.fsa_id) and m.fsa_id not in ("unmapped", "ignore")
    d = state.deal
    return {
        "deal": {"id": d.id, "name": d.name, "target": d.target, "acquirer": d.acquirer, "valuation_date": d.valuation_date,
                 "standard": STANDARDS.get(d.standard, d.standard), "unit": UNIT_LABELS.get(d.base_unit, d.base_unit)},
        "logo": brand_logo(), "running": running, "started": started.get("run"), "reading": about.is_reading(deal_id),
        "built": workbook.exists(deal_id), "filling": workbook.exists(deal_id) and workbook.building(deal_id) and running,
        "ran": any(a.last_run for a in state.agents.values()),
        "types": [{"key": k, "label": v[0]} for k, v in TYPES.items()], "files": _files(state), "agents": agents,
        "questions": [{"id": q.id, "agent": q.agent, "from": titles.get(q.agent, q.agent), "blocking": q.blocking,
                       "options": q.options or [], "evidence": links.get(q.id), "detail": q.detail,
                       **case_view.in_points(q.text)}
                      for q in sorted(state.questions, key=lambda q: not q.blocking)
                      if not q.answer and not _is_note(q)],
        "answered": [{"id": q.id, "from": titles.get(q.agent, q.agent), "text": q.text, "answer": q.answer}
                     for q in state.questions if q.answer],
        "attention": case_view.attention(state, _decisions(deal_id)),
        "lines": {"confirm": sum(1 for m in maps if m.confidence != "high" and used(m)),
                  "mapped": sum(1 for m in maps if used(m)), "unused": sum(1 for m in maps if not used(m))},
    }


@router.get("/deals/{deal_id}/lines")
def lines(deal_id: str):
    state = _load(deal_id)
    names = {f.original_name: f.name for f in state.files}
    labels = fsa_option_labels(state)
    options = [{"id": k, "label": v} for k, v in labels.items() if k not in ("unmapped", "ignore") and "(total: check only)" not in v]
    return {"options": options, "rows": [
        {"id": m.id, "label": m.source_label, "file": m.source.file, "stored": names.get(m.source.file),
         "where": f"page {m.source.page}" if m.source.page else " ".join(x for x in (m.source.sheet, m.source.cell) if x),
         "fsa": m.fsa_id if m.fsa_id and m.fsa_id not in ("unmapped", "ignore") else "", "total": m.is_subtotal, "fsa_label": labels.get(m.fsa_id or "", ""),
         "sample": m.sample, "by": case_view.match_label(m.method), "sure": m.confidence == "high", "why": m.reasoning}
        for m in state.mapping_log]}


@router.post("/deals/{deal_id}/lines/confirm")
async def confirm_lines(deal_id: str, request: Request):
    from ppa.intake.mapper import normalise_label, save_client_memory
    wanted = set((await request.json()).get("ids") or [])
    learned = {}
    _load(deal_id)
    with store.edit(deal_id) as state:
        for m in state.mapping_log:
            if m.id in wanted and m.fsa_id and m.fsa_id not in ("unmapped", "ignore"):
                m.confidence, m.status, m.method = "high", "overridden", "user"
                learned[normalise_label(m.source_label)] = m.fsa_id
        store.log_event(state, RunEvent(kind="override", agent="data_entry", message=f"confirmed {len(learned)} line(s)"))
        client = state.deal.client
    save_client_memory(client, learned)
    return {"confirmed": len(learned)}


@router.post("/deals/{deal_id}/files/{name}/type")
async def file_type(deal_id: str, name: str, request: Request):
    key = (await request.json()).get("type")
    if key not in TYPES:
        raise HTTPException(422, "Choose a type for this file.")
    label, role, kind = TYPES[key]
    with store.edit(deal_id) as state:
        record = next((f for f in state.files if f.name == name), None)
        if record is None:
            raise HTTPException(404, "File not found")
        held, before = record.held, _type(record.role, record.file_kind)
        about.set_by_user(record, role)
        if kind:
            record.file_kind = kind
        store.log_event(state, RunEvent(kind="override", message=f"{record.original_name} = {label}"))
    if held or before != key:
        about.rerun_after_choice(deal_id, record)
    return {"ok": True}


@router.post("/deals/{deal_id}/build")
def build(deal_id: str):
    state = _load(deal_id)
    if not state.files:
        raise HTTPException(422, "Add the client's files first.")
    return {"started": runner.start_run(deal_id)}


@router.post("/deals/{deal_id}/names")
async def names_table(deal_id: str, request: Request):
    """The customer names table: every pair answered, and names marked as not customers, in one save and one
    re-run. Body: {"answers": {question id: option}, "exclude": [{"name", "reason"}]}."""
    from ppa.excel.attrition_cr import EXCLUDE_REASONS
    from ppa.orchestrator.step import apply_answer
    body = await request.json()
    answers = {k: str(v).strip() for k, v in (body.get("answers") or {}).items() if str(v or "").strip()}
    exclude = [e for e in (body.get("exclude") or []) if isinstance(e, dict) and str(e.get("name") or "").strip()]
    changed: set[str] = set()
    with store.edit(deal_id) as state:
        open_ids = {q.id: q for q in state.questions if not q.answer}
        for qid, ans in answers.items():
            q = open_ids.get(qid)
            if q is None or (q.options and ans not in q.options):
                raise HTTPException(422, "That answer is not one of the options.")
            changed.update(apply_answer(state, qid, ans))
            store.log_event(state, RunEvent(kind="answer", agent=q.agent, message=q.text[:120],
                                            data={"question_id": qid, "answer": ans}))
        if exclude or body.get("include"):
            cr = state.intangibles.setdefault("customer_relationships", {})
            have = {str(e.get("name", "")).casefold(): e for e in cr.get("exclusions") or [] if isinstance(e, dict)}
            for e in exclude:
                name = str(e["name"]).strip()
                have[name.casefold()] = {"name": name, "status": "confirmed", "set_by": "user:analyst",
                                         "reason": e.get("reason") if e.get("reason") in EXCLUDE_REASONS
                                         else "not_a_customer"}
            for e in body.get("include") or []:
                have.pop(str(e).strip().casefold(), None)
            cr["exclusions"] = list(have.values())
            changed.add("intangibles.customer_relationships.exclusions")
            store.log_event(state, RunEvent(kind="answer", agent="customer_relationships",
                                            message=f"{len(exclude)} name(s) marked as not customers"))
    if changed:
        runner.start_run(deal_id, runner.targets_after_answer("customer_relationships", sorted(changed)))
    return {"ok": True}
