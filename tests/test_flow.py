"""The run as a LangGraph graph (ppa/orchestrator/flow.py): Nishant's invariants as tests.

| Invariant                            | Test                                                        |
|--------------------------------------|-------------------------------------------------------------|
| Node order = reads/writes order      | test_nodes_follow_the_dependency_order                      |
| An agent writes only its own paths   | test_write_outside_writes_fails_the_step_and_is_not_kept    |
| One writer per path                  | test_two_writers_of_one_path_stop_the_graph_being_built     |
| Provenance on every value            | test_value_without_source_or_reasoning_is_rejected          |
| Questions are asked, not guessed     | test_blocking_question_pauses_then_resume_finishes          |
| Overrides are never overwritten      | test_override_survives_a_rerun                              |
| The model does no arithmetic         | tests/test_reply_schemas.py                                 |
"""
import importlib
import sqlite3

import pytest

from ppa.agents import registry
from ppa.agents.base import Agent, AgentResult
from ppa.agents.registry import active_agents
from ppa.orchestrator import checkpoints, flow, runner
from ppa.orchestrator.graph import topo_order
from ppa.state import store
from ppa.state.models import DealMeta, Question, SourceRef, Val


class Producer(Agent):
    name, title = "prod", "Producer"
    reads, writes = ["files"], ["intangibles.prod"]
    calls = 0
    rerun_value = None            # what a re-run writes over the answered rate

    def run(self, state, ctx):
        type(self).calls += 1
        q = next((q for q in state.questions if q.id == "prod:rate"), None)
        if q and q.answer:
            if self.rerun_value is not None and (state.intangibles.get("prod") or {}).get("rate"):
                return AgentResult(updates={"intangibles.prod": {"rate": Val[float](
                    value=self.rerun_value, status="filled", set_by=self.name, sources=[SourceRef(file="x.xlsx")])}})
            return AgentResult(updates={"intangibles.prod": {"rate": Val[float](
                value=float(q.answer), status="overridden", set_by="user:analyst", reasoning="consultant's answer")}})
        return AgentResult(updates={"intangibles.prod": {}}, questions=[Question(
            id="prod:rate", agent=self.name, field_path="intangibles.prod.rate", text="Rate?", blocking=True)])


class Consumer(Agent):
    name, title = "cons", "Consumer"
    reads, writes, required = ["intangibles.prod"], ["intangibles.cons"], ["intangibles.prod"]
    calls = 0

    def run(self, state, ctx):
        type(self).calls += 1
        rate = state.intangibles["prod"]["rate"]
        rate = rate if isinstance(rate, dict) else rate.model_dump()
        return AgentResult(updates={"intangibles.cons": {"seen": Val[float](
            value=rate["value"], status="filled", set_by=self.name, reasoning="copied from the producer")}})


class Independent(Agent):
    name, title = "indep", "Independent"
    reads, writes = ["files"], ["intangibles.indep"]
    calls = 0

    def run(self, state, ctx):
        type(self).calls += 1
        return AgentResult(updates={"intangibles.indep": {"n": Val[int](
            value=1, status="filled", set_by=self.name, sources=[SourceRef(file="f.xlsx", cell="A1")])}})


class Rogue(Agent):
    name, title = "rogue", "Rogue"
    reads, writes = ["files"], ["intangibles.rogue"]

    def run(self, state, ctx):
        return AgentResult(updates={"intangibles.rogue": {}, "dcf.x": 1})


class Bare(Agent):
    name, title = "bare", "Bare"
    reads, writes = ["files"], ["intangibles.bare"]

    def run(self, state, ctx):
        return AgentResult(updates={"intangibles.bare": {"v": Val[float](value=3.0, status="filled", set_by="bare")}})


@pytest.fixture(autouse=True)
def fakes(monkeypatch):
    monkeypatch.setattr(registry, "ACTIVE", registry.ACTIVE + ("prod", "cons", "indep", "rogue", "bare"))
    for cls in (Producer, Consumer, Independent):
        cls.calls = 0
    Producer.rerun_value = None


def _deal(deal_id: str) -> str:
    store.create_deal(DealMeta(id=deal_id, name=deal_id))
    return deal_id


def _snapshot(deal_id, agents):
    thread = flow.waiting_thread(deal_id, agents)
    return thread, flow.compiled(agents).get_state({"configurable": {"thread_id": thread}}) if thread else None


def test_nodes_follow_the_dependency_order():
    agents = active_agents()
    nodes = [n for n in flow.build(agents).nodes if n not in ("__start__",)]
    built = [n for n in topo_order(agents) if next(a for a in agents if a.name == n).built]
    assert nodes == ["load", *[flow.node_name(n) for n in built], "export", "ask"]
    assert built == ["data_entry", "spa_reader", "customer_relationships", "contributory_assets",
                     "comparables", "customer_contracts", "wacc", "consideration_fv", "dcf"]


def test_wave1_placeholders_stay_unbuilt():
    from ppa.agents.registry import BUILT, PLANNED, all_agents
    assert set(PLANNED).isdisjoint(BUILT)
    agents = {a.name: a for a in all_agents()}
    for name in PLANNED:
        assert name in agents and not agents[name].built


def test_unbuilt_agents_get_no_node():
    from ppa.agents.registry import all_agents
    agents = all_agents()
    nodes = set(flow.build(agents).nodes)
    assert all(flow.node_name(a.name) not in nodes for a in agents if not a.built)
    assert all(flow.node_name(a.name) in nodes for a in agents if a.built)


def test_two_writers_of_one_path_stop_the_graph_being_built():
    class Twin(Independent):
        name = "twin"
    with pytest.raises(ValueError, match="both write"):
        flow.build([Independent(), Twin()])


def test_write_outside_writes_fails_the_step_and_is_not_kept():
    d = _deal("rogue")
    agents = [Rogue(), Independent()]
    state = runner.run_all(d, agents)
    assert state.agents["rogue"].status == "error" and "WriteViolation" in state.agents["rogue"].error
    assert state.agents["indep"].status == "done"                   # other branches continue
    assert state.dcf == {}
    graph = flow.compiled(agents)
    thread = next(iter({c.config["configurable"]["thread_id"] for c in checkpoints.saver().list(None)
                        if c.config["configurable"]["thread_id"].startswith("rogue:")}))
    for snap in graph.get_state_history({"configurable": {"thread_id": thread}}):
        assert not (snap.values.get("deal") or {}).get("dcf"), "a checkpoint holds the foreign write"


def test_value_without_source_or_reasoning_is_rejected():
    d = _deal("bare")
    state = runner.run_all(d, [Bare()])
    assert state.agents["bare"].status == "error" and "ProvenanceViolation" in state.agents["bare"].error
    assert state.intangibles.get("bare") is None


def test_blocking_question_pauses_then_resume_finishes():
    d = _deal("ask")
    agents = [Producer(), Consumer(), Independent()]
    state = runner.run_all(d, agents)
    assert state.agents["prod"].status == "blocked" and state.agents["cons"].status == "blocked"
    assert state.agents["indep"].status == "done"
    thread, snap = _snapshot(d, agents)
    assert thread and snap.next == ("ask",)
    [pause] = [i for t in snap.tasks for i in t.interrupts]
    assert pause.value["kind"] == "questions" and [q["id"] for q in pause.value["questions"]] == ["prod:rate"]
    assert (Producer.calls, Consumer.calls, Independent.calls) == (1, 0, 1)

    state = runner.resume(d, {"prod:rate": "0.2"}, agents=agents)
    assert state.agents["prod"].status == "done" and state.agents["cons"].status == "done"
    assert state.intangibles["prod"]["rate"]["value"] == 0.2 and state.intangibles["prod"]["rate"]["status"] == "overridden"
    assert state.intangibles["cons"]["seen"]["value"] == 0.2
    # the asking agent and its downstream re-ran; the agent finished before the pause did not
    assert (Producer.calls, Consumer.calls, Independent.calls) == (2, 1, 1)
    assert flow.waiting_thread(d, agents) is None
    assert any(e.kind == "answer" for e in store.run_log(d))


def test_answer_from_the_app_continues_the_paused_run():
    d = _deal("app")
    agents = [Producer(), Consumer()]
    runner.run_all(d, agents)
    thread, _ = _snapshot(d, agents)
    changed = runner.answer_question(d, "prod:rate", "0.3")          # what the answer route does
    state = runner._run(d, runner.targets_after_answer("prod", changed, agents), agents)
    assert state.intangibles["cons"]["seen"]["value"] == 0.3
    assert flow.waiting_thread(d, agents) is None
    assert any(c.config["configurable"]["thread_id"] == thread for c in checkpoints.saver().list(None)
               if c.metadata.get("step", 0) > 4)                     # the same thread went on


def test_override_survives_a_rerun():
    d = _deal("ovr")
    agents = [Producer(), Consumer()]
    runner.run_all(d, agents)
    runner.resume(d, {"prod:rate": "0.2"}, agents=agents)
    Producer.rerun_value = 0.9
    state = runner.run_all(d, agents)
    assert state.intangibles["prod"]["rate"]["value"] == 0.2 and state.intangibles["prod"]["rate"]["status"] == "overridden"


def test_checkpoints_go_to_sqlite_under_the_data_folder(tmp_data_dir):
    d = _deal("ckpt")
    runner.run_all(d, [Independent()])
    path = tmp_data_dir / "checkpoints.sqlite"
    assert path.exists()
    with sqlite3.connect(path) as con:
        assert con.execute("select count(*) from checkpoints").fetchone()[0] > 0


def test_memory_checkpointer_is_a_setting(monkeypatch):
    monkeypatch.setenv("PPA_CHECKPOINTER", "memory")
    from langgraph.checkpoint.memory import InMemorySaver
    assert isinstance(checkpoints.saver(), InMemorySaver)
    monkeypatch.setenv("PPA_CHECKPOINTER", "nosuch")
    with pytest.raises(ValueError):
        checkpoints.saver()


def test_answers_without_a_pause_rerun_only_what_they_affect():
    d = _deal("nopause")
    agents = [Producer(), Consumer(), Independent()]
    runner.run_all(d, agents)
    runner.resume(d, {"prod:rate": "0.2"}, agents=agents)          # closes the pause
    assert flow.waiting_thread(d, agents) is None
    before = (Producer.calls, Consumer.calls, Independent.calls)
    state = runner.resume(d, {"prod:rate": "0.4"}, agents=agents)  # nothing paused now
    assert (Producer.calls, Consumer.calls, Independent.calls) == (before[0] + 1, before[1] + 1, before[2])
    answered = next(q for q in state.questions if q.id == "prod:rate")
    assert answered.answer == "0.4"
