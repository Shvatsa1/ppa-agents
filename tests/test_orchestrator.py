import pytest

from ppa.agents.base import Agent, AgentResult
from ppa.agents.registry import all_agents
from ppa.orchestrator import runner
from ppa.orchestrator.graph import build_graph, downstream, topo_order
from ppa.state import store
from ppa.state.models import DealMeta, FileRecord, Question, SheetProfile, SourceRef, Val


def _deal(**files):
    s = store.create_deal(DealMeta(id="t-deal", name="T"))
    return s


def test_registry_graph_matches_spec():
    deps = build_graph(all_agents())
    assert deps["data_entry"] == set() and deps["spa_reader"] == set()
    assert {"data_entry", "spa_reader"} <= deps["identification"]
    # comparables reads financials and the valuation date, so it follows data entry and the SPA reader.
    assert deps["comparables"] == {"data_entry", "spa_reader"}
    assert "comparables" in deps["wacc"]
    assert {"spa_reader", "wacc"} <= deps["consideration_fv"]
    assert {"wacc", "data_entry", "consideration_fv"} <= deps["dcf"]
    assert {"identification", "wacc", "dcf", "rfr"} <= deps["mpeem"]      # brand royalty is a CAC in CR
    assert "mpeem" not in deps["rfr"]
    assert {"fair_value", "mpeem", "rfr", "dcf", "spa_reader", "consideration_fv"} <= deps["assembly"]
    order = topo_order(all_agents())
    assert order.index("comparables") < order.index("wacc") < order.index("consideration_fv") \
        < order.index("dcf") < order.index("rfr") < order.index("mpeem")
    assert order[-1] == "assembly"


def test_downstream_of_data_entry():
    d = downstream(all_agents(), {"data_entry"})
    assert {"data_entry", "customer_relationships", "contributory_assets", "comparables",
            "identification", "fair_value", "customer_contracts", "wacc", "consideration_fv",
            "dcf", "mpeem", "rfr", "assembly"} == d


def test_planned_agents_blocked_and_precheck():
    _deal()
    state = runner.run_all("t-deal")
    assert state.agents["data_entry"].status == "blocked"          # no files yet
    assert "Upload" in state.agents["data_entry"].notes[0]
    assert set(state.agents) == {"data_entry", "customer_relationships", "contributory_assets", "dcf",
                                 "customer_contracts", "comparables", "wacc", "consideration_fv",
                                 "spa_reader"}   # only the active agents run
    assert state.agents["spa_reader"].status == "blocked"                  # no SPA uploaded
    assert state.agents["customer_relationships"].status == "blocked"      # waits for Data Entry


def test_data_entry_blocked_until_client_files():
    _deal()
    with store.edit("t-deal") as s:
        s.files.append(FileRecord(name="spa.pdf", original_name="spa.pdf", kind="pdf", size_bytes=1, role="spa"))
    state = runner.run_agent("t-deal", "data_entry")
    assert state.agents["data_entry"].status == "blocked"


class _Rogue(Agent):
    name, writes, reads = "rogue", ["dcf"], []

    def run(self, state, ctx):
        return AgentResult(updates={"wacc.rate": 0.1})


_SRC = [SourceRef(file="fin.xlsx", sheet="P&L", cell="C5")]   # every written value carries provenance


class _Writer(Agent):
    name, writes, reads = "writer", ["financials"], []

    def run(self, state, ctx):
        return AgentResult(updates={"financials.historicals": {
            "revenue": {"FY24A": Val[float](value=999.0, set_by="writer", status="filled", sources=_SRC),
                        "FY23A": Val[float](value=1.0, set_by="writer", status="filled", sources=_SRC)}}})


def test_write_outside_declared_paths_is_rejected():
    _deal()
    state = runner.run_all("t-deal", agents=[_Rogue()])
    assert state.agents["rogue"].status == "error"
    assert "may not write" in state.agents["rogue"].error


def test_analyst_override_survives_rerun():
    _deal()
    with store.edit("t-deal") as s:
        s.financials.historicals = {"revenue": {"FY24A": Val[float](value=100.0, set_by="user:a",
                                                                    status="overridden")}}
    state = runner.run_all("t-deal", agents=[_Writer()])
    assert state.financials.historicals["revenue"]["FY24A"].value == 100.0
    assert state.financials.historicals["revenue"]["FY23A"].value == 1.0


def test_state_snapshots_per_run():
    _deal()
    state = runner.run_all("t-deal", agents=[_Writer()])
    runs = [p for p in store.deal_dir("t-deal").iterdir() if p.is_dir()]
    assert runs and (runs[0] / "state.json").exists()
    assert (store.deal_dir("t-deal") / "events.jsonl").read_text().count("run_start") == 1


class _Producer(Agent):
    name, title, reads, writes = "prod", "Producer", [], ["wacc"]

    def run(self, state, ctx):
        return AgentResult(updates={"wacc": {"result": 0.14}})


class _Failing(Agent):
    name, title, reads, writes = "opt", "Optional", [], ["fair_value"]

    def precheck(self, state):
        return "nothing uploaded"

    def run(self, state, ctx):  # pragma: no cover
        raise AssertionError


class _Consumer(Agent):
    name, title, reads, writes = "cons", "Consumer", ["wacc", "fair_value"], ["dcf"]
    required = ["wacc"]

    def run(self, state, ctx):
        return AgentResult(updates={"dcf": {"saw_fv": bool(state.fair_value)}})


def test_optional_upstream_does_not_block_required_does():
    _deal()
    state = runner.run_all("t-deal", agents=[_Producer(), _Failing(), _Consumer()])
    assert state.agents["opt"].status == "blocked"
    assert state.agents["cons"].status == "done"            # optional input missing: runs anyway
    assert state.dcf == {"saw_fv": False}

    class _NoProducer(_Producer):
        def run(self, state, ctx):
            return AgentResult(updates={})
    store.save(store.create_deal(DealMeta(id="t-deal2", name="T2")))
    state = runner.run_all("t-deal2", agents=[_NoProducer(), _Failing(), _Consumer()])
    assert state.agents["cons"].status == "blocked"         # required input empty
    assert "Needs wacc from Producer" in state.agents["cons"].notes[0]
