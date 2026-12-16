"""run_step / apply_result: one agent step without any saving (ppa/orchestrator/step.py)."""
from pathlib import Path

import pytest

from ppa.agents.base import Agent, AgentResult, RunContext
from ppa.orchestrator.step import WriteViolation, apply_result, run_step
from ppa.state.models import DealMeta, DealState, Question, SourceRef, Val


class _Fake(Agent):
    name, title = "fake", "Fake"
    reads, writes = ["files"], ["intangibles.fake"]

    def __init__(self, result: AgentResult):
        self._result = result

    def run(self, state, ctx):
        return self._result


def _state() -> DealState:
    return DealState(deal=DealMeta(id="t", name="t"))


def _ctx(tmp_path: Path) -> RunContext:
    return RunContext(deal_id="t", run_ts="r", run_dir=tmp_path / "r", upload_dir=tmp_path / "u")


def test_write_outside_writes_is_rejected_and_nothing_is_written():
    state = _state()
    agent = _Fake(AgentResult(updates={"intangibles.fake": {"a": 1}, "dcf.x": 1}))
    with pytest.raises(WriteViolation):
        apply_result(state, agent, agent._result)
    assert state.intangibles == {} and state.dcf == {}


def test_run_step_records_error_and_emits_events(tmp_path):
    state, events = _state(), []
    agent = _Fake(AgentResult(updates={"dcf.x": 1}))
    out = run_step(state, agent, _ctx(tmp_path), {"fake": set()}, {"fake": agent},
                   lambda e, save: events.append((e.kind, save)))
    assert out.status == "error" and "WriteViolation" in out.error
    assert state.agents["fake"].status == "error" and state.dcf == {}
    assert events == [("agent_start", True), ("agent_error", False)]


def test_override_survives_a_rerun(tmp_path):
    state = _state()
    src = [SourceRef(file="f.xlsx", cell="B2")]
    state.intangibles["fake"] = {"rate": Val[float](value=0.2, status="overridden", set_by="user:a", sources=src)}
    agent = _Fake(AgentResult(updates={"intangibles.fake": {
        "rate": Val[float](value=0.5, status="filled", set_by="fake", sources=src)}}))
    assert run_step(state, agent, _ctx(tmp_path), {"fake": set()}, {"fake": agent}).status == "done"
    assert state.intangibles["fake"]["rate"].value == 0.2


def test_a_question_never_blocks_the_step(tmp_path):
    """An agent that asks and writes something is done; one that asks and writes nothing shows as blocked.
    Either way the question is stored as non-blocking, so it gates nothing downstream."""
    src = [SourceRef(file="f.xlsx", cell="B2")]
    for updates, status in (({"intangibles.fake": {"rate": Val[float](value=0.1, status="filled", set_by="fake",
                                                                      sources=src)}}, "done"),
                            ({"intangibles.fake": {}}, "blocked")):
        state = _state()
        q = Question(id="q1", agent="fake", field_path="intangibles.fake", text="?", blocking=True)
        agent = _Fake(AgentResult(updates=updates, questions=[q]))
        assert run_step(state, agent, _ctx(tmp_path), {"fake": set()}, {"fake": agent}).status == status
        assert [(x.id, x.blocking, x.answer) for x in state.questions] == [("q1", False, None)]


def test_apply_answer_records_and_returns_the_path():
    from ppa.orchestrator.step import apply_answer
    state = _state()
    state.questions = [Question(id="q1", agent="fake", field_path="intangibles.fake.rate", text="?", blocking=True)]
    assert apply_answer(state, "q1", "0.2", "a") == ["intangibles.fake.rate"]
    assert state.questions[0].answer == "0.2" and state.questions[0].answered_by == "user:a"
    with pytest.raises(KeyError):
        apply_answer(state, "nope", "x")


def test_value_needs_a_source_or_a_stated_derivation():
    from ppa.orchestrator.step import ProvenanceViolation, unsourced
    state = _state()
    bare = _Fake(AgentResult(updates={"intangibles.fake": {"r": Val[float](value=1.0, status="filled", set_by="fake")}}))
    with pytest.raises(ProvenanceViolation):
        apply_result(state, bare, bare._result)
    assert state.intangibles == {}
    ok = {"a": Val[float](value=1.0, status="filled", set_by="fake", sources=[SourceRef(file="f", cell="A1")]),
          "b": Val[float](value=2.0, status="filled", set_by="fake", reasoning="sum of a, in Python"),
          "c": Val[float](value=None, status="pending", set_by="fake"),
          "d": {"value": 3.0, "status": "overridden", "set_by": "user:a", "sources": []}}
    assert unsourced(ok) == []
    assert unsourced({"x": [{"value": 1, "status": "suggested", "set_by": "fake", "sources": []}]}) == ["x[0]"]
