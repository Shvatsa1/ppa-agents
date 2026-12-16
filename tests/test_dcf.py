"""DCF tax parsing, the IRR bisection, and what the agent writes. All figures are invented."""
from datetime import date

import pytest
from openpyxl import Workbook

from ppa.agents.base import RunContext
from ppa.agents.dcf import tax
from ppa.agents.dcf.agent import DcfAgent
from ppa.agents.dcf.schema import Exposure, LossStatement, RateStatement, TaxFindings
from ppa.agents.dcf.workbook import model_writes
from ppa.excel.links import group_pending, unfilled_upstream
from ppa.excel.solve import solve_irr
from ppa.llm.provider import LLMResult, RawResult
from ppa.orchestrator.step import apply_result
from ppa.state.models import DealMeta, DealState, FileRecord, Question, Val


def _val(number, status="filled"):
    return Val(value=number, set_by="data_entry", status=status,
               sources=[{"file": "synthetic.xlsx", "sheet": "PL", "cell": "C10"}])


def _state(**kwargs):
    deal = kwargs.pop("deal", None) or DealMeta(
        id="t", name="t", valuation_date="2024-06-30", base_unit="INR_mn")
    return DealState(deal=deal, **kwargs)


def _ctx(tmp_path, **options):
    run, uploads = tmp_path / "run", tmp_path / "up"
    run.mkdir(exist_ok=True)
    uploads.mkdir(exist_ok=True)
    return RunContext(deal_id="t", run_ts="ts", run_dir=run, upload_dir=uploads, options=options)


def _book(c70="=100/C56", price=200, growth=0.03, target="=C73-C70"):
    book = Workbook()
    inputs = book.active
    inputs.title = "Inputs_v2"
    dcf = book.create_sheet("DCF")
    dcf["C51"] = growth
    dcf["C56"] = "=Inputs_v2!C118"
    dcf["C70"] = c70
    dcf["C73"] = price
    dcf["L73"] = target
    dcf["J51"] = "=1/(C56-C51)"
    return book


class _LLM:
    def __init__(self, data):
        self.data = data
        self.calls = []

    def complete(self, req):
        self.calls.append(req)
        return LLMResult(data=self.data, raw=RawResult(text="{}"), attempts=1, total_cost_usd=0.0)


def test_parse_rate_and_effective_rate():
    assert tax.parse_rate("25.17%") == pytest.approx(0.2517)
    assert tax.parse_rate("25.17 percent") == pytest.approx(0.2517)
    assert tax.parse_rate("0.22") == pytest.approx(0.22)
    rates = tax.effective_rates({
        "pbt": {"FY23A": _val(100), "FY24A": _val(-5), "FY22A": _val(80)},
        "total_tax": {"FY23A": _val(25), "FY24A": _val(1), "FY22A": _val(16)},
    })
    assert [round(row["rate"], 4) for row in rates] == [0.25, 0.2]


def test_loss_amount_is_negative_in_the_base_unit_and_zero_when_used_up():
    amount, why = tax.parse_loss_amount("INR 12.5 crore", None, "INR_mn")
    assert why == ""
    assert amount == pytest.approx(-125)
    used, _ = tax.parse_loss_amount("The loss was completely utilised", None, "INR_mn")
    assert used == 0
    assert tax.parse_as_of("31 March 2024") == date(2024, 3, 31)
    assert tax.parse_as_of("March 31, 2024") == date(2024, 3, 31)


def test_one_loss_pool_per_jurisdiction_and_a_blend_is_only_shown():
    valuation = date(2024, 6, 30)
    older = {"verified": True, "amount": -100, "as_of": date(2023, 3, 31), "jurisdiction": "India", "kind": "business loss"}
    newer = {"verified": True, "amount": -40, "as_of": date(2024, 3, 31), "jurisdiction": "India", "kind": "unabsorbed depreciation"}
    chosen, reason = tax.choose_loss([older, newer], valuation)
    assert reason == "one"
    assert chosen["amount"] == pytest.approx(-40)
    several, why = tax.choose_loss(
        [newer, {"verified": True, "amount": -10, "as_of": date(2024, 3, 31), "jurisdiction": "United States"}],
        valuation)
    assert several is None and why == "several"
    blend = tax.blend_rate(
        {"India": 0.25, "United States": 0.21},
        {"billing": {"shares": {"INR": {"value": 0.6}, "USD": {"value": 0.4}}}})
    assert blend == pytest.approx(0.25 * 0.6 + 0.21 * 0.4)
    assert tax.blend_rate({"India": 0.25, "United States": 0.21}, {}) is None


def test_adjustment_text_maps_onto_the_seven_columns():
    periods = ["FY27E", "FY28E"]
    parsed = tax.parse_adjustment_text("ESOP cost 12 in FY27E, 10 in FY28E", periods)
    assert parsed["label"] == "ESOP cost"
    assert parsed["by_period"]["FY27E"]["value"] == 12
    assert parsed["by_period"]["FY27E"]["column"] == "D"
    assert parsed["by_period"]["FY28E"]["column"] == "E"
    assert tax.parse_adjustment_text("None", periods) == "none"
    line = tax.exceptional_by_period({"exceptional_items": {"FY27E": _val(-12)}}, periods)
    assert line["FY27E"]["value"] == 12
    crore = _val(2)
    crore.unit = "INR_crore"
    converted = tax.exceptional_by_period(
        {"exceptional_items": {"FY27E": crore, "FY28E": _val(3)}}, periods, "INR_mn")
    assert converted["FY27E"]["value"] == 20
    assert converted["FY27E"]["unit_basis"] == "clear"
    assert converted["FY28E"]["unit_basis"] == "guess"
    foreign = _val(4)
    foreign.unit = "USD_mn"
    skipped = tax.exceptional_by_period({"exceptional_items": {"FY27E": foreign}}, periods, "INR_mn")
    assert skipped["FY27E"]["unit_basis"] == "fx" and skipped["FY27E"]["value"] is None


def test_unfilled_upstream_ignores_zeros_and_can_target_one_cell():
    book = Workbook()
    sheet = book.active
    sheet.title = "T"
    sheet["A1"] = "=B1+C1"
    sheet["B1"] = None
    sheet["C1"] = 0
    other = book.create_sheet("Other")
    other["A1"] = None
    sheet["A2"] = "=Other!A1"
    assert unfilled_upstream(book, {}, "T", "A1") == ["T!B1"]
    assert unfilled_upstream(book, {}, "T", "A2") == ["Other!A1"]
    from ppa.excel.attrition_cr import pending_upstream
    found = pending_upstream(book, {}, "T", ours=(), target="A1")
    assert found["pending"] == ["T!B1"] and found["pass"] is False
    grouped = group_pending(
        [{"sheet": "T", "cell": "B1", "agent": "dcf", "label": None, "template_value": None},
         {"sheet": "T", "cell": "C1", "agent": "dcf", "label": None, "template_value": 0}],
        {("T", "B1")})
    assert grouped == [{"agent": "dcf", "cells": [
        {"sheet": "T", "cell": "B1", "label": None, "template_value": None}]}]


def test_bisection_finds_the_rate_that_clears_the_gap():
    book = _book()
    result = solve_irr(book)
    assert result.status == "solved"
    assert result.method == "calc"
    assert result.value == pytest.approx(0.5, abs=1e-5)
    assert abs(result.residual) <= 1e-7 * 200
    assert book["Inputs_v2"]["C118"].value == pytest.approx(result.value)


def test_irr_stays_pending_without_a_sign_change_or_a_price():
    flat = _book(c70="=1")
    result = solve_irr(flat)
    assert result.status == "pending"
    assert "no sign change" in result.notes
    assert result.f_low is not None and result.f_high is not None
    priced = _book(price=0)
    assert solve_irr(priced).status == "pending"
    blank = _book(growth=None)
    assert any("not a number" in note for note in solve_irr(blank).notes)


def test_unsupported_formula_is_named_and_excel_is_used_only_when_configured(tmp_path, monkeypatch):
    book = _book(target="=EDATE(C56,1)")
    pending = solve_irr(book)
    assert pending.status == "pending"
    assert any("EDATE" in note for note in pending.notes)
    monkeypatch.setattr("ppa.excel.recalc.backend", lambda: "xlwings")
    monkeypatch.setattr("ppa.excel.recalc.available", lambda: True)
    monkeypatch.setattr("ppa.excel.solve._goal_seek", lambda path, target, changing: 0.42)
    solved = solve_irr(_book(target="=EDATE(C56,1)"), save_path=tmp_path / "model.xlsx")
    assert solved.status == "solved" and solved.method == "xlwings" and solved.value == 0.42


def test_workbook_writes_only_confirmed_numbers():
    state = _state()
    state.dcf = {
        "tax_rate": {"value": 0.25, "status": "suggested", "set_by": "dcf", "reasoning": "shown", "sources": []},
        "opening_tax_loss": {"value": -125, "status": "overridden", "set_by": "user:analyst", "sources": []},
        "irr": {"status": "solved", "method": "calc", "value": {
            "value": 0.2, "status": "filled", "set_by": "dcf", "reasoning": "solved so that DCF!L73 = 0",
            "sources": [{"file": "model.xlsx", "sheet": "DCF", "cell": "L73"}]}},
        "adjustments": [{
            "row": 19, "label": "Exceptional items", "status": "overridden",
            "by_period": {"FY27E": {"value": 12, "column": "D", "status": "overridden", "set_by": "user:analyst",
                                    "reasoning": "Named by the consultant.", "sources": []}},
        }],
    }
    cells = {(w.sheet, w.cell): w.value for w in model_writes(state)}
    assert ("Inputs_v2", "C55") not in cells
    assert cells[("DCF", "C93")] == -125
    assert cells[("Inputs_v2", "C118")] == 0.2
    assert cells[("DCF", "D19")] == 12
    from ppa.excel.ownership import OWNERSHIP
    for write in model_writes(state):
        assert OWNERSHIP[(write.sheet, write.cell)] == "dcf"


def test_agent_asks_for_a_rate_and_solves_when_the_chain_is_filled(tmp_path):
    state = _state()
    state.financials.historicals = {
        "pbt": {"FY24A": _val(100)},
        "total_tax": {"FY24A": _val(22)},
    }
    state.financials.periods_estimate = [f"Y{i}" for i in range(7)]
    result = DcfAgent().run(state, _ctx(tmp_path, assembled_wb=_book()))
    apply_result(state, DcfAgent(), result)
    assert state.dcf["tax_rate"]["status"] == "suggested"
    assert state.dcf["tax_rate"]["value"] == pytest.approx(0.22)
    assert state.dcf["irr"]["status"] == "solved"
    assert state.dcf["irr"]["value"]["value"] == pytest.approx(0.5, abs=1e-5)
    assert state.dcf["irr"]["value"]["reasoning"] == "solved so that DCF!L73 = 0"
    ids = {q.id for q in result.questions}
    assert "dcf:tax_rate" in ids
    assert "dcf:projections" not in ids


def test_blank_upstream_input_keeps_the_irr_pending(tmp_path):
    book = _book(c70="=100/C56+Inputs_v2!C55")
    state = _state()
    state.financials.periods_estimate = [f"Y{i}" for i in range(7)]
    result = DcfAgent().run(state, _ctx(tmp_path, assembled_wb=book))
    assert result.updates["dcf"]["irr"]["status"] == "pending"
    missing = next(q for q in result.questions if q.id == "dcf:irr_missing")
    assert "C55" in missing.text


def test_a_confirmed_rate_is_what_gets_written_and_an_override_stops_the_solve(tmp_path):
    state = _state(questions=[Question(
        id="dcf:tax_rate", agent="dcf", field_path="dcf.tax_rate", text="rate",
        answer="25%", answered_by="user:analyst")])
    state.financials.periods_estimate = [f"Y{i}" for i in range(7)]
    result = DcfAgent().run(state, _ctx(tmp_path, assembled_wb=_book()))
    assert result.updates["dcf"]["tax_rate"]["status"] == "overridden"
    assert result.updates["dcf"]["tax_rate"]["value"] == pytest.approx(0.25)
    state.dcf = result.updates["dcf"]
    cells = {(w.sheet, w.cell): w.value for w in model_writes(state)}
    assert cells[("Inputs_v2", "C55")] == pytest.approx(0.25)

    state.dcf["irr"]["value"]["status"] = "overridden"
    state.dcf["irr"]["value"]["value"] = 0.33
    state.dcf["irr"]["value"]["set_by"] = "user:analyst"
    again = DcfAgent().run(state, _ctx(tmp_path, assembled_wb=_book()))
    assert again.updates["dcf"]["irr"]["value"]["value"] == 0.33
    assert any("kept" in note for note in again.notes)


def test_tax_report_quotes_are_checked_and_the_loss_is_only_suggested(tmp_path):
    text = (
        "The statutory corporate tax rate in India is 25.17% for the year.\n"
        "Business loss carried forward of INR 12.5 crore as at 31 March 2024.\n"
        "A tax demand of INR 2 crore is under appeal.\n"
    )
    uploads = tmp_path / "up"
    uploads.mkdir(exist_ok=True)
    (uploads / "note.txt").write_text(text, encoding="utf-8")
    state = _state()
    state.files = [FileRecord(
        name="note.txt", original_name="note.txt", kind="other", size_bytes=len(text), role="tax_report")]
    state.financials.periods_estimate = [f"Y{i}" for i in range(7)]
    findings = TaxFindings(
        rates=[RateStatement(jurisdiction="India", rate_text="25.17%", basis="statutory",
                             quote="The statutory corporate tax rate in India is 25.17% for the year.", page=1)],
        losses=[LossStatement(jurisdiction="India", kind="business loss", amount_text="INR 12.5 crore",
                              as_of_text="31 March 2024",
                              quote="Business loss carried forward of INR 12.5 crore as at 31 March 2024.", page=1)],
        exposures=[Exposure(issue="appeal", amount_text="INR 2 crore",
                            quote="A tax demand of INR 2 crore is under appeal.", page=1)],
    )
    ctx = _ctx(tmp_path, assembled_wb=_book())
    ctx.llm = _LLM(findings)
    result = DcfAgent().run(state, ctx)
    assert ctx.llm.calls and ctx.llm.calls[0].role == "mapping"
    stored = result.updates["dcf"]["tax_findings"]
    assert stored["rates"][0]["verified"] is True
    assert stored["rates"][0]["parsed_rate"] == pytest.approx(0.2517)
    assert result.updates["dcf"]["opening_tax_loss"]["status"] == "suggested"
    assert result.updates["dcf"]["opening_tax_loss"]["value"] == pytest.approx(-125)
    assert any("not entered" in note for note in result.notes)
    assert ("DCF", "C93") not in {(w.sheet, w.cell) for w in model_writes(
        _state(dcf=result.updates["dcf"]))}


def test_no_projections_is_a_blocking_question(tmp_path):
    state = _state()
    result = DcfAgent().run(state, _ctx(tmp_path, assembled_wb=_book()))
    question = next(q for q in result.questions if q.id == "dcf:projections")
    assert question.blocking is True


def test_sign_change_question_shows_both_ends(tmp_path):
    state = _state()
    state.financials.periods_estimate = [f"Y{i}" for i in range(7)]
    result = DcfAgent().run(state, _ctx(tmp_path, assembled_wb=_book(c70="=1")))
    question = next(q for q in result.questions if q.id == "dcf:irr_sign")
    assert "f(" in question.text and "plan supports" in question.text


def test_confirmed_exceptional_items_land_on_the_adjustment_row(tmp_path):
    state = _state(questions=[Question(
        id="dcf:adjustments", agent="dcf", field_path="dcf.adjustments", text="adj",
        answer="Use the projected exceptional items", answered_by="user:analyst")])
    state.financials.periods_estimate = ["FY27E", "FY28E"]
    state.financials.projections = {"exceptional_items": {"FY27E": _val(12), "FY28E": _val(10)}}
    result = DcfAgent().run(state, _ctx(tmp_path, assembled_wb=_book()))
    row = result.updates["dcf"]["adjustments"][0]
    assert row["status"] == "overridden"
    assert row["by_period"]["FY27E"]["column"] == "D"
    state.dcf = result.updates["dcf"]
    cells = {(w.sheet, w.cell): w.value for w in model_writes(state)}
    assert cells[("DCF", "D19")] == 12
    assert cells[("DCF", "E19")] == 10
