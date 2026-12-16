"""Runs agents over a deal's state (CLAUDE.md section 6). The run itself is a LangGraph graph (flow.py).

* run_all / run_agent / rerun_downstream / resume. One run at a time per deal, in a background thread
  (start_run) so the web UI stays responsive and polls the agent board.
* Agents run in dependency order, one graph node each; those that do not depend on each other run together. An agent is `blocked` if one of its `required` paths is
  empty, the agent producing a required path errored, or its precheck fails. Questions never block: the agent
  runs on what is there and the asked-about input stays a placeholder in the model. Optional upstream agents (producing only non-required reads) never block it: it runs with what is
  there and leaves placeholders / questions. Other branches always continue.
* Writes outside an agent's declared `writes` are rejected. Analyst overrides
  (status == "overridden", mapping method == "user") are never overwritten by a re-run.
* State is saved after every agent step, with a snapshot in the run folder, and checkpointed by the graph.
* Questions do not pause a run. A run paused by an earlier version (at `ask`) is still continued by the next
  run of the deal (an answer from the app, or `resume` with answers).
"""
from __future__ import annotations

import json
import threading
import traceback

from ppa.agents.base import Agent
from ppa.agents.registry import active_agents
from ppa.orchestrator import flow
from ppa.orchestrator.graph import downstream, readers_of
from ppa.orchestrator.step import (WriteViolation, apply_answer, apply_result, blocked_reason, get_path, is_empty, is_locked,
                                   merge_preserving_overrides, run_step, set_path)
from ppa.state import store
from ppa.state.models import AgentState, DealState, RunEvent


_active: dict[str, threading.Thread] = {}
_active_lock = threading.Lock()
_later: dict[str, set[str]] = {}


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
            if only:                                   # an answer given during a run is worked on when it ends
                _later.setdefault(deal_id, set()).update(only)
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


def resume(deal_id: str, answers: dict[str, str], user: str = "analyst",
           agents: list[Agent] | None = None) -> DealState:
    """Answer blocking questions and continue the paused run: the answers are applied inside the graph, and the
    asking agents plus every agent downstream of the answered paths run again."""
    return _run(deal_id, None, agents or active_agents(), {"answers": dict(answers), "user": user})


def rerun_downstream(deal_id: str, changed_paths: list[str],
                     agents: list[Agent] | None = None) -> DealState:
    agents = agents or active_agents()
    targets = downstream(agents, readers_of(agents, changed_paths))
    return _run(deal_id, targets, agents)


# --------------------------------------------------------------------------- internals

def _safe_run(deal_id: str, only: set[str] | None) -> None:
    while True:
        _run_once(deal_id, only)
        with _active_lock:
            only = _later.pop(deal_id, None)
            if not only:
                _active.pop(deal_id, None)
                return


def _run_once(deal_id: str, only: set[str] | None) -> None:
    try:
        _run(deal_id, only, active_agents())
    except Exception:  # surfaced through the event log; never kill the server thread silently
        state = store.load(deal_id)
        store.log_event(state, RunEvent(kind="info", message="run crashed",
                                        data={"traceback": traceback.format_exc()[-2000:]}))
        store.save(state)


def _run(deal_id: str, only: set[str] | None, agents: list[Agent], resume: dict | None = None) -> DealState:
    return flow.run(deal_id, only, agents, resume)


# The workbook writers and the lazy model client live in flow.py; these names stay for existing callers.
_export = flow.export_workbook


CELL_INDEX = "cells.json"          # next to output.xlsx: what each cell holds (WriteReport.index)


def rewrite_workbook(deal_id: str, change=None) -> DealState:
    """Write the workbook again from the saved state, without running any agent or model (about a second).
    `change(state)` is applied first, under the store lock, so an edit and its workbook are saved together."""
    from datetime import datetime, timezone
    from ppa.agents.base import RunContext
    from ppa.state import issues
    with store.edit(deal_id) as state:
        if change is not None:
            change(state)
            issues.sync(state)
        run_ts = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
        _export(state, RunContext(deal_id=deal_id, run_ts=run_ts, run_dir=store.deal_dir(deal_id) / run_ts,
                                  upload_dir=store.upload_dir(deal_id)))
    return state
_export_model = flow.export_model
LazyLLM = flow.LazyLLM


# The rules live in step.py; these names stay for callers of the old private helpers.
_blocked_reason = blocked_reason
_apply = apply_result
_set_path = set_path
_merge_preserving_overrides = merge_preserving_overrides
_is_locked = is_locked
_get_path = get_path
_is_empty = is_empty


def targets_after_answer(agent_name: str, changed_paths: list[str],
                         agents: list[Agent] | None = None) -> set[str]:
    """An answer re-runs the asking agent, every agent reading the answered path, and downstream."""
    agents = agents or active_agents()
    return downstream(agents, {agent_name} | readers_of(agents, changed_paths))


def answer_question(deal_id: str, question_id: str, answer: str, user: str = "analyst") -> list[str]:
    """Record an answer. Returns the changed field paths so the caller can rerun downstream."""
    with store.edit(deal_id) as state:
        changed = apply_answer(state, question_id, answer, user)
        q = next(q for q in state.questions if q.id == question_id)
        store.log_event(state, RunEvent(kind="answer", agent=q.agent, message=q.text[:120],
                                        data={"question_id": q.id, "answer": answer}))
        return changed
