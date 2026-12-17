"""The run as a LangGraph graph (CLAUDE.md section 6).

    START → load → <one node per built agent, each after the agents it reads from> → export → ask → END
                ↑                                                                             │
                └─────────────────── resumed with the consultant's answers ───────────────────┘

* An agent starts when every agent it reads from has finished; agents that do not read from each other run side
  by side, up to PPA_PARALLEL_AGENTS at a time (default 3; 1 = one after another).
* Each node hands back only its own part of the deal. `merge_deal` folds the parts together in the graph state,
  and `step.fold` folds each into the saved deal, so agents finishing together never overwrite each other and
  an edit made in the app during a run is kept.
* Nodes come from the active agents in `topo_order`; an agent that is not built gets no node.
* The graph state is the deal: `deal` holds `DealState` as JSON, beside the run's bookkeeping (`run_ts`, `only`).
* Each agent node calls `step.run_step`: the write guard (`WriteViolation`) and the override-preserving merge
  run inside the node, and an agent failure is recorded on its board entry without stopping other branches.
* After every node the deal is saved to the file store as well, so the web app keeps reading it as before.
* `ask` pauses the run with `interrupt()` while any built agent has an unanswered blocking question (none are
  raised now: run_step clears the flag, so only a run paused by an earlier version waits here). It sits after
  `export`, so the workbook (with its placeholders) is written exactly as a run without the pause would write it.
  Resuming reloads the deal from the file store (the analyst may have edited mappings in between), applies any
  answers given with the resume, and re-runs only the agents the answers affect, each in a new run folder.
* Checkpoints go to `checkpoints.saver()`: SQLite today, a hosted store later.

No model calls happen here: agents reach a model through `ctx.llm` (ppa.llm.port.ModelPort).
"""
from __future__ import annotations

import hashlib
import json
import threading
import traceback
from datetime import datetime, timezone
from typing import Annotated, Any, TypedDict

from langgraph.graph import END, START, StateGraph
from langgraph.types import Command, interrupt

from ppa.agents.base import Agent, RunContext
from ppa.orchestrator import checkpoints
from ppa.orchestrator.graph import build_graph, downstream, readers_of, topo_order
from ppa.orchestrator.step import apply_answer, ensure_fiscal_year_end, fold, run_step
from ppa.state import store
from ppa.state.models import AgentState, DealState, RunEvent


PART = "__agent__"               # marks an update that carries one agent's part, not the whole deal


def merge_deal(current: dict[str, Any], update: dict[str, Any]) -> dict[str, Any]:
    """Reducer for the `deal` channel. A whole deal replaces what is there; an agent's part
    ({PART: name, "writes": [...], "deal": {...}}) replaces only its write paths, board entry and questions."""
    if PART not in update:
        return update
    name, new = update[PART], update["deal"]
    out = dict(current)
    for path in update["writes"]:
        *head, last = path.split(".")
        src, dst = new, out
        for p in head:
            src = (src or {}).get(p) or {}
            dst[p] = dict(dst.get(p) or {})            # copy on the way down: `current` is never changed
            dst = dst[p]
        if last in src:
            dst[last] = src[last]
    out["agents"] = {**(out.get("agents") or {}), name: new["agents"][name]}
    out["questions"] = ([q for q in out.get("questions") or [] if q["agent"] != name]
                        + [q for q in new["questions"] if q["agent"] == name])
    return out


class FlowState(TypedDict, total=False):
    deal_id: str
    run_ts: str
    only: list[str] | None       # agents to run; None = all
    deal: Annotated[dict[str, Any], merge_deal]         # DealState as JSON


def new_run_ts() -> str:
    return datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")[:-7] + "Z"


def node_name(agent: str) -> str:
    return f"agent_{agent}"


def built_order(agents: list[Agent]) -> list[str]:
    by_name = {a.name: a for a in agents}
    return [n for n in topo_order(agents) if by_name[n].built]


# --------------------------------------------------------------------------- the graph

def check_one_writer(agents: list[Agent]) -> None:
    """Every state path has at most one writing agent among those that run; a graph that breaks this is never
    built (two agents writing one path would overwrite each other's work in turn)."""
    from ppa.orchestrator.graph import paths_overlap
    built = [a for a in agents if a.built]
    for i, a in enumerate(built):
        for b in built[i + 1:]:
            clash = [(x, y) for x in a.writes for y in b.writes if paths_overlap(x, y)]
            if clash:
                raise ValueError(f"'{a.name}' and '{b.name}' both write {clash[0][0]} / {clash[0][1]}")


def build(agents: list[Agent]) -> StateGraph:
    check_one_writer(agents)
    by_name = {a.name: a for a in agents}
    deps = build_graph(agents)
    order = built_order(agents)

    def load(state: FlowState) -> dict:
        deal_id, only = state["deal_id"], state.get("only")
        run_ts = state.get("run_ts") or new_run_ts()
        from ppa.intake.about import classify_deal
        classify_deal(deal_id)                        # files not recognised yet; held ones wait for the user
        deal = store.load(deal_id)
        from ppa.agents.registry import ACTIVE       # questions/status left by agents no longer in the app
        deal.questions = [q for q in deal.questions if q.agent in ACTIVE or q.agent.startswith("user")]
        ensure_fiscal_year_end(deal)
        deal.agents = {k: v for k, v in deal.agents.items() if k in ACTIVE}
        for n in topo_order(agents):
            if only is None or n in only:
                st = deal.agents.setdefault(n, AgentState())
                st.status = "queued" if by_name[n].built else "not_built"
                if not by_name[n].built:
                    st.notes = [f"Planned for phase {by_name[n].phase}."]
        planned = [n for n in topo_order(agents) if only is None or n in only]
        store.log_event(deal, RunEvent(kind="run_start", message=f"run {run_ts}", data={"agents": planned}))
        store.save(deal)
        from ppa.config import flag
        if flag("EXPORT_EACH_STEP", True):
            # beside the agents, which have files to read first
            _opening[deal_id] = threading.Thread(target=_open_template, args=(deal,), daemon=True)
            _opening[deal_id].start()
        return {"run_ts": run_ts, "deal": _dump(deal)}

    def agent_node(name: str):
        def run(state: FlowState) -> dict:
            only = state.get("only")
            if only is not None and name not in only:
                return {}
            deal_id, agent = state["deal_id"], by_name[name]
            before = DealState.model_validate(state["deal"])
            deal = before.model_copy(deep=True)
            deal.output_workbook = store.load(deal_id).output_workbook   # the statements this run has filled so far
            ctx = _context(deal_id, state["run_ts"], deal)

            def on_event(event: RunEvent, save: bool) -> None:
                store.log_event(deal, event)
                if save:                               # the board: this agent's status only
                    with store.edit(deal_id) as saved:
                        saved.agents[name] = deal.agents[name].model_copy(deep=True)

            run_step(deal, agent, ctx, deps, by_name, on_event)
            with store.edit(deal_id, snapshot_dir=ctx.run_dir) as saved:
                fold(saved, before, deal, agent)
            from ppa.config import flag
            if flag("EXPORT_EACH_STEP", True):
                _into_workbook(deal_id, name, ctx)
            return {"deal": {PART: name, "writes": agent.writes, "deal": _dump(deal)}}
        return run

    def export(state: FlowState) -> dict:
        _writer_done(state["deal_id"])                 # what the writer still holds goes in before the final model
        ctx = _context(state["deal_id"], state["run_ts"], store.load(state["deal_id"]))
        with _export_lock:
            deal = _save_export(state["deal_id"], ctx, export_workbook, export_model)
        if opening := _opening.pop(state["deal_id"], None):
            opening.join()
        _hand_to_workbook(deal, ctx)
        _verify_in_excel(deal, ctx)
        deal = store.load(state["deal_id"])
        store.log_event(deal, RunEvent(kind="run_end", message=f"run {state['run_ts']}"))
        return {"deal": _dump(deal)}

    def ask(state: FlowState) -> Command:
        deal = DealState.model_validate(state["deal"])
        open_q = [q for q in deal.questions if q.blocking and not q.answer and q.agent in order]
        if not open_q:
            return Command(goto=END)
        reply = interrupt({"kind": "questions", "deal_id": state["deal_id"],
                           "questions": [q.model_dump(mode="json") for q in open_q]}) or {}
        # Resumed. The file store is the truth: the analyst may have answered or edited since the pause.
        fresh = store.load(state["deal_id"])
        changed: list[str] = []
        askers: set[str] = set()
        for qid, text in (reply.get("answers") or {}).items():
            paths = apply_answer(fresh, qid, text, reply.get("user") or "analyst")
            q = next(q for q in fresh.questions if q.id == qid)
            store.log_event(fresh, RunEvent(kind="answer", agent=q.agent, message=q.text[:120],
                                            data={"question_id": qid, "answer": text}))
            changed += paths
            askers.add(q.agent)
        store.save(fresh)
        only = reply.get("only", "answers" if askers else None)
        if only == "answers":
            only = sorted(downstream(agents, askers | readers_of(agents, changed)))
        return Command(goto="load", update={"only": list(only) if only is not None else None,
                                            "run_ts": new_run_ts(), "deal": _dump(fresh)})

    g = StateGraph(FlowState)
    g.add_node("load", load)
    for name in order:
        g.add_node(node_name(name), agent_node(name))
    g.add_node("export", export)
    g.add_node("ask", ask, destinations=("load", END))
    g.add_edge(START, "load")
    feeds: set[str] = set()                            # agents another agent waits for
    for name in order:
        ups = [u for u in order if u in deps[name]]
        feeds.update(ups)
        g.add_edge([node_name(u) for u in ups] or "load", node_name(name))
    last = [node_name(n) for n in order if n not in feeds]
    g.add_edge(last or "load", "export")
    g.add_edge("export", "ask")
    return g


def parallel_agents() -> int:
    from ppa.config import setting
    try:
        return max(1, int(setting("PPA_PARALLEL_AGENTS", "3") or 3))
    except ValueError:
        return 3


# --------------------------------------------------------------------------- running it

def compiled(agents: list[Agent]):
    return build(agents).compile(checkpointer=checkpoints.saver())


def _pointer(deal_id: str):
    return store.deal_dir(deal_id) / "graph_thread.json"


def waiting_thread(deal_id: str, agents: list[Agent]) -> str | None:
    """The thread of this deal's run paused at `ask`, if its nodes match the current graph."""
    p = _pointer(deal_id)
    if not p.exists():
        return None
    try:
        rec = json.loads(p.read_text(encoding="utf-8"))
    except ValueError:
        return None
    if not rec.get("waiting") or rec.get("nodes") != built_order(agents):
        return None
    snap = compiled(agents).get_state({"configurable": {"thread_id": rec["thread_id"]}})
    return rec["thread_id"] if "ask" in (snap.next or ()) else None


def run(deal_id: str, only: set[str] | None, agents: list[Agent], resume: dict | None = None) -> DealState:
    """Run the graph for one deal. A paused run is resumed (with `resume`'s answers, or with `only`) rather
    than abandoned; otherwise a new thread starts. Returns the deal as saved in the file store."""
    graph = compiled(agents)
    thread = waiting_thread(deal_id, agents)
    if thread:
        payload = dict(resume or {})
        if "only" not in payload and not payload.get("answers"):
            payload["only"] = sorted(only) if only is not None else None
        arg: Any = Command(resume=payload)
    else:
        if resume and resume.get("answers"):          # nothing paused: record the answers, then run what they affect
            changed: list[str] = []
            askers: set[str] = set()
            with store.edit(deal_id) as deal:
                for qid, text in resume["answers"].items():
                    changed += apply_answer(deal, qid, text, resume.get("user") or "analyst")
                    q = next(q for q in deal.questions if q.id == qid)
                    askers.add(q.agent)
                    store.log_event(deal, RunEvent(kind="answer", agent=q.agent, message=q.text[:120],
                                                   data={"question_id": qid, "answer": text}))
            if only is None:
                only = downstream(agents, askers | readers_of(agents, changed))
        thread = f"{deal_id}:{new_run_ts()}"
        arg = {"deal_id": deal_id, "only": sorted(only) if only is not None else None, "run_ts": "", "deal": {}}
    cfg = {"configurable": {"thread_id": thread}, "recursion_limit": 100,
           "max_concurrency": parallel_agents()}
    graph.invoke(arg, cfg)
    waiting = "ask" in (graph.get_state(cfg).next or ())
    _pointer(deal_id).parent.mkdir(parents=True, exist_ok=True)
    _pointer(deal_id).write_text(json.dumps({"thread_id": thread, "waiting": waiting,
                                             "nodes": built_order(agents)}), encoding="utf-8")
    return store.load(deal_id)


# --------------------------------------------------------------------------- node helpers

def _dump(deal: DealState) -> dict:
    return deal.model_dump(mode="json")


def _context(deal_id: str, run_ts: str, deal: DealState) -> RunContext:
    ctx = RunContext(deal_id=deal_id, run_ts=run_ts, run_dir=store.deal_dir(deal_id) / run_ts,
                     upload_dir=store.upload_dir(deal_id))
    ctx.llm = LazyLLM(lambda rec: store.log_event(deal, RunEvent(
        kind="llm_call", agent=rec.get("agent"), message=rec.get("purpose", ""), data=rec)))
    return ctx


_export_lock = threading.Lock()        # one workbook write at a time (they share the run's files)


def _save_export(deal_id: str, ctx: RunContext, *writers) -> DealState:
    """Write workbooks from the deal as saved now, and record only what the export reports."""
    deal = store.load(deal_id)
    for write in writers:
        write(deal, ctx)
    with store.edit(deal_id, snapshot_dir=ctx.run_dir) as saved:
        saved.output_workbook, saved.output_report = deal.output_workbook, deal.output_report
        saved.financials.tallies = deal.financials.tallies
        saved.financials.closing_balance_sheet = deal.financials.closing_balance_sheet
    return store.load(deal_id)


def _read_json(path) -> dict:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def _statements_key(state: DealState) -> str:
    """Everything the statement workbook is made from, in one short value."""
    from ppa.excel.writer import _effective_date
    fin = state.financials.model_dump(mode="json", exclude={"tallies", "closing_balance_sheet"})
    files = [(f.name, f.original_name, f.role) for f in state.files]
    analyst = [[e.model_dump(mode="json") for e in state.figure_edits],
               [a.model_dump(mode="json", exclude={"at"}) for a in state.accepted_checks]]
    return hashlib.sha256(json.dumps([fin, state.deal.model_dump(mode="json"), _effective_date(state), files, analyst,
                                      WRITER],
                                     sort_keys=True, default=str).encode()).hexdigest()


WRITER = 2             # raise it when the statement workbook is written differently


def export_workbook(state: DealState, ctx: RunContext) -> None:
    """Write the FSA workbook after every run that has something to write."""
    if not (state.financials.historicals or state.financials.projections or state.consideration.items):
        return
    key = _statements_key(state)
    last = _read_json(store.deal_dir(state.deal.id) / "statements.json")
    if last.get("key") == key and (store.deal_dir(state.deal.id) / last["path"]).is_file():
        state.output_workbook, state.output_report = last["path"], dict(last["report"])
        state.financials.tallies, state.financials.closing_balance_sheet = last["tallies"], last["closing"]
        return                                         # the same statements: the file already written stands
    try:
        from ppa.excel.writer import export
        out = ctx.outputs.path("output.xlsx")
        report = export(state, ctx.upload_dir, out)
        from ppa.orchestrator.runner import CELL_INDEX
        ctx.outputs.path(CELL_INDEX).write_text(json.dumps(report.index), encoding="utf-8")
        state.output_workbook = f"{ctx.run_ts}/output.xlsx"
        state.output_report = {"summary": report.summary(), "template": report.template,
                               "written": report.written, "placeholders": report.placeholders,
                               "skipped_formula": report.skipped_formula, "unplaced": report.unplaced,
                               "renamed": report.renamed, "year_cell": report.year_cell, "notes": report.notes,
                               "completed": report.completed, "links": report.links}
        (store.deal_dir(state.deal.id) / "statements.json").write_text(json.dumps(
            {"key": key, "path": state.output_workbook, "report": state.output_report,
             "tallies": state.financials.tallies, "closing": state.financials.closing_balance_sheet},
            ensure_ascii=False, default=str), encoding="utf-8")
        store.log_event(state, RunEvent(kind="info", message=report.summary()))
    except Exception as exc:
        store.log_event(state, RunEvent(kind="agent_error", agent="excel_writer",
                                        message=f"workbook export failed: {type(exc).__name__}: {exc}",
                                        data={"traceback": traceback.format_exc()[-2000:]}))


def export_model(state: DealState, ctx: RunContext) -> None:
    """Export a full model with the inputs available for this run."""
    cr = (state.intangibles or {}).get("customer_relationships") or {}
    awaiting_attrition = not cr.get("customers")
    state.output_report = {**(state.output_report or {}), "model": {}}
    try:
        from ppa.excel.model import write_model
        report = write_model(state, ctx, include_attrition=not awaiting_attrition)
        state.output_report = {**(state.output_report or {}), "model": report}
        store.log_event(state, RunEvent(kind="info", agent="customer_relationships",
                                        message=f"Full model written: {report['path']}", data=report))
    except Exception as exc:
        store.log_event(state, RunEvent(kind="agent_error", agent="excel_writer",
                                        message=f"model export failed: {type(exc).__name__}: {exc}",
                                        data={"traceback": traceback.format_exc()[-2000:]}))


_opening: dict[str, threading.Thread] = {}


def _open_template(deal: DealState) -> None:
    """The first run starts with GT's linked template already open; agents fill it in."""
    try:
        from ppa.workbook.update import open_template
        open_template(deal)
    except Exception as exc:
        store.log_event(deal, RunEvent(kind="agent_error", agent="excel_writer",
                                       message=f"template not opened: {type(exc).__name__}: {exc}",
                                       data={"traceback": traceback.format_exc()[-2000:]}))


# agents whose result changes the rows or sheets of the workbook, not only the figures in GT's cells
SHAPES_WORKBOOK = ("data_entry", "customer_relationships")


def _into_workbook(deal_id: str, name: str, ctx: RunContext) -> None:
    """One agent's result goes to the case's workbook. Agents never write the workbook themselves and never wait
    for it: the deal's writer (below) puts the result in, one write at a time. The one exception is data entry's
    statement workbook, which the agents after it read (the IRR is solved on it): it is written here, before they
    start."""
    from ppa.workbook import store as books
    if name == "data_entry":
        with _export_lock:
            _save_export(deal_id, ctx, export_workbook)
    if books.building(deal_id):
        _writer_add(deal_id, name, ctx)


# ---------------------------------------------------------------------------------------- the deal's writer
# One writer per deal, during the first build: agents finish in any order and hand over their names; the writer
# takes everything that has arrived and writes it in one pass, so two writes never meet and a slow write never holds
# up an agent. A pass that includes data entry or customer relationships puts the whole workbook together from GT's
# template and everything saved so far (their results bring sheets and rows); any other pass writes only the cells
# of the agents in it. Either way the workbook holds every result saved so far: nothing written earlier drops out.
_writers: dict[str, dict] = {}
_writers_guard = threading.Condition()


def _writer_add(deal_id: str, name: str, ctx: RunContext) -> None:
    with _writers_guard:
        w = _writers.setdefault(deal_id, {"names": set(), "ctx": ctx, "thread": None})
        w["names"].add(name)
        w["ctx"] = ctx
        if w["thread"] is None or not w["thread"].is_alive():
            w["thread"] = threading.Thread(target=_writer_loop, args=(deal_id,), daemon=True,
                                           name=f"ppa-writer-{deal_id}")
            w["thread"].start()


def _writer_loop(deal_id: str) -> None:
    while True:
        with _writers_guard:
            w = _writers.get(deal_id)
            if w is None or not w["names"]:
                if w is not None:
                    w["thread"] = None
                _writers_guard.notify_all()
                return
            names, ctx = set(w["names"]), w["ctx"]
            w["names"].clear()
        _writer_pass(deal_id, names, ctx)


def _writer_pass(deal_id: str, names: set[str], ctx: RunContext) -> None:
    from ppa.workbook import store as books, update
    try:
        with _export_lock:
            if not books.building(deal_id):            # the run has ended: its final model is the workbook
                return
            if names & set(SHAPES_WORKBOOK):
                _hand_to_workbook(_save_export(deal_id, ctx, export_model), ctx, final=False)
            else:
                deal = store.load(deal_id)
                for name in sorted(names):
                    update.cells_written(deal, name)
    except Exception as exc:                           # the end of the run writes the whole workbook in any case
        deal = store.load(deal_id)
        store.log_event(deal, RunEvent(kind="agent_error", agent="excel_writer",
                                       message=f"workbook not updated for {', '.join(sorted(names))}: "
                                               f"{type(exc).__name__}: {exc}",
                                       data={"traceback": traceback.format_exc()[-2000:]}))


def _writer_done(deal_id: str) -> None:
    """Wait until the writer has written everything handed to it."""
    with _writers_guard:
        while (w := _writers.get(deal_id)) is not None and (w["names"] or (w["thread"] is not None
                                                                         and w["thread"].is_alive())):
            _writers_guard.wait(timeout=1.0)
        _writers.pop(deal_id, None)


def _verify_in_excel(deal: DealState, ctx: RunContext) -> None:
    """Recalculate the finished model in desktop Excel and record whether it agrees. The workbook is already open."""
    from ppa.excel import attrition_cr, recalc
    report = (deal.output_report or {}).get("model") or {}
    if recalc.backend() != "xlwings" or not report.get("attrition"):
        return
    try:
        cr = (deal.intangibles or {}).get("customer_relationships") or {}
        found = attrition_cr.verify_model(ctx.run_dir / "model.xlsx", cr)
    except Exception as exc:
        store.log_event(deal, RunEvent(kind="info", agent="excel_writer", message=f"Excel check not run: {exc}"))
        return
    with store.edit(deal.deal.id) as saved:
        if (saved.output_report or {}).get("model"):
            saved.output_report["model"]["verification"] = found


def _hand_to_workbook(deal: DealState, ctx: RunContext, final: bool = True) -> None:
    """The finished model starts the case's workbook, or waits there as an update for the user to accept. During
    the first build the workbook opens as soon as it holds the statements, and fills in as agents finish."""
    out = ctx.run_dir / "model.xlsx"
    if not ((deal.output_report or {}).get("model") and out.exists()):
        return
    try:
        from ppa.workbook.update import model_written
        model_written(deal.deal.id, f"{ctx.run_ts}/model.xlsx", final)
    except Exception as exc:
        store.log_event(deal, RunEvent(kind="agent_error", agent="excel_writer",
                                       message=f"workbook not started: {type(exc).__name__}: {exc}",
                                       data={"traceback": traceback.format_exc()[-2000:]}))


class LazyLLM:
    """Creates the model client on first use, so runs that need no model never require one. Implements
    ppa.llm.port.ModelPort by delegating to ppa.llm.provider.LLMClient (validation, retries, exchange log)."""

    def __init__(self, on_call):
        self._on_call, self._client = on_call, None

    def complete(self, req):
        if self._client is None:
            from ppa.llm.provider import get_client
            self._client = get_client(on_call=self._on_call)
        return self._client.complete(req)
