"""Runs agents over a deal's state (CLAUDE.md section 6).

* run_all / run_agent / rerun_downstream. One run at a time per deal, in a background thread
  (start_run) so the web UI stays responsive and polls the agent board.
* Agents run in dependency order. An agent is `blocked` if one of its `required` paths is empty, the
  agent producing a required path errored or has unanswered blocking questions, or its precheck fails.
  Optional upstream agents (producing only non-required reads) never block it: it runs with what is
  there and leaves placeholders / questions. Other branches always continue.
* Writes outside an agent's declared `writes` are rejected. Analyst overrides
  (status == "overridden", mapping method == "user") are never overwritten by a re-run.
* State is saved after every agent step, with a snapshot in the run folder.
"""
from __future__ import annotations

import threading
import traceback
from datetime import datetime, timezone
from typing import Any

from pydantic import BaseModel

from ppa.agents.base import Agent, AgentResult, RunContext
from ppa.agents.registry import active_agents
from ppa.orchestrator.graph import paths_overlap, build_graph, downstream, readers_of, topo_order
from ppa.state import store
from ppa.state.models import AgentState, DealState, Question, RunEvent, now_iso


class WriteViolation(Exception):
    pass


_active: dict[str, threading.Thread] = {}
_active_lock = threading.Lock()


# --------------------------------------------------------------------------- public API

def is_running(deal_id: str) -> bool:
    with _active_lock:
        t = _active.get(deal_id)
        return bool(t and t.is_alive())


def start_run(deal_id: str, only: set[str] | None = None) -> bool:
    """Start a background run. Returns False if a run is already in progress for this deal."""
    with _active_lock:
        t = _active.get(deal_id)
        if t and t.is_alive():
            return False
        # Mark targets queued before the thread starts so the UI shows it on the very next render.
        agents = active_agents()
        with store.edit(deal_id) as state:
            for a in agents:
                if a.built and (only is None or a.name in only):
                    state.agents.setdefault(a.name, AgentState()).status = "queued"
        t = threading.Thread(target=_safe_run, args=(deal_id, only), daemon=True,
                             name=f"ppa-run-{deal_id}")
        _active[deal_id] = t
        t.start()
        return True


def run_all(deal_id: str, agents: list[Agent] | None = None) -> DealState:
    return _run(deal_id, None, agents or active_agents())


def run_agent(deal_id: str, name: str, agents: list[Agent] | None = None) -> DealState:
    return _run(deal_id, {name}, agents or active_agents())


def rerun_downstream(deal_id: str, changed_paths: list[str],
                     agents: list[Agent] | None = None) -> DealState:
    agents = agents or active_agents()
    targets = downstream(agents, readers_of(agents, changed_paths))
    return _run(deal_id, targets, agents)


# --------------------------------------------------------------------------- internals

def _safe_run(deal_id: str, only: set[str] | None) -> None:
    try:
        _run(deal_id, only, active_agents())
    except Exception:  # surfaced through the event log; never kill the server thread silently
        state = store.load(deal_id)
        store.log_event(state, RunEvent(kind="info", message="run crashed",
                                        data={"traceback": traceback.format_exc()[-2000:]}))
        store.save(state)


def _run(deal_id: str, only: set[str] | None, agents: list[Agent]) -> DealState:
    by_name = {a.name: a for a in agents}
    order = [n for n in topo_order(agents) if only is None or n in only]
    deps = build_graph(agents)
    run_ts = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    run_dir = store.deal_dir(deal_id) / run_ts
    ctx = RunContext(deal_id=deal_id, run_ts=run_ts, run_dir=run_dir,
                     upload_dir=store.upload_dir(deal_id))

    state = store.load(deal_id)
    from ppa.agents.registry import ACTIVE       # questions/status left by agents no longer in the app
    state.questions = [q for q in state.questions if q.agent in ACTIVE or q.agent.startswith("user")]
    state.agents = {k: v for k, v in state.agents.items() if k in ACTIVE}
    ctx.llm = LazyLLM(lambda rec: store.log_event(state, RunEvent(
        kind="llm_call", agent=rec.get("agent"), message=rec.get("purpose", ""), data=rec)))
    for n in order:
        state.agents.setdefault(n, AgentState()).status = "queued" if by_name[n].built else "not_built"
    store.log_event(state, RunEvent(kind="run_start", message=f"run {run_ts}",
                                    data={"agents": order}))
    store.save(state)

    for name in order:
        agent = by_name[name]
        st = state.agents.setdefault(name, AgentState())
        if not agent.built:
            st.status = "not_built"
            st.notes = [f"Planned for phase {agent.phase}."]
            continue

        reason = _blocked_reason(agent, state, deps, by_name)
        if reason:
            st.status, st.notes, st.last_run = "blocked", [reason], now_iso()
            store.log_event(state, RunEvent(kind="agent_blocked", agent=name, message=reason))
            store.save(state, snapshot_dir=run_dir)
            continue

        st.status, st.error = "running", None
        store.log_event(state, RunEvent(kind="agent_start", agent=name))
        store.save(state)
        ctx.log = lambda msg, _n=name: store.log_event(state, RunEvent(kind="info", agent=_n, message=msg))
        try:
            result = agent.run(state.model_copy(deep=True), ctx)
            answered_ids = {q.id for q in state.questions if q.answer}
            _apply(state, agent, result)
            open_blocking = [q for q in result.questions
                             if q.blocking and not q.answer and q.id not in answered_ids]
            st.status = "blocked" if open_blocking else "done"
            st.notes = result.notes + (
                [f"{len(open_blocking)} blocking question(s) need an answer."] if open_blocking else [])
            store.log_event(state, RunEvent(kind="agent_end", agent=name,
                                            message=st.status, data={"questions": len(result.questions)}))
        except Exception as exc:
            st.status, st.error = "error", f"{type(exc).__name__}: {exc}"
            store.log_event(state, RunEvent(kind="agent_error", agent=name, message=st.error,
                                            data={"traceback": traceback.format_exc()[-2000:]}))
        st.last_run = now_iso()
        store.save(state, snapshot_dir=run_dir)

    _export(state, ctx)
    _export_model(state, ctx)
    store.log_event(state, RunEvent(kind="run_end", message=f"run {run_ts}"))
    store.save(state, snapshot_dir=run_dir)
    return state


def _export(state: DealState, ctx: RunContext) -> None:
    """Write the FSA workbook after every run that has something to write."""
    if not (state.financials.historicals or state.financials.projections or state.consideration.items):
        return
    try:
        from ppa.excel.writer import export
        out = ctx.run_dir / "output.xlsx"
        report = export(state, ctx.upload_dir, out)
        state.output_workbook = f"{ctx.run_ts}/output.xlsx"
        state.output_report = {"summary": report.summary(), "template": report.template,
                               "written": report.written, "placeholders": report.placeholders,
                               "skipped_formula": report.skipped_formula, "unplaced": report.unplaced,
                               "renamed": report.renamed, "year_cell": report.year_cell, "notes": report.notes,
                               "completed": report.completed}
        store.log_event(state, RunEvent(kind="info", message=report.summary()))
    except Exception as exc:
        store.log_event(state, RunEvent(kind="agent_error", agent="excel_writer",
                                        message=f"workbook export failed: {type(exc).__name__}: {exc}",
                                        data={"traceback": traceback.format_exc()[-2000:]}))


def _export_model(state: DealState, ctx: RunContext) -> None:
    """The full GT model (model.xlsx) once the Customer Attrition & Relationships agent has written its inputs.
    Fallback route: Data Entry's output.xlsx stays as it is; its Master Data / FSA sheets are copied into the
    full template (ppa.excel.attrition_cr.export_model). With RECALC_BACKEND=xlwings the file is recalculated
    in Excel and checked."""
    cr = (state.intangibles or {}).get("customer_relationships") or {}
    if not cr.get("workbook_inputs"):
        return
    open_blocking = [q for q in state.questions if q.agent == "customer_relationships" and q.blocking and not q.answer]
    if open_blocking:          # a blocked agent must not leave a complete-looking model behind
        state.output_report = {**(state.output_report or {}), "model": {
            "path": None, "notes": [f"Model file not written: {len(open_blocking)} blocking question(s) open."]}}
        return
    try:
        from ppa.excel import attrition_cr
        out = ctx.run_dir / "model.xlsx"
        de_out = store.deal_dir(state.deal.id) / state.output_workbook if state.output_workbook else None
        report = attrition_cr.export_model(state, ctx.upload_dir, out, de_out)
        report["path"] = f"{ctx.run_ts}/model.xlsx"
        from ppa.excel import recalc
        if recalc.backend() == "xlwings":
            report["verification"] = attrition_cr.verify_model(out, cr)
        state.output_report = {**(state.output_report or {}), "model": report}
        store.log_event(state, RunEvent(kind="info", agent="customer_relationships",
                                        message=f"Full model written: {report['path']}", data=report))
    except Exception as exc:
        store.log_event(state, RunEvent(kind="agent_error", agent="excel_writer",
                                        message=f"model export failed: {type(exc).__name__}: {exc}",
                                        data={"traceback": traceback.format_exc()[-2000:]}))


class LazyLLM:
    """Creates the model client on first use, so runs that need no model never require one."""

    def __init__(self, on_call):
        self._on_call, self._client = on_call, None

    def complete(self, req):
        if self._client is None:
            from ppa.llm.provider import get_client
            self._client = get_client(on_call=self._on_call)
        return self._client.complete(req)


def _blocked_reason(agent: Agent, state: DealState, deps: dict[str, set[str]],
                    by_name: dict[str, Agent] | None = None) -> str | None:
    by_name = by_name or {}
    ups = deps.get(agent.name, set())
    required_ups: set[str] = set()
    for path in agent.required:
        producers = [u for u in sorted(ups) if u in by_name
                     and any(paths_overlap(path, w) for w in by_name[u].writes)]
        if not producers:
            continue                                   # uploads / deal form: the precheck covers these
        required_ups.update(producers)
        if _is_empty(_get_path(state, path)):
            who = ", ".join(f"{by_name[u].title} ({_status(state, u)})" for u in producers)
            return f"Needs {path} from {who} or an analyst entry."
    if not agent.required:                             # no declaration: every upstream agent is required
        required_ups = set(ups)
    for up in sorted(required_ups):
        status = _status(state, up)
        if status in ("error", "queued", "running", "not_run"):
            if status == "not_run" and not _is_empty(_outputs(state, by_name.get(up))):
                continue                               # produced in an earlier run
            return f"Waiting on upstream agent '{up}' ({status.replace('_', ' ')})."
    pending = [q for q in state.questions if q.blocking and not q.answer and q.agent in required_ups]
    if pending:
        return f"{len(pending)} unanswered blocking question(s) from upstream agents."
    return agent.precheck(state)


def _status(state: DealState, name: str) -> str:
    st = state.agents.get(name)
    return st.status if st else "not_run"


def _outputs(state: DealState, agent: Agent | None) -> Any:
    return [_get_path(state, w) for w in agent.writes] if agent else None


def _get_path(state: DealState, path: str) -> Any:
    obj: Any = state
    for p in path.split("."):
        if obj is None:
            return None
        obj = obj.get(p) if isinstance(obj, dict) else getattr(obj, p, None)
    return obj


def _is_empty(v: Any) -> bool:
    if v is None or v == "" or v == [] or v == {}:
        return True
    if isinstance(v, list):
        return all(_is_empty(x) for x in v)
    if isinstance(v, BaseModel):
        if hasattr(v, "value") and hasattr(v, "set_by"):           # Val
            return v.value is None
        return not v.model_dump(exclude_defaults=True)
    return False


def _apply(state: DealState, agent: Agent, result: AgentResult) -> None:
    for path in result.updates:
        if not any(path == w or path.startswith(w + ".") for w in agent.writes):
            raise WriteViolation(f"{agent.name} may not write '{path}' (allowed: {agent.writes})")
    for path, value in result.updates.items():
        _set_path(state, path, value)

    # Questions: keep answered ones; replace this agent's unanswered ones with the new set.
    answered = {q.id: q for q in state.questions if q.answer}
    kept = [q for q in state.questions if q.agent != agent.name or q.answer]
    for q in result.questions:
        q.agent = agent.name
        if q.id in answered:
            continue
        kept.append(q)
    state.questions = kept


def _set_path(state: DealState, path: str, value: Any) -> None:
    parts = path.split(".")
    obj: Any = state
    for p in parts[:-1]:
        nxt = obj.get(p) if isinstance(obj, dict) else getattr(obj, p)
        if nxt is None:
            nxt = {}
            _assign(obj, p, nxt)
        obj = nxt
    last = parts[-1]
    existing = obj.get(last) if isinstance(obj, dict) else getattr(obj, last, None)
    _assign(obj, last, _merge_preserving_overrides(existing, value))


def _assign(obj: Any, key: str, value: Any) -> None:
    if isinstance(obj, dict):
        obj[key] = value
    else:
        setattr(obj, key, value)


def _is_locked(v: Any) -> bool:
    if isinstance(v, BaseModel):
        return getattr(v, "status", None) == "overridden" or getattr(v, "method", None) == "user"
    if isinstance(v, dict):
        return v.get("status") == "overridden" or v.get("method") == "user"
    return False


def _merge_preserving_overrides(existing: Any, new: Any) -> Any:
    """Recursively merge, keeping any analyst-overridden leaf from `existing`."""
    if _is_locked(existing):
        return existing
    if isinstance(existing, BaseModel) and isinstance(new, BaseModel) and type(existing) is type(new):
        for field in type(new).model_fields:
            setattr(new, field, _merge_preserving_overrides(getattr(existing, field), getattr(new, field)))
        return new
    if isinstance(existing, dict) and isinstance(new, dict):
        out = dict(new)
        for k, v in existing.items():
            if k in out:
                out[k] = _merge_preserving_overrides(v, out[k])
            elif _is_locked(v):
                out[k] = v
        return out
    if isinstance(existing, list) and isinstance(new, list):
        locked = [x for x in existing if _is_locked(x)]
        locked_ids = {getattr(x, "id", None) for x in locked} - {None}
        return locked + [x for x in new if getattr(x, "id", None) not in locked_ids]
    return new


def targets_after_answer(agent_name: str, changed_paths: list[str],
                         agents: list[Agent] | None = None) -> set[str]:
    """An answer re-runs the asking agent, every agent reading the answered path, and downstream."""
    agents = agents or active_agents()
    return downstream(agents, {agent_name} | readers_of(agents, changed_paths))


def answer_question(deal_id: str, question_id: str, answer: str, user: str = "analyst") -> list[str]:
    """Record an answer. Returns the changed field paths so the caller can rerun downstream."""
    with store.edit(deal_id) as state:
        q = next(q for q in state.questions if q.id == question_id)
        q.answer, q.answered_by = answer, f"user:{user}"
        store.log_event(state, RunEvent(kind="answer", agent=q.agent, message=q.text[:120],
                                        data={"question_id": q.id, "answer": answer}))
        return [q.field_path]
