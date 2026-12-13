"""The consideration agent: Part A cells, and an earn-out valued only after the table and the volatility are confirmed."""
from pathlib import Path

from openpyxl import Workbook, load_workbook

from ppa.agents.base import RunContext
from ppa.agents.consideration_fv.agent import ConsiderationFvAgent
from ppa.agents.consideration_fv.schema import PayoffTable, Quote, Tranche
from ppa.agents.consideration_fv.volatility import asset_volatility, growth_volatility
from ppa.agents.consideration_fv.workbook import model_writes
from ppa.excel.attrition_cr import MODEL_TEMPLATE
from ppa.excel.contributions import apply
from ppa.orchestrator.step import unsourced
from ppa.state.models import Consideration, ConsiderationItem, DealMeta, DealState, Question, SourceRef, Val

QUOTE = "the amount increases in a straight line up to the maximum"


class _Llm:
    def __init__(self, tranches):
        self.tranches = tranches
        self.calls = []

    def complete(self, req):
        self.calls.append(req)
        return type("R", (), {"data": PayoffTable(tranches=self.tranches)})()


def _state(items=None, questions=None, terms=None):
    return DealState(
        deal=DealMeta(id="t", name="Acme Components", valuation_date="2024-03-31",
                      currency="INR", base_unit="INR_mn"),
        consideration=Consideration(
            items=items or [],
            earn_out_terms=terms or [],
            closing_date=Val[str](value="2024-03-31", status="filled", confidence="high",
                                  set_by="spa_reader", sources=[SourceRef(file="spa.pdf", clause="2.1",
                                                                          quote="closing on 31 March 2024")])),
        questions=questions or [])


def _cash():
    return ConsiderationItem(
        type="cash_at_close", description="cash",
        amount=Val[float](value=500, unit="INR_mn", status="filled", confidence="high", set_by="spa_reader",
                          sources=[SourceRef(file="spa.pdf", page=2, clause="3.1", quote=QUOTE)]))


def _q(qid, text, answer):
    return Question(id=qid, agent="consideration_fv", field_path="consideration_fv", text=text, answer=answer)


def _ctx(tmp_path, llm=None, model=None):
    run = tmp_path / "run"
    up = tmp_path / "up"
    run.mkdir()
    up.mkdir()
    return RunContext(deal_id="t", run_ts="t", run_dir=run, upload_dir=up, llm=llm,
                      options={"model_path": str(model)} if model else {})


def _model(path: Path):
    wb = Workbook()
    ol = wb.active
    ol.title = "Operational Leverage"
    ol["F10"] = 100
    ol["G10"] = 110
    ol["H10"] = 120
    ol["F18"] = 20
    ol["G18"] = 22
    ol["H18"] = 24
    ol["H28"] = 10
    ol["H29"] = 20
    ew = wb.create_sheet("Earnout")
    for cell in ("D14", "E14", "F14", "D15", "E15", "F15", "D18", "E18", "F18"):
        ew[cell] = 0.04
    for cell in ("D12", "E12", "F12"):
        ew[cell] = 0.08
    wb.save(path)


def _tranche(**kw):
    base = dict(
        tranche_id="SG1-Y1-revenue", seller_group="1", kind="annual", metric="revenue",
        period_start_text="1 April 2024", period_end_text="31 March 2025",
        payment_date_text="31 March 2025", target_text="INR 100 million",
        threshold_text="INR 80 million",
        payout_rule="linear_between_threshold_and_target",
        payout_rule_text=QUOTE, max_amount_text="INR 10 million",
        quotes=[Quote(clause="4.2", page=4, quote=QUOTE)])
    base.update(kw)
    return Tranche(**base)


def _cell(payload, sheet, cell):
    row = payload["cells"][f"{sheet}!{cell}"]
    return row["value"]["value"]


def test_price_question_when_there_is_no_agreement(tmp_path):
    state = _state()
    result = ConsiderationFvAgent().run(state, _ctx(tmp_path))
    assert any(q.id == "consideration_fv:price_at_closing" and q.blocking for q in result.questions)
    assert "Inputs_v2!C157" not in result.updates["consideration_fv"]["cells"]
    assert unsourced(result.updates["consideration_fv"]) == []


def test_confirmed_earnout_is_the_closed_form_payoff(tmp_path):
    terms = [{"metric": "revenue", "payout_formula_text": QUOTE,
              "source": {"file": "spa.pdf", "page": 4, "quote": QUOTE}}]
    state = _state(
        [_cash()], terms=terms,
        questions=[
            _q("consideration_fv:acquirer_kd", "kd", "0.08, 0.08, 0.08"),
            _q("consideration_fv:payoff_table", "table", "Confirm"),
            _q("consideration_fv:volatility", "vol", "0"),
            _q("consideration_fv:fixed_cost", "fixed", "0.40"),
        ])
    model = tmp_path / "model.xlsx"
    _model(model)
    llm = _Llm([_tranche()])
    result = ConsiderationFvAgent().run(state, _ctx(tmp_path, llm, model))
    assert llm.calls and llm.calls[0].role == "judgement"
    fv = result.updates["consideration_fv"]
    assert unsourced(fv) == []
    assert _cell(fv, "Inputs_v2", "C157") == 500
    assert _cell(fv, "Inputs_v2", "C128") == 100
    assert _cell(fv, "Inputs_v2", "C134") == 10
    assert _cell(fv, "Inputs_v2", "C125") == 0.40
    assert _cell(fv, "Inputs_v2", "C163") == 0.08
    assert _cell(fv, "Consideration", "H24") == round(10 / 1.08, 6)
    assert fv["simulation"]["sigma_revenue"] == 0
    assert fv["simulation"]["results"]["SG1-Y1-revenue"]["valued"]
    assert fv["total"]["value"] == fv["total_fair_value"]["value"]
    assert fv["checks"][0]["status"] == "not_calculated"

    wb = load_workbook(MODEL_TEMPLATE)
    try:
        report = apply(wb, model_writes(type("S", (), {"consideration_fv": fv})()), wb)
    finally:
        wb.close()
    assert not report.refused_formula and not report.refused_not_owned
    written = {(r["sheet"], r["cell"]) for r in report.written}
    assert ("Consideration", "H24") in written
    assert ("Inputs_v2", "C157") in written


def test_unconfirmed_table_writes_no_earnout_fair_value(tmp_path):
    state = _state(terms=[{"payout_formula_text": QUOTE}])
    result = ConsiderationFvAgent().run(state, _ctx(tmp_path, _Llm([_tranche()])))
    cells = result.updates["consideration_fv"]["cells"]
    assert "Consideration!H24" not in cells
    assert any(q.id == "consideration_fv:payoff_table" and q.blocking for q in result.questions)


def test_other_rule_is_not_valued(tmp_path):
    state = _state(
        terms=[{"payout_formula_text": QUOTE}],
        questions=[
            _q("consideration_fv:acquirer_kd", "kd", "0.08, 0.08, 0.08"),
            _q("consideration_fv:payoff_table", "table", "Confirm"),
            _q("consideration_fv:volatility", "vol", "0.2"),
            _q("consideration_fv:fixed_cost", "fixed", "0.4"),
        ])
    model = tmp_path / "model.xlsx"
    _model(model)
    tranche = _tranche(payout_rule="other", tranche_id="SG1-Y1-other")
    result = ConsiderationFvAgent().run(state, _ctx(tmp_path, _Llm([tranche]), model))
    assert "Consideration!H24" not in result.updates["consideration_fv"]["cells"]
    assert any(q.id == "consideration_fv:tranche:SG1-Y1-other" for q in result.questions)


def test_volatility_indications_are_computed_not_guessed():
    # Five years, constant 10% growth: log volatility is zero. Four changes need five points.
    assert growth_volatility([100, 110, 121, 133.1, 146.41]) == 0 or abs(
        growth_volatility([100, 110, 121, 133.1, 146.41])) < 1e-9
    assert growth_volatility([100, 110, 121]) is None
    # Weekly sigma 0.02, D/E = 1 → E/(D+E) = 0.5, annualised.
    assert abs(asset_volatility(0.02, 1.0) - 0.02 * (52 ** 0.5) * 0.5) < 1e-12


def test_workbook_writes_nothing_until_there_is_state():
    assert model_writes(type("S", (), {"consideration_fv": {}})()) == []
    assert model_writes(DealState(deal=DealMeta(id="t", name="t"))) == []
