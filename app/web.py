"""Shared web helpers: templates and view-model builders used by several routes."""
from __future__ import annotations

from pathlib import Path
from urllib.parse import quote

from fastapi.templating import Jinja2Templates

from ppa import config
from ppa.intake import fsa, units
from ppa.agents.registry import active_agents
from ppa.orchestrator import runner
from ppa.orchestrator.graph import build_graph, stages, topo_order
from ppa.state.models import DealState

APP_DIR = Path(__file__).resolve().parent
templates = Jinja2Templates(directory=str(APP_DIR / "templates"))

STATUS_LABEL = {
    "not_run": "Not run", "queued": "Queued", "running": "Running", "done": "Done",
    "blocked": "Blocked", "error": "Error", "not_built": "Planned",
}
CLASS_LABEL = {
    "pnl": "P&L", "bs": "Balance sheet", "cashflow": "Cash flow", "projections": "Projections",
    "customer_list": "Customer list", "order_book": "Order book", "headcount": "Headcount",
    "fixed_asset_register": "Fixed asset register",
    "notes": "Notes", "other": "Other",
}
templates.env.globals.update(STATUS_LABEL=STATUS_LABEL, CLASS_LABEL=CLASS_LABEL)


def asset(name: str) -> str:
    """/static URL with the file's modification time, so browsers never keep a stale copy."""
    f = Path(__file__).parent / "static" / name
    v = int(f.stat().st_mtime) if f.exists() else 0
    return f"/static/{name}?v={v}"


templates.env.globals["asset"] = asset
templates.env.filters["q"] = lambda s: quote(str(s), safe="")


def _num(v, dp: int = 1) -> str:
    if v is None or v == "":
        return ""
    try:
        x = float(v)
    except (TypeError, ValueError):
        return str(v)
    if abs(x) < 0.5 * 10 ** -dp:
        return "–"
    return f"({abs(x):,.{dp}f})" if x < 0 else f"{x:,.{dp}f}"


templates.env.filters["num"] = _num
templates.env.globals["UNIT_LABELS"] = units.LABELS


# Show the active workflow by default. PPA_VISIBLE_AGENTS can limit it to a comma-separated list.
PLAIN = {
    "data_entry": ("Reads the client's financial statements, lists every line in a Master Data sheet and links GT's FSA P&L and balance sheet to it.",
                   "Client financials, business plan (Excel, CSV, PDF)"),
}


def visible_agents() -> set[str] | None:
    raw = (config.setting("PPA_VISIBLE_AGENTS", "all") or "").strip()
    return None if raw.lower() == "all" else {x.strip() for x in raw.split(",") if x.strip()}


def agent_board(state: DealState) -> list[dict]:
    agents = active_agents()
    by_name = {a.name: a for a in agents}
    deps = build_graph(agents)
    stage = stages(agents)
    order = topo_order(agents)
    rows = []
    show = visible_agents()
    for name in order:
        if show is not None and name not in show:
            continue
        a = by_name[name]
        st = state.agents.get(name)
        status = st.status if st else ("not_run" if a.built else "not_built")
        rows.append({
            "name": name, "title": a.title, "phase": a.phase, "built": a.built,
            "description": a.description, "stage": stage[name],
            "plain": PLAIN.get(name, (a.description, ""))[0], "reads_plain": PLAIN.get(name, ("", ""))[1],
            "needs": [by_name[u].title for u in sorted(deps[name], key=order.index)],
            "status": status, "last_run": st.last_run if st else None,
            "notes": st.notes if st else [], "error": st.error if st else None,
            "open_questions": sum(1 for q in state.questions if q.agent == name and not q.answer),
        })
    return rows


def fsa_line_items() -> list[dict]:
    return [{"id": li.id, "label": li.label, "statement": li.statement, "is_subtotal": li.is_subtotal}
            for li in fsa.catalog()]


def fsa_view(state: DealState) -> dict:
    """FSA P&L / BS grids for the preview: inputs from state, subtotals recomputed in Python."""
    fin = state.financials
    periods = fin.periods_actual + fin.periods_estimate
    if not periods:
        return {}
    per_period = {p: {fid: v[p].value for fid, v in {**fin.historicals}.items() if p in v} for p in periods}
    for fid, v in fin.projections.items():
        for p, val in v.items():
            per_period.setdefault(p, {})[fid] = val.value
    subtotals = {p: fsa.compute_subtotals(vals) for p, vals in per_period.items()}
    view = {}
    for stmt in ("pnl", "bs"):
        rows = []
        for li in fsa.items(stmt):
            series = {**fin.historicals.get(li.id, {}), **fin.projections.get(li.id, {})}
            cells = []
            for p in periods:
                if li.is_subtotal:
                    has_any = bool(per_period.get(p)) and any(
                        fsa.by_id()[k].statement == stmt for k in per_period.get(p, {}))
                    cells.append({"v": subtotals[p].get(li.id) if has_any else None, "tip": "formula"})
                else:
                    v = series.get(p)
                    src = v.sources[0] if v and v.sources else None
                    tip = ""
                    if src:
                        tip = f"{src.file}{' › ' + src.sheet if src.sheet else ''} {src.cell or ''}".strip()
                        if v.reasoning:
                            tip += f" · {v.reasoning}"
                    cells.append({"v": v.value if v else None, "tip": tip,
                                  "conf": v.confidence if v else None})
            if li.is_subtotal or any(c["v"] is not None for c in cells):
                name = (fin.segment_labels or {}).get(li.id)
                rows.append({"label": name or li.label, "gt_label": li.label if name else None,
                             "sub": li.is_subtotal, "cells": cells})
        if any(not r["sub"] for r in rows):
            view[stmt] = rows
    bal = [round(subtotals[p].get("total_assets", 0) - subtotals[p].get("total_equity_and_liabilities", 0), 3)
           for p in periods]
    return {"periods": periods, "unit": units.LABELS.get(fin.unit or "", fin.unit), "grids": view,
            "balance": bal}


def summary_view(state: DealState, board: list[dict], open_q: list) -> dict:
    """Headline tiles and the stage strip for the workspace."""
    maps = state.mapping_log
    good = sum(1 for m in maps if m.confidence in ("high", "medium"))
    checks = state.financials.checks
    con = state.consideration
    stages: dict[int, list[dict]] = {}
    for a in board:
        stages.setdefault(a["stage"], []).append(a)
    built = [a for a in board if a["built"]]
    return {
        "files": len(state.files),
        "mapped_pct": round(100 * good / len(maps)) if maps else None,
        "mapped_n": len(maps),
        "checks_pass": sum(1 for c in checks if c.status == "pass"),
        "checks_fail": sum(1 for c in checks if c.status == "fail"),
        "open_q": len(open_q),
        "blocking_q": sum(1 for q in open_q if q.blocking),
        "price": con.total_excl_contingent.value if con.total_excl_contingent else None,
        "earnout": con.contingent_max.value if con.contingent_max else None,
        "agents_done": sum(1 for a in built if a["status"] == "done"),
        "agents_built": len(built),
        "agents_total": len(board),
        "stages": [{"n": n, "agents": stages[n]} for n in sorted(stages)],
    }


def workspace_context(state: DealState) -> dict:
    open_q = [q for q in state.questions if not q.answer]
    board = agent_board(state)
    return {
        "summary": summary_view(state, board, open_q),
        "agent_titles": {a["name"]: a["title"] for a in board},
        "state": state, "deal": state.deal, "running": runner.is_running(state.deal.id),
        "board": board,
        "open_questions": sorted(open_q, key=lambda q: (not q.blocking, q.agent)),
        "answered_questions": [q for q in state.questions if q.answer],
        "line_items": fsa_line_items(),
        "fsa": fsa_view(state),
        "checks_failed": [c for c in state.financials.checks if c.status == "fail"],
        "checks_passed": sum(1 for c in state.financials.checks if c.status == "pass"),
        "mappings_sorted": sorted(state.mapping_log, key=lambda m: {"low": 0, "medium": 1, "high": 2}[m.confidence]),
        "base_label": units.LABELS.get(state.deal.base_unit, state.deal.base_unit),
    }
