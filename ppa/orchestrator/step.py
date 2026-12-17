"""One agent step over a deal's state, with no saving and no event-store I/O.

The runner (and the LangGraph graph built on it) owns persistence; this module owns the rules:

* `blocked_reason`  — why an agent cannot run yet (empty required input, upstream error or open question).
* `apply_result`    — the write guard (`WriteViolation` for a path outside the agent's `writes`) and the
                      override-preserving merge: an analyst override (status "overridden", mapping method
                      "user") is never overwritten by a re-run.
* `run_step`        — run one agent on a copy of the state, apply its result, set its board status.
* `apply_answer`    — record an analyst's answer to a question; returns the changed field paths.

Events are handed to an `on_event(event, save)` callback so the caller decides where they go.
"""
from __future__ import annotations

import copy
import re
import traceback
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Callable

from pydantic import BaseModel

from ppa.agents.base import Agent, AgentResult, RunContext
from ppa.orchestrator.graph import paths_overlap
from ppa.state.models import AgentState, DealState, Question, RunEvent, now_iso


class WriteViolation(Exception):
    pass


class ProvenanceViolation(WriteViolation):
    """A value written with neither a source nor a stated derivation (CLAUDE.md section 2.4)."""


NO_SOURCE_NEEDED = ("pending", "needs_answer")


OnEvent = Callable[[RunEvent, bool], None]     # (event, save state now?)


@dataclass
class StepOutcome:
    status: str                                 # done | blocked | error | not_built
    notes: list[str] = field(default_factory=list)
    error: str | None = None
    open_blocking: int = 0


def _noop(event: RunEvent, save: bool) -> None:
    return None


def run_step(state: DealState, agent: Agent, ctx: RunContext, deps: dict[str, set[str]],
             by_name: dict[str, Agent], on_event: OnEvent = _noop) -> StepOutcome:
    """Run one agent and fold its result into `state` (in place). Never raises for an agent failure:
    the error is recorded on the agent's board entry, and other branches continue."""
    name = agent.name
    st = state.agents.setdefault(name, AgentState())
    if not agent.built:
        st.status = "not_built"
        st.notes = [f"Planned for phase {agent.phase}."]
        return StepOutcome("not_built", st.notes)

    reason = blocked_reason(agent, state, deps, by_name)
    if reason:
        st.status, st.notes, st.last_run = "blocked", [reason], now_iso()
        st.started = st.last_run
        on_event(RunEvent(kind="agent_blocked", agent=name, message=reason), True)
        return StepOutcome("blocked", [reason])

    st.status, st.error, st.started = "running", None, now_iso()
    on_event(RunEvent(kind="agent_start", agent=name), True)
    ctx.log = lambda msg, _n=name: on_event(RunEvent(kind="info", agent=_n, message=msg), False)
    outcome = StepOutcome("done")
    try:
        result = agent.run(state.model_copy(deep=True), ctx)
        answered_ids = {q.id for q in state.questions if q.answer}
        if any(w.split(".")[0] == "financials" for w in agent.writes):
            from ppa.state import edits, issues
            edits.strip(state)                     # the agent's output goes in clean, then the edits go back on
            apply_result(state, agent, result)
            if state.figure_edits:
                edits.apply(state)
            issues.sync(state)
        else:
            apply_result(state, agent, result)
        # A question never stops an agent or the run: the agent writes what it can, the input it asks about
        # stays a visible placeholder in the model for the analyst to fill or change there, and an answer
        # re-runs what depends on it. Only missing required data (blocked_reason) holds an agent back.
        # An agent that wrote nothing and is waiting on an answer shows as blocked on the board; that status
        # does not hold up other agents (they are gated on the data, not on the status).
        open_q = [q for q in result.questions if not q.answer and q.id not in answered_ids]
        produced = any(not is_empty(get_path(state, w)) for w in agent.writes)
        st.status = "blocked" if result.stopped or (open_q and not produced) else "done"
        st.notes = result.notes
        outcome = StepOutcome(st.status, st.notes, open_blocking=0)
        on_event(RunEvent(kind="agent_end", agent=name, message=st.status,
                          data={"questions": len(result.questions)}), False)
    except Exception as exc:
        st.status, st.error = "error", f"{type(exc).__name__}: {exc}"
        outcome = StepOutcome("error", [], error=st.error)
        on_event(RunEvent(kind="agent_error", agent=name, message=st.error,
                          data={"traceback": traceback.format_exc()[-2000:]}), False)
    st.last_run = now_iso()
    return outcome


# --------------------------------------------------------------------------- blocking

def blocked_reason(agent: Agent, state: DealState, deps: dict[str, set[str]],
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
        if is_empty(get_path(state, path)):
            who = ", ".join(f"{by_name[u].title} ({agent_status(state, u)})" for u in producers)
            return f"Needs {path} from {who} or an analyst entry."
    if not agent.required:                             # no declaration: every upstream agent is required
        required_ups = set(ups)
    for up in sorted(required_ups):
        status = agent_status(state, up)
        if status in ("error", "queued", "running", "not_run"):
            if status == "not_run" and not is_empty(_outputs(state, by_name.get(up))):
                continue                               # produced in an earlier run
            return f"Waiting on upstream agent '{up}' ({status.replace('_', ' ')})."
    # Upstream questions do not hold an agent back: it runs on what the upstream agent wrote.
    return agent.precheck(state)


def agent_status(state: DealState, name: str) -> str:
    st = state.agents.get(name)
    return st.status if st else "not_run"


def _outputs(state: DealState, agent: Agent | None) -> Any:
    return [get_path(state, w) for w in agent.writes] if agent else None


def get_path(state: DealState, path: str) -> Any:
    obj: Any = state
    for p in path.split("."):
        if obj is None:
            return None
        obj = obj.get(p) if isinstance(obj, dict) else getattr(obj, p, None)
    return obj


def is_empty(v: Any) -> bool:
    if v is None or v == "" or v == [] or v == {}:
        return True
    if isinstance(v, list):
        return all(is_empty(x) for x in v)
    if isinstance(v, BaseModel):
        if hasattr(v, "value") and hasattr(v, "set_by"):           # Val
            return v.value is None
        return not v.model_dump(exclude_defaults=True)
    return False


# --------------------------------------------------------------------------- applying a result

def apply_result(state: DealState, agent: Agent, result: AgentResult) -> None:
    """The write guard, then the override-preserving merge. Nothing is written if any path is foreign."""
    for path in result.updates:
        if not any(path == w or path.startswith(w + ".") for w in agent.writes):
            raise WriteViolation(f"{agent.name} may not write '{path}' (allowed: {agent.writes})")
    for path, value in result.updates.items():
        bare = unsourced(value)
        if bare:
            raise ProvenanceViolation(f"{agent.name} wrote {len(bare)} value(s) with no source or reasoning under "
                                      f"'{path}', e.g. {bare[0]}")
    for path, value in result.updates.items():
        set_path(state, path, value)

    # Questions: keep answered ones; replace this agent's unanswered ones with the new set.
    answered = {q.id: q for q in state.questions if q.answer}
    # (the fiscal year-end is asked in data_entry's name by the run itself, so data_entry does not clear it)
    kept = [q for q in state.questions if q.agent != agent.name or q.answer
            or q.field_path == "deal.fiscal_year_end"]
    for q in result.questions:
        q.agent = agent.name
        q.blocking = False                 # questions never pause the run (see run_step)
        if q.id in answered:
            continue
        kept.append(q)
    state.questions = kept


def fold(target: DealState, before: DealState, after: DealState, agent: Agent) -> None:
    """Bring one agent's finished step into `target`, the deal as saved now. Agents run side by side and the
    analyst may edit during a run, so only what this agent changed (`before` -> `after`) is carried over: its
    own write paths, its board entry and its questions. An answer given meanwhile is kept."""
    for path in agent.writes:
        old, new = get_path(before, path), get_path(after, path)
        if old == new:
            continue
        new = copy.deepcopy(new)
        if get_path(target, path) == old:
            _put(target, path, new)                    # untouched since the step began: overrides already merged
        else:
            set_path(target, path, new)                # edited meanwhile: the analyst's value wins
    if agent.name in after.agents:
        target.agents[agent.name] = after.agents[agent.name].model_copy(deep=True)
    answered = {q.id for q in target.questions if q.answer}
    mine = [q.model_copy(deep=True) for q in after.questions if q.agent == agent.name and q.id not in answered]
    existing_date_q = next((q for q in target.questions if q.field_path == "deal.valuation_date" and not q.answer), None)
    if existing_date_q is not None:
        mine = [q for q in mine if q.field_path != "deal.valuation_date"]
    target.questions = [q for q in target.questions if q.agent != agent.name or q.answer] + mine
    # Keep one valuation-date question even when older saved state already contains duplicates.
    seen_date = False
    kept = []
    for q in target.questions:
        if q.field_path == "deal.valuation_date" and not q.answer:
            if seen_date:
                continue
            seen_date = True
        kept.append(q)
    target.questions = kept


def _put(state: DealState, path: str, value: Any) -> None:
    obj: Any = state
    *head, last = path.split(".")
    for p in head:
        nxt = obj.get(p) if isinstance(obj, dict) else getattr(obj, p)
        if nxt is None:
            nxt = {}
            _assign(obj, p, nxt)
        obj = nxt
    _assign(obj, last, value)


def unsourced(value: Any, where: str = "") -> list[str]:
    """Paths of every Val-like leaf (value, status, set_by, sources) that carries a value but can't be traced:
    no source cell or page AND no reasoning saying how it was derived (a Python recomputation, a blank cell
    read as 0, a setting). Pending / needs_answer values and analyst entries ("user:...") are exempt. Checked
    on what an agent returns, before anything is written."""
    out: list[str] = []
    if isinstance(value, BaseModel):
        if all(hasattr(value, a) for a in ("value", "status", "set_by", "sources")):
            if (value.value is not None and not value.sources and not (value.reasoning or "").strip()
                    and value.status not in NO_SOURCE_NEEDED and not str(value.set_by).startswith("user:")):
                out.append(where or "(value)")
            return out
        for f in type(value).model_fields:
            out += unsourced(getattr(value, f), f"{where}.{f}" if where else f)
    elif isinstance(value, dict):
        if {"value", "status", "set_by", "sources"} <= set(value):
            if (value.get("value") is not None and not value.get("sources")
                    and not str(value.get("reasoning") or "").strip()
                    and value.get("status") not in NO_SOURCE_NEEDED and not str(value.get("set_by")).startswith("user:")):
                out.append(where or "(value)")
            return out
        for k, v in value.items():
            out += unsourced(v, f"{where}.{k}" if where else str(k))
    elif isinstance(value, (list, tuple)):
        for i, v in enumerate(value):
            out += unsourced(v, f"{where}[{i}]")
    return out


def set_path(state: DealState, path: str, value: Any) -> None:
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
    _assign(obj, last, merge_preserving_overrides(existing, value))


def _assign(obj: Any, key: str, value: Any) -> None:
    if isinstance(obj, dict):
        obj[key] = value
    else:
        setattr(obj, key, value)


def is_locked(v: Any) -> bool:
    if isinstance(v, BaseModel):
        return getattr(v, "status", None) == "overridden" or getattr(v, "method", None) == "user"
    if isinstance(v, dict):
        return v.get("status") == "overridden" or v.get("method") == "user"
    return False


def merge_preserving_overrides(existing: Any, new: Any) -> Any:
    """Recursively merge, keeping any analyst-overridden leaf from `existing`."""
    if is_locked(existing):
        return existing
    if isinstance(existing, BaseModel) and isinstance(new, BaseModel) and type(existing) is type(new):
        for f in type(new).model_fields:
            setattr(new, f, merge_preserving_overrides(getattr(existing, f), getattr(new, f)))
        return new
    if isinstance(existing, dict) and isinstance(new, dict):
        out = dict(new)
        for k, v in existing.items():
            if k in out:
                out[k] = merge_preserving_overrides(v, out[k])
            elif is_locked(v):
                out[k] = v
        return out
    if isinstance(existing, list) and isinstance(new, list):
        locked = [x for x in existing if is_locked(x)]
        locked_ids = {getattr(x, "id", None) for x in locked} - {None}
        return locked + [x for x in new if getattr(x, "id", None) not in locked_ids]
    return new


# --------------------------------------------------------------------------- answers

_MONTHS = {"jan": 1, "feb": 2, "mar": 3, "apr": 4, "may": 5, "jun": 6,
           "jul": 7, "aug": 8, "sep": 9, "oct": 10, "nov": 11, "dec": 12}
_MONTH_NAMES = {i: n for i, n in enumerate(
    ["January", "February", "March", "April", "May", "June",
     "July", "August", "September", "October", "November", "December"], 1)}


def infer_fye_hint(state: DealState) -> str | None:
    """A month-end the statements' period labels look like, for the fiscal-year question. Not a default."""
    import calendar
    labels = list(state.financials.periods_actual) + list(state.financials.periods_estimate)
    for lab in labels:
        s = str(lab)
        m = re.search(r"(20\d{2})-(\d{2})-(\d{2})", s)
        if m and 1 <= int(m.group(2)) <= 12:
            return f"{int(m.group(3))} {_MONTH_NAMES[int(m.group(2))]}"
        m = re.search(r"(\d{1,2})[ -/]([A-Za-z]{3,9})[ -/](20\d{2})", s)
        if m and _MONTHS.get(m.group(2).lower()[:3]):
            mon = _MONTHS[m.group(2).lower()[:3]]
            return f"{int(m.group(1))} {_MONTH_NAMES[mon]}"
        m = re.search(r"([A-Za-z]{3,9})[ -/](20\d{2})", s)
        if m and _MONTHS.get(m.group(1).lower()[:3]):
            mon = _MONTHS[m.group(1).lower()[:3]]
            last = calendar.monthrange(int(m.group(2)), mon)[1]
            return f"{last} {_MONTH_NAMES[mon]}"
    return None


def ensure_fiscal_year_end(state: DealState) -> None:
    """Store a year-end the uploaded statements show. Ask only when none of them does.

    A value already on the deal (typed with `--fye`, or answered) is left as it is.
    """
    if state.deal.fiscal_year_end:
        state.questions = [q for q in state.questions
                           if q.answer or q.field_path != "deal.fiscal_year_end"]
        return
    from ppa.orchestrator.fye import year_end_from_uploads
    derived = year_end_from_uploads(state)
    if derived:
        state.deal.fiscal_year_end = derived
        state.questions = [q for q in state.questions
                           if q.answer or q.field_path != "deal.fiscal_year_end"]
        return
    if any(q.field_path == "deal.fiscal_year_end" and not q.answer for q in state.questions):
        return
    hint = infer_fye_hint(state)
    text = "What is the fiscal year-end? Enter it as MM-DD."
    if hint:
        text += f" The statements' period labels look like {hint}."
    state.questions.append(Question(
        id="deal:fiscal_year_end", agent="data_entry", field_path="deal.fiscal_year_end",
        text=text))


def parse_fye(answer: str) -> str:
    """MM-DD, a real calendar day (29 February is accepted). Raises ValueError otherwise."""
    mmdd = answer.strip()
    if not re.fullmatch(r"(0[1-9]|1[0-2])-(0[1-9]|[12]\d|3[01])", mmdd):
        raise ValueError("fiscal year-end must be MM-DD")
    datetime.strptime(f"2024-{mmdd}", "%Y-%m-%d")
    return mmdd


def apply_answer(state: DealState, question_id: str, answer: str, user: str = "analyst") -> list[str]:
    """Record an analyst's answer on the question (in place). Returns the changed field paths, from which the
    caller works out what to re-run (runner.targets_after_answer). The asking agent reads the answer on its
    next run and writes the value with status "overridden" (method "user" for a mapping), which the
    override-preserving merge then keeps. KeyError for an unknown question id.

    Fiscal year-end has no agent that writes it, so the answer is stored on the deal here. Anything that
    is not MM-DD is refused and the question stays open.
    """
    q = next((q for q in state.questions if q.id == question_id), None)
    if q is None:
        raise KeyError(question_id)
    if q.field_path == "deal.fiscal_year_end":
        state.deal.fiscal_year_end = parse_fye(answer)
    q.answer, q.answered_by = answer, f"user:{user}"
    return [q.field_path]
