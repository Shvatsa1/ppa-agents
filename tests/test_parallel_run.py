"""Agents that do not depend on each other run together, and none overwrites another's work or an edit made in
the app meanwhile. Also: a PDF is read once, a pipeline is not an order book, and the valuation date can be set
on the deal page. Synthetic values only."""
import threading
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.main import app
from ppa.agents import registry
from ppa.agents.base import Agent, AgentResult
from ppa.agents.registry import active_agents
from ppa.intake import pdf_cache, tables
from ppa.intake.classifier import classify_sheet
from ppa.orchestrator import flow, fye, runner
from ppa.state import store
from ppa.state.models import DealMeta, FileRecord, Question, SourceRef, Val


def _val(x, by, status="filled"):
    return Val[float](value=x, status=status, set_by=by, sources=[SourceRef(file="f.xlsx", cell="A1")])


def _maker(name, meet=None, reads=("files",), during=None):
    class Made(Agent):
        def run(self, state, ctx):
            if meet is not None:
                meet.wait(timeout=20)            # breaks unless the other agent is running at the same time
            if during:
                during()
            return AgentResult(updates={f"intangibles.{self.name}": {"x": _val(1.0, self.name)}},
                               questions=[Question(id=f"{self.name}:q", agent=self.name,
                                                   field_path=f"intangibles.{self.name}.x", text="?")])
    Made.name, Made.title = name, name
    Made.reads, Made.writes = list(reads), [f"intangibles.{name}"]
    return Made()


@pytest.fixture(autouse=True)
def fakes(monkeypatch):
    monkeypatch.setattr(registry, "ACTIVE", registry.ACTIVE + ("pa", "pb", "pc"))


def test_independent_agents_run_together_and_both_results_are_kept():
    store.create_deal(DealMeta(id="par", name="par"))
    meet = threading.Barrier(2)
    agents = [_maker("pa", meet), _maker("pb", meet), _maker("pc", reads=["intangibles.pa", "intangibles.pb"])]
    state = runner.run_all("par", agents)
    assert {n: state.agents[n].status for n in ("pa", "pb", "pc")} == dict.fromkeys(("pa", "pb", "pc"), "done")
    assert all(state.intangibles[n]["x"]["value"] == 1.0 for n in ("pa", "pb", "pc"))
    assert {"pa:q", "pb:q", "pc:q"} <= {q.id for q in state.questions}
    kinds = [(e.kind, e.agent) for e in store.run_log("par") if e.kind in ("agent_start", "agent_end")]
    assert kinds.index(("agent_start", "pc")) > max(kinds.index(("agent_end", "pa")), kinds.index(("agent_end", "pb")))


def test_one_at_a_time_is_still_possible(monkeypatch):
    monkeypatch.setenv("PPA_PARALLEL_AGENTS", "1")
    store.create_deal(DealMeta(id="seq", name="seq"))
    runner.run_all("seq", [_maker("pa"), _maker("pb")])
    kinds = [(e.kind, e.agent) for e in store.run_log("seq") if e.kind in ("agent_start", "agent_end")]
    assert [k for k, _ in kinds] == ["agent_start", "agent_end"] * 2


def test_an_edit_and_an_answer_made_during_the_run_survive_it():
    store.create_deal(DealMeta(id="mid", name="mid"))
    with store.edit("mid") as s:
        s.intangibles["pa"] = {"x": _val(0.5, "pa").model_dump(mode="json")}
        s.questions = [Question(id="pa:q", agent="pa", field_path="intangibles.pa.x", text="?")]

    def analyst():
        with store.edit("mid") as s:
            s.intangibles["pa"]["x"] = _val(7.0, "user:a", "overridden").model_dump(mode="json")
            s.questions[0].answer = "7"
            s.deal.target = "Renamed"
    state = runner.run_all("mid", [_maker("pa", during=analyst)])
    assert state.intangibles["pa"]["x"]["value"] == 7.0 and state.deal.target == "Renamed"
    assert [q.answer for q in state.questions if q.id == "pa:q"] == ["7"]


def test_the_real_agents_start_as_soon_as_what_they_read_is_ready():
    edges = {(e.source, e.target) for e in flow.compiled(active_agents()).get_graph().edges}
    first = {t for s, t in edges if s == "load"}
    assert first == {"agent_data_entry", "agent_spa_reader", "agent_customer_relationships"}
    assert {s for s, t in edges if t == "agent_comparables"} == {"agent_spa_reader"}      # the valuation date
    assert ("agent_comparables", "agent_wacc") in edges


def test_the_year_end_question_is_not_cleared_by_data_entry():
    from ppa.orchestrator.step import apply_result
    s = store.create_deal(DealMeta(id="fye", name="fye"))
    s.questions = [Question(id="deal:fiscal_year_end", agent="pa", field_path="deal.fiscal_year_end", text="?")]
    apply_result(s, _maker("pa"), AgentResult(updates={}))
    assert [q.id for q in s.questions] == ["deal:fiscal_year_end"]


def test_interim_dates_never_outvote_the_annual_reports(tmp_path, monkeypatch):
    assert fye.year_ends_in_text("Half year ended 30 September 2026. Year ended 31 March 2026") == ["03-31"]
    s = store.create_deal(DealMeta(id="votes", name="votes"))
    folder = store.upload_dir("votes")
    folder.mkdir(parents=True, exist_ok=True)
    found = {"ar1.pdf": (["03-31"], []), "ar2.pdf": (["03-31"], []), "q2.pdf": (["09-30"], []), "p.pdf": ([], ["06-30"])}
    for n in found:
        (folder / n).write_bytes(b"x")
    monkeypatch.setattr(fye, "_document_evidence", lambda p: found[Path(p).name])

    def files(*names):
        s.files = [FileRecord(name=n, original_name=n, kind="pdf", size_bytes=1, role="client_data") for n in names]
        return fye.year_end_from_uploads(s)
    assert files("ar1.pdf", "ar2.pdf", "q2.pdf", "p.pdf") == "03-31"
    assert files("ar1.pdf", "q2.pdf") is None                        # a tie is asked, not guessed
    assert files("p.pdf") == "06-30"


def test_a_pdf_is_read_once_and_again_when_it_changes(tmp_path, monkeypatch):
    from ppa.tools.make_synthetic import write_pdf
    pdf = tmp_path / "s.pdf"
    page = ["Balance Sheet as at 31 March 2026", "Rs. in million", "Particulars 31 March 2026 31 March 2025",
            "Trade receivables 120 100", "Share capital 50 50"]
    write_pdf(pdf, [page])
    reads = []
    real = tables._tables_from_pdf
    monkeypatch.setattr(tables, "_tables_from_pdf", lambda *a: reads.append(1) or real(*a))
    fresh = tables.pdf_tables(pdf, "s.pdf")
    again = tables.pdf_tables(pdf, "s.pdf")
    assert fresh and fresh[0].rows and fresh == again == real(pdf, "s.pdf") and len(reads) == 1
    write_pdf(pdf, [page + ["Inventories 7 8"]])
    tables.pdf_tables(pdf, "s.pdf")
    assert len(reads) == 2


def test_a_damaged_cache_entry_is_read_again(tmp_path):
    f = tmp_path / "a.pdf"
    f.write_bytes(b"one")
    assert pdf_cache.cached("t", f, "", (__file__,), lambda: [1]) == [1]
    pdf_cache._file("t", pdf_cache._key("t", f, "", (__file__,))).write_text("{broken", encoding="utf-8")
    assert pdf_cache.cached("t", f, "", (__file__,), lambda: [2]) == [2]


def test_a_pipeline_sheet_is_not_an_order_book():
    texts = ["Prospect", "Stage", "Probability", "Expected TCV", "Not order book"]
    assert classify_sheet("Pipeline (unsigned)", [], texts)[0] == "other"
    assert classify_sheet("Signed OB", [], ["Open order book", "Client"])[0] == "order_book"


def test_the_valuation_date_is_set_on_the_deal_page(monkeypatch):
    store.create_deal(DealMeta(id="vd", name="vd"))
    started = []
    monkeypatch.setattr(runner, "start_run", lambda d, only=None: started.append(only) or True)
    c = TestClient(app)
    page = c.get("/deals/vd/old").text
    assert 'action="/deals/vd/valuation-date"' in page and "Run all agents" in page
    c.post("/deals/vd/valuation-date", data={"valuation_date": "2026-09-30"})
    assert store.load("vd").deal.valuation_date == "2026-09-30" and not started      # nothing has run yet
    with store.edit("vd") as s:
        from ppa.state.models import AgentState
        s.agents["comparables"] = AgentState(status="done", last_run="2026-12-01T00:00:00+00:00")
    c.post("/deals/vd/valuation-date", data={"valuation_date": "2026-10-31"})
    assert started and {"comparables", "wacc", "dcf"} <= started[0] and "data_entry" not in started[0]
    assert c.post("/deals/vd/valuation-date", data={"valuation_date": "soon"}).status_code == 400


def test_total_comprehensive_income_adds_the_profit_line_above_it():
    from ppa.intake.reconcile import source_arithmetic

    def statement(total):
        lines = [("Profit for the year", 100.0, "T"), ("Gain on hedges", -7.0, "B"), ("Translation", 35.0, "B"),
                 ("Income tax on these", 2.0, "B"), ("Remeasurements", 5.0, "A"),
                 ("Other comprehensive income, net of tax", 40.0, "B"), ("Total comprehensive income", total, "B")]
        rows = [tables.SourceRow(key=str(i), label=l, values={"FY26A": v}, cells={}, heading=h)
                for i, (l, v, h) in enumerate(lines)]
        return tables.SourceTable(file="f", sheet="s", page=None, orientation="columns", unit=None,
                                  unit_evidence=None, periods=["FY26A"], rows=rows)
    assert not [c for c in source_arithmetic(statement(140.0), 0.5) if c.status == "fail"]
    assert [c for c in source_arithmetic(statement(190.0), 0.5) if c.status == "fail"]


def test_working_notes_are_not_on_the_agent_board_but_a_blocked_reason_is():
    from ppa.state.models import AgentState
    store.create_deal(DealMeta(id="nt", name="nt"))
    with store.edit("nt") as s:
        s.agents["spa_reader"] = AgentState(status="done", notes=["row 47 not read: working note"])
        s.agents["dcf"] = AgentState(status="blocked", notes=["Reason it could not run.", "second working note"])
    page = TestClient(app).get("/deals/nt/panel/agents").text
    assert "working note" not in page and "Reason it could not run." in page
