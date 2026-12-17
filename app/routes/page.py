"""The data behind the React screens (ui/src/app/): the deals list, one deal's page and one cell's card, as JSON.

The figures and words are worked out here exactly as the Jinja pages worked them out (app/web.py builds the same
context); the screens only lay them out. Actions still post to the routes the pages used (files, questions,
mappings, figures, issues), which answer with HTML or an empty body: the screens ignore that and read this again.
"""
from __future__ import annotations

import dataclasses

from fastapi import APIRouter, HTTPException
from fastapi.encoders import jsonable_encoder

from app import sheet as S
from app.routes.files import MAX_FILE_MB, MAX_FILES
from app.web import (CLASS_LABEL, CONF_TONE, METHOD_LABEL, STATUS_LABEL, STATUS_TONE, UNIT_LABELS, _fsa_words,
                     agent_detail, brand_logo, markdown, waiting, workspace_context)
from ppa.state import store

router = APIRouter(prefix="/api/page")

STANDARD = {"INDAS103": "Ind AS 103", "IFRS3": "IFRS 3", "ASC805": "ASC 805"}
ROLE_OPTIONS = [("fs_historic", "Financial statements (historical)"),
                ("fs_projection", "Financial statements (projections)"), ("customer_list", "Customer list (revenue by customer)"),
                ("order_book", "Order book"), ("headcount", "Headcount"), ("spa", "SPA"), ("deal_doc", "Deal document"),
                ("tax_report", "Tax report"), ("business_profile", "Business profile"), ("market_data", "Market data"),
                ("other", "Other (not read)")]


def _shown_role(f) -> str:
    """A statement file shows as historical or projections, from the kind the user or the reader gave it."""
    if f.role != "client_data":
        return f.role
    return "fs_projection" if f.file_kind == "projections" else "fs_historic"


def _load(deal_id: str):
    try:
        return store.load(deal_id)
    except FileNotFoundError:
        raise HTTPException(404, "No such deal")


def _opt(o) -> str:
    import re
    return re.sub(r"\s*\[[A-Za-z0-9_]+\]\s*$", "", str(o))


def _m(m) -> dict | None:
    """A mapping decision, as the line form needs it."""
    if m is None:
        return None
    return {"id": m.id, "source_label": m.source_label, "fsa_id": m.fsa_id or "unmapped", "confidence": m.confidence,
            "method": m.method, "reasoning": _fsa_words(m.reasoning or ""),
            "source": {"file": m.source.file, "sheet": m.source.sheet, "page": m.source.page}}


def _issue(i) -> dict:
    def fix(f, part):
        return {"part": part, "text": f.text, "button": f.button, "row": f.row, "fits": f.fits, "sig": f.sig}
    d = {"key": i.key, "kind": i.kind, "title": i.title, "unit": i.unit, "fid": i.fid, "blocking": i.blocking,
         "message": i.message, "default_reason": i.default_reason, "where": i.where,
         "gaps": [{"period": g.period, "expected": g.expected, "actual": g.actual, "diff": g.diff} for g in i.gaps],
         "parts": [{"fid": p.fid, "label": p.label, "carried": p.carried, "file_gap": p.file_gap, "fix": bool(p.fix),
                    "missing": p.missing, "zero": p.zero, "unused": p.unused,
                    "gaps": [{"period": g.period, "diff": g.diff} for g in p.gaps]} for p in i.parts],
         "fixes": [fix(f, part) for part, f in i.fixes], "whole_fix": bool(i.fix),
         "accepted": jsonable_encoder(i.accepted) if i.accepted else None,
         "lapsed": jsonable_encoder(i.lapsed) if i.lapsed else None}
    return d


def _question(q) -> dict:
    return {"id": q.id, "agent": q.agent, "title": q.title or "", "text": q.text, "html": str(markdown(q.text)),
            "blocking": q.blocking, "options": [{"value": o, "label": _opt(o)} for o in (q.options or [])],
            "detail": jsonable_encoder(q.detail) if getattr(q, "detail", None) else None,
            "answer": _opt(q.answer) if q.answer else None}


# The workbook sheet each agent's questions belong to, when the question names no cell.
AGENT_SHEET = {"data_entry": "FSA-PL", "customer_relationships": "Attrition", "spa_reader": "Consideration",
               "consideration_fv": "Consideration", "contributory_assets": "Appendix 2",
               "customer_contracts": "Order book details", "comparables": "CIQ", "wacc": "WACC_US", "dcf": "DCF",
               "mpeem": "CR", "rfr": "Brand", "fair_value": "Summary", "assembly": "Summary",
               "identification": "Summary"}


def _where(refs: dict, fid: str | None, period: str | None = None) -> tuple[str | None, str | None]:
    """The sheet and cell of an FSA line in the workbook, for one period or its latest."""
    if not fid:
        return None, None
    ref = refs.get((fid, period)) if period else None
    if ref is None:
        ref = next((v for (f, _), v in sorted(refs.items(), key=lambda kv: str(kv[0][1]), reverse=True) if f == fid), None)
    if not ref or "!" not in ref:
        return None, None
    sheet, _, cell = ref.rpartition("!")
    return sheet.strip("'"), cell


def sheet_items(state, ctx) -> list[dict]:
    """Questions and judgements, each placed on the sheet (and cell, where known) it is about.

    kind "question": what the user must answer or fix (agent questions, failed checks, moved edits, an agent that
    stopped for want of a file). kind "judgement": a call an agent made with less than full confidence (a mapping
    it was unsure of, a customer row left out or a name merged without an exact match, a peer included at the
    lowest similarity it accepts, a deal term read with low or medium confidence)."""
    refs = ctx["cell_refs"]
    out: list[dict] = []

    def add(kind, typ, sheet, cell, ident, title, detail="", agent=None):
        out.append({"kind": kind, "type": typ, "sheet": sheet or "Summary", "cell": cell, "id": ident,
                    "title": title, "detail": detail, "agent": agent})
    for q in ctx["open_questions"]:
        add("question", "question", AGENT_SHEET.get(q.agent), None, q.id, q.title or q.text, agent=q.agent)
    for i in ctx["issues_open"]:
        sheet, cell = _where(refs, i.fid)
        add("question", "issue", sheet or "FSA-PL", cell, i.key, i.title, agent="data_entry")
    for e in ctx["moved_edits"]:
        sheet, cell = _where(refs, e.fsa_id, e.period)
        add("question", "edit", sheet or "FSA-PL", cell, e.id, e.line_label or e.fsa_id, agent="data_entry")
    asking = {q.agent for q in ctx["open_questions"]}
    for name, run in (state.agents or {}).items():
        # stopped for want of a file. The run's own notes and errors are for us, not the screen: a fixed line is shown
        if run.status == "blocked" and name not in asking:
            add("question", "blocked", AGENT_SHEET.get(name), None, f"blocked:{name}",
                "A document is needed to fill this sheet.", agent=name)
    for c in ((state.assembly or {}).get("checks") or []):          # the cross-sheet checks, on their own sheet
        add("question", "check", c.get("sheet"), None, f"check:{c.get('id')}", str(c.get("message") or ""),
            agent="assembly")
    for r in ctx["review"]["review"]:
        m = r["m"]
        if m is None:
            continue
        sheet, cell = _where(refs, m.fsa_id, r.get("period"))
        add("judgement", "mapping", sheet or "FSA-PL", cell, m.id, m.source_label, "", agent="data_entry")
    cr = (state.intangibles or {}).get("customer_relationships") or {}
    for d in cr.get("dropped") or []:
        add("judgement", "dropped", "Attrition", None, f"dropped:{d.get('file')}|{d.get('sheet')}|{d.get('row')}",
            str(d.get("label") or ""), str(d.get("reason") or ""), agent="customer_relationships")
    for m in cr.get("merge_map") or []:
        if str(m.get("status", "")).startswith("auto") and m.get("status") != "auto_exact":
            add("judgement", "merge", "Attrition", None, f"merge:{m.get('a')}|{m.get('b')}",
                f"{m.get('a')} + {m.get('b')}", "", agent="customer_relationships")
    pooled = cr.get("pooled") or {}
    if pooled.get("flag"):
        parts = [f"{d['label']}: {d['change']:.0%} in FY{str(d['to'])[-2:]}" for d in pooled.get("dips") or []]
        if pooled.get("pooled") and pooled.get("named", 0) < 4 * pooled["pooled"]:
            parts.append(f"Named customers {pooled.get('named', 0) / pooled['pooled']:.1f}x pooled rows "
                         f"in FY{str(pooled.get('base_year'))[-2:]}")
        add("judgement", "pooled", "Attrition", None, "pooled", "Pooled rows: " + ", ".join(pooled.get("labels") or []),
            "; ".join(parts), agent="customer_relationships")
    comp = state.comparables if isinstance(state.comparables, dict) else (jsonable_encoder(state.comparables) or {})
    for c in comp.get("candidates") or []:
        try:
            low = c.get("include") and int(c.get("similarity") or 0) == 3
        except (TypeError, ValueError):
            low = False
        if low:
            add("judgement", "peer", "CIQ", None, f"peer:{c.get('symbol')}", str(c.get("name") or c.get("symbol")),
                "", agent="comparables")
    con = state.consideration if isinstance(state.consideration, dict) else (jsonable_encoder(state.consideration) or {})
    for n, it in enumerate(con.get("items") or []):
        a = it.get("amount") or {}
        if a.get("status") == "filled" and a.get("confidence") in ("low", "medium"):
            add("judgement", "term", "Consideration", None, f"term:{n}", str(it.get("description") or it.get("type")),
                "", agent="spa_reader")
    return out


def _edit(e, labels) -> dict:
    d = jsonable_encoder(e)
    d["name"] = e.line_label or labels.get(e.fsa_id, e.fsa_id)
    return d


@router.get("/deals")
def deals() -> dict:
    rows = []
    for meta in store.list_deals():
        try:
            st = store.load(meta.id)
        except Exception:      # a corrupt deal must not break the deals list
            continue
        de = st.agents.get("data_entry")
        status = de.status if de else "not_run"
        rows.append({"id": meta.id, "name": meta.name, "target": meta.target,
                     "standard": STANDARD.get(meta.standard, meta.standard),
                     "unit": UNIT_LABELS.get(meta.base_unit, meta.base_unit), "created": meta.created_at,
                     "files": len(st.files), "status": status, "status_label": STATUS_LABEL.get(status, status),
                     "tone": STATUS_TONE.get(status, "neutral"), "open_q": waiting(st)["open"]})
    return {"deals": rows, "logo": brand_logo(), "units": [{"value": k, "label": v} for k, v in UNIT_LABELS.items()
                                                           if k in ("INR_mn", "INR_crore", "INR_lakh", "USD_mn")]}


@router.get("/deals/{deal_id}")
def page(deal_id: str) -> dict:
    state = _load(deal_id)
    from ppa.workbook.session import warm
    warm(deal_id)                       # the Workbook tab is usually next: open the model now
    from ppa.workbook.update import open_soon
    open_soon(state)                    # before any run: GT's template, so the grid is never empty
    ctx = workspace_context(state)
    labels = ctx["fsa_labels"]
    deal = state.deal
    files = []
    from ppa.intake import about
    reading = about.is_reading(deal_id)          # the file-type reader is still going: its guess is not final
    for f in state.files:
        files.append({"name": f.name, "original_name": f.original_name, "kind": f.kind, "size": f.size_bytes or 0,
                      "pages": f.pages, "role": _shown_role(f), "used": ctx["doc_counts"].get(f.original_name, 0),
                      "classifying": reading and about.needs_reading(f),
                      "error": f.profile_error,
                      "sheets": [{"name": s.name, "hidden": s.hidden, "classification": s.classification,
                                  "overridden": s.classification_overridden, "confidence": s.classification_confidence,
                                  "conf_tone": CONF_TONE.get(s.classification_confidence or "", "neutral"),
                                  "unit": s.unit_hint, "periods": s.periods[:8]} for s in f.sheets]})
    board = []
    for a in ctx["board"]:
        board.append({**{k: a[k] for k in ("name", "title", "status", "last_run", "notes", "error", "open_questions",
                                             "plain", "needs")},
                      "status_label": STATUS_LABEL.get(a["status"], a["status"]),
                      "tone": STATUS_TONE.get(a["status"], "neutral")})
    review = [{"m": _m(r["m"]), "value": r["value"], "period": r["period"]} for r in ctx["review"]["review"]]
    grid = ctx["grid"]
    mapping = {"n": grid["n"], "n_unused": grid.get("n_unused", 0), "n_decided": grid.get("n_decided", 0),
               "periods": grid.get("periods", []),
               "sections": [{"key": s["key"], "title": s["title"], "groups": [
                   {"label": g["label"], "sums": g["sums"], "rows": [
                       {"n": r["n"], "label": r["label"], "heading": r["heading"], "values": r["values"],
                        "m": _m(r["m"]), "role": r["role"], "fid": r["fid"], "sources": r["sources"],
                        "unsure": r["unsure"], "decided": r["decided"], "why": _fsa_words(r["why"] or ""),
                        "how": r["how"], "conf": r["conf"], "text": r["text"]} for r in g["rows"]]}
                   for g in s["groups"]]} for s in grid.get("sections", [])]}
    splits = []
    for sp in state.financials.note_splits or []:
        splits.append({**sp, "lines": [{**ln, "fsa_label": labels.get(ln.get("fsa_id"), ln.get("fsa_id"))}
                                       for ln in sp.get("lines", [])]})
    qs = ctx["qs"]
    return jsonable_encoder({
        "deal": {"id": deal.id, "name": deal.name, "target": deal.target, "acquirer": deal.acquirer,
                 "standard": STANDARD.get(deal.standard, deal.standard), "unit": ctx["base_label"],
                 "valuation_date": deal.valuation_date},
        "logo": brand_logo(),
        "running": ctx["running"], "has_run": ctx["has_run"], "not_final": ctx["not_final"],
        "classifying": any(f["classifying"] for f in files),
        "output": bool(state.output_workbook), "qs": {"open": qs["open"], "label": qs.get("label", "")},
        "files": files, "max_files": MAX_FILES, "max_mb": MAX_FILE_MB,
        "roles": [{"value": k, "label": v} for k, v in ROLE_OPTIONS],
        "classes": [{"value": k, "label": v} for k, v in CLASS_LABEL.items()],
        "board": board,
        "questions": [_question(q) for q in ctx["open_questions"]],
        "answered": [_question(q) for q in ctx["answered_questions"]],
        "issues": [_issue(i) for i in ctx["issues_open"]],
        "accepted": [_issue(i) for i in ctx["issues_accepted"]],
        "moved_edits": [_edit(e, labels) for e in ctx["moved_edits"]],
        "edits": [_edit(e, labels) for e in reversed(state.figure_edits)],
        "review": review,
        "passed": ctx["checks"]["passed"],
        "run_steps": ctx["run_steps"],
        "cell_refs": {f"{k[0]}|{k[1]}": v for k, v in ctx["cell_refs"].items()},
        "fsa": {"labels": labels, "items": ctx["line_items"]},
        "mapping": mapping, "splits": splits,
        "sheet_items": sheet_items(state, ctx),
        "methods": METHOD_LABEL,
    })


@router.get("/deals/{deal_id}/agents/{name}")
def agent(deal_id: str, name: str) -> dict:
    d = agent_detail(name)
    if d is None:
        raise HTTPException(404, "No such agent")
    return d


@router.get("/deals/{deal_id}/cell")
def cell(deal_id: str, sheet: str, ref: str) -> dict:
    state = _load(deal_id)
    wb = S.open_workbook(state)
    card = S.cell_card(state, wb, sheet, ref) if wb else None
    if card is None:
        raise HTTPException(404, "No such cell")
    labels = workspace_context(state)["fsa_labels"]
    out = {k: v for k, v in card.items() if k not in ("rows", "edits", "issue", "accepted", "questions")}
    out["rows"] = [{**{k: v for k, v in r.items() if k != "m"}, "m": _m(r.get("m"))} for r in card.get("rows", [])]
    out["edits"] = [_edit(e, labels) for e in card.get("edits", [])]
    out["issue"] = {"key": card["issue"].key} if card.get("issue") else None
    out["accepted"] = jsonable_encoder(card["accepted"]) if card.get("accepted") else None
    out["questions"] = [{"id": q.id} for q in card.get("questions", [])]
    if out.get("tab") is not None and dataclasses.is_dataclass(out["tab"]):
        out["tab"] = dataclasses.asdict(out["tab"])
    return jsonable_encoder(out)
