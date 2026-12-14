"""Part A of consideration at fair value: cells, discount factors, questions. Synthetic amounts only."""
from datetime import date

from ppa.agents.consideration_fv.parsing import (
    nearest_tenor, parse_date, parse_money, pv_factor, quote_in_text, years_between,
)
from ppa.agents.consideration_fv.part_a import AGENT, _to_base, build_part_a, load_settings
from ppa.agents.consideration_fv.part_b import _unit_question
from ppa.excel.contributions import excel_serial
from ppa.state.models import Consideration, ConsiderationItem, DealMeta, DealState, Question, SourceRef, Val

SETTINGS = {
    "fixed_payment_rate": "acquirer_kd", "day_count": 365, "seed": 1,
    "paths": 100, "paths_retry": 200, "se_limit": 0.01, "rho": 1.0,
}


def _src(quote="cash payable at closing", clause="3.1"):
    return SourceRef(file="spa.pdf", page=2, clause=clause, quote=quote)


def _amount(value, unit="INR_mn", confidence="high", status="filled", quote="cash payable at closing"):
    return Val[float](value=value, unit=unit, confidence=confidence, status=status, set_by="spa_reader",
                      sources=[_src(quote)])


def _item(kind, value, due=None, timing=None, **kw):
    return ConsiderationItem(
        type=kind, description=kw.pop("description", kind), amount=_amount(value, **kw),
        timing=timing,
        due_date=Val[str](value=due, status="filled", set_by="spa_reader", sources=[_src()]) if due else None)


def _state(items, questions=None, **deal):
    meta = dict(id="t", name="Acme Components", valuation_date="2024-03-31", currency="INR", base_unit="INR_mn")
    meta.update(deal)
    return DealState(
        deal=DealMeta(**meta),
        consideration=Consideration(
            items=items,
            closing_date=Val[str](value="2024-03-31", status="filled", confidence="high", set_by="spa_reader",
                                  sources=[_src("closing on 31 March 2024", "2.1")])),
        questions=questions or [])


def _kd(text="0.10, 0.11, 0.12"):
    return Question(id=f"{AGENT}:acquirer_kd", agent=AGENT, field_path="consideration_fv.acquirer_kd",
                    text="Acquirer pre-tax cost of debt for tenors of 1, 2 and 3 years.", answer=text)


def _cell(rows, sheet, cell):
    found = [r for r in rows if r["sheet"] == sheet and r["cell"] == cell]
    assert len(found) == 1, (sheet, cell, [(r["sheet"], r["cell"]) for r in rows])
    return found[0]["value"]["value"]


def test_discount_helpers():
    assert pv_factor(0.10, 1) == 1 / 1.10
    assert pv_factor(0.10, 0) == 1
    assert nearest_tenor([0.1, 0.2, 0.3], 1.4) == (0.1, 1)
    assert nearest_tenor([0.1, 0.2, 0.3], 1.6) == (0.2, 2)
    assert nearest_tenor([None, None, None], 1) == (None, None)
    assert years_between(date(2024, 3, 31), date(2025, 3, 31)) == 1
    assert parse_date("01/02/2024") is None
    assert parse_date("31 March 2026") == date(2026, 3, 31)
    assert quote_in_text("cash payable at closing", "The cash payable at closing is stated here.")
    money = parse_money("INR 2 million", "INR", "INR_mn")
    assert money["ok"] and money["value"] == 2 and not money["fx"]


def test_cash_holdback_and_deferred_are_discounted_at_the_nearest_tenor():
    state = _state([
        _item("cash_at_close", 400),
        _item("cash_at_close", 100),
        _item("escrow_holdback", 80, due="2025-03-31"),
        _item("deferred", 150, due="2026-03-31"),
    ], questions=[_kd()])
    out = build_part_a(state, [None, None, None], [None, None, None], SETTINGS)
    assert _cell(out["rows"], "Inputs_v2", "C157") == 500
    assert _cell(out["rows"], "Inputs_v2", "C158") == 80
    assert _cell(out["rows"], "Consideration", "C51") == excel_serial(date(2025, 3, 31))
    assert _cell(out["rows"], "Consideration", "F51") == round(1 / 1.10, 6)
    assert _cell(out["rows"], "Consideration", "H25") == round(150 / 1.11 ** 2, 6)
    assert _cell(out["rows"], "Consideration", "D25") == excel_serial(date(2026, 3, 31))
    assert _cell(out["rows"], "Consideration", "C50") == excel_serial(date(2024, 3, 31))
    assert out["pieces"]["upfront"] == 500
    assert out["pieces"]["holdback_1"] == 80 / 1.10
    assert "deferred" in out["pieces"]


def test_low_confidence_is_not_written_until_confirmed():
    state = _state([_item("cash_at_close", 10, confidence="low")])
    out = build_part_a(state, [None, None, None], [None, None, None], SETTINGS)
    assert not any(r["cell"] == "C157" for r in out["rows"])
    assert any(q.id == f"{AGENT}:confirm:0" for q in out["questions"])

    state.questions.append(Question(
        id=f"{AGENT}:confirm:0", agent=AGENT, field_path="consideration.items[0]",
        text="Confirm", answer="Confirm"))
    out = build_part_a(state, [None, None, None], [None, None, None], SETTINGS)
    assert _cell(out["rows"], "Inputs_v2", "C157") == 10
    assert next(r for r in out["rows"] if r["cell"] == "C157")["value"]["status"] == "filled"


def test_no_spa_asks_the_price_and_the_answer_is_overridden():
    state = _state([])
    out = build_part_a(state, [None, None, None], [None, None, None], SETTINGS)
    assert any(q.id == f"{AGENT}:price_at_closing" and q.blocking for q in out["questions"])
    assert not any(r["cell"] == "C157" for r in out["rows"])

    state.questions.append(Question(
        id=f"{AGENT}:price_at_closing", agent=AGENT, field_path="consideration_fv.mapping",
        text="Price paid at closing", answer="250 2024-06-30", blocking=True))
    out = build_part_a(state, [None, None, None], [None, None, None], SETTINGS)
    row = next(r for r in out["rows"] if r["cell"] == "C157")
    assert row["value"]["value"] == 250 and row["value"]["status"] == "overridden"
    assert _cell(out["rows"], "Consideration", "C50") == excel_serial(date(2024, 6, 30))


def test_third_holdback_and_equity_and_fx_are_questions():
    state = _state([
        _item("escrow_holdback", 1, due="2025-03-31"),
        _item("escrow_holdback", 2, due="2026-03-31"),
        _item("escrow_holdback", 3, due="2027-03-31"),
        _item("equity_issued", 10),
        _item("cash_at_close", 1_000_000, unit="USD"),
    ], questions=[_kd()])
    out = build_part_a(state, [None, None, None], [None, None, None], SETTINGS)
    assert _cell(out["rows"], "Inputs_v2", "C158") == 1
    assert _cell(out["rows"], "Inputs_v2", "C159") == 2
    assert not any(r["cell"] == "C81" for r in out["rows"])
    assert not any(r["value"]["value"] == 1_000_000 for r in out["rows"])
    ids = {q.id for q in out["questions"]}
    assert f"{AGENT}:extra_holdbacks" in ids
    assert f"{AGENT}:equity:3" in ids
    assert f"{AGENT}:fx:4" in ids


def test_final_working_capital_true_up_is_signed_and_a_peg_is_not_written():
    state = _state([_item("cash_at_close", 10)], questions=[_kd()])
    state.consideration.adjustments = [{
        "kind": "working_capital",
        "description": "final working capital true-up payable INR 2 million",
    }]
    out = build_part_a(state, [None, None, None], [None, None, None], SETTINGS)
    assert _cell(out["rows"], "Inputs_v2", "C85") == -2

    state.consideration.adjustments = []
    state.consideration.working_capital_peg = {"text": "target working capital INR 10 million"}
    out = build_part_a(state, [None, None, None], [None, None, None], SETTINGS)
    assert not any(r["cell"] == "C85" for r in out["rows"])
    assert any(q.id == f"{AGENT}:wc_trueup" for q in out["questions"])


def test_a_stated_crore_amount_is_converted_and_a_bare_number_is_asked():
    assert _to_base(2, "INR_crore", "INR_mn") == (20.0, "INR_mn")
    assert _to_base(2, "USD_mn", "INR_mn") == (2, "USD_mn")
    question = _unit_question([{"bare": True, "quotes": [{"file": "exhibit.pdf"}]}])
    assert question is not None and not question.blocking
    assert question.text == "What unit are the figures in exhibit.pdf in? No unit caption was found."
    assert _unit_question([{"bare": False, "quotes": []}]) is None


def test_settings_default_to_acquirer_cost_of_debt():
    assert load_settings()["fixed_payment_rate"] == "acquirer_kd"
    assert load_settings()["seed"] == 20261213
