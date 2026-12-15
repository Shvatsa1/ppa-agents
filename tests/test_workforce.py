"""Workforce: column matching, pay basis, grade totals, and the agent."""
from datetime import date
from pathlib import Path

from openpyxl import Workbook

from ppa.agents.base import RunContext
from ppa.agents.contributory_assets.agent import ContributoryAssetsAgent, read_back_state
from ppa.agents.contributory_assets.columns import (
    basis_from_header, header_is_usable, match_headers, redacted_columns, score_header,
)
from ppa.agents.contributory_assets.grades import (
    grade_cost, parameter_slots, pay_not_falling, workforce_j14,
)
from ppa.agents.contributory_assets.pay import (
    active_at, currency_for_entity, is_non_employee, within_25,
)
from ppa.agents.contributory_assets.table import parse_date
from ppa.agents.contributory_assets.workbook import model_writes
from ppa.orchestrator.step import apply_result
from ppa.state.models import DealMeta, DealState, FileRecord, SourceRef, Val


def test_headers_match_synonyms_and_a_near_miss_at_90():
    headers = ["Emp. Code", "Designation", "Annual CTC", "Date of Joining", "Employee Name", "Status"]
    matched = match_headers(headers)
    assert matched["employee_id"] == 0
    assert matched["designation"] == 1
    assert matched["annual_pay"] == 2
    assert matched["joining_date"] == 3
    assert matched["status"] == 5
    name_hit = score_header("Employee Name")
    assert name_hit is None or name_hit[0] not in ("designation", "employee_id", "grade")
    assert header_is_usable(matched)
    assert redacted_columns(matched) == {0}


def test_monthly_ctc_is_monthly_not_annual():
    assert basis_from_header("Monthly CTC") == "monthly"
    assert basis_from_header("Cost to Company") == "annual"
    assert basis_from_header("Salary") is None


def test_a_name_column_does_not_count_as_a_usable_table():
    assert not header_is_usable(match_headers(["Employee Name", "Department"]))


def test_ambiguous_dates_are_day_month_year_and_an_exit_on_the_valuation_date_is_out():
    assert parse_date("03/04/2024") == date(2024, 4, 3)
    assert parse_date("03/31/2024") == date(2024, 3, 31)
    valuation = date(2024, 3, 31)
    assert active_at({"exit_date": date(2024, 3, 31)}, valuation) == "exited"
    assert active_at({"exit_date": date(2024, 4, 1)}, valuation) is None
    assert active_at({"joining_date": date(2024, 6, 1)}, valuation) == "other"
    assert active_at({"status": "Resigned"}, valuation) == "exited"
    assert is_non_employee("Contractor") and not is_non_employee("Employee")


def test_pvt_ltd_is_inr_and_a_longer_token_beats_ltd():
    assert currency_for_entity("Northwind Pvt Ltd") == "INR"
    assert currency_for_entity("Northwind Ltd") == "GBP"
    assert currency_for_entity("Northwind US") == "USD"
    assert currency_for_entity("Harbour Pty") == "AUD"
    assert within_25(100, 80) and not within_25(100, 70)


def test_one_grade_of_avoided_cost_matches_the_sheet_algebra():
    # pay/12 * (training + recruiting + months * (1 - productivity))
    # 10_000_000/12 * (1 + 2 + 6 * 0.5) = 5_000_000
    assert grade_cost(2, 10_000_000, 0.5, 6, 1, 2) == 5_000_000
    assert grade_cost(0, 10_000_000, 0.5, 6, 1, 2) == "div0"
    assert grade_cost(None, 10_000_000, 0.5, 6, 1, 2) == "div0"
    params = {1: (0.5, 6, 1, 2), 2: (0, 0, 0, 0), 3: (0, 0, 0, 0), 4: (1, 0, 0, 0)}
    grades = {1: (2, 10_000_000), 2: (3, 1_000_000), 3: (4, 1_000_000), 4: (1, 500_000)}
    assert workforce_j14(grades, params) == 5_000_000
    assert pay_not_falling({1: 100, 2: 80, 3: 90, 4: None}) == [
        "grade 3 median pay 90 is above grade 2 median pay 80"]
    blank = {g: {k: None for k in ("productivity", "months_to_full", "training_months", "recruiting_months")}
             for g in (1, 2, 3, 4)}
    filled = parameter_slots([0.5, 6, 1, 2] * 4, blank)
    assert filled[1]["productivity"] == 0.5 and filled[4]["recruiting_months"] == 2
    assert parameter_slots([1.5], blank) is None


def test_only_confirmed_grades_are_written_and_a_blank_name_is_not():
    state = DealState(deal=DealMeta(id="t", name="t"))
    leaf = lambda value, status: {"value": value, "status": status, "set_by": "contributory_assets",
                                  "sources": [{"file": "staff.xlsx", "sheet": "Headcount"}],
                                  "reasoning": "summed from the employee file"}
    state.intangibles = {"workforce": {"grades": {
        "1": {"name": {"value": None, "status": "pending", "set_by": "contributory_assets", "sources": []},
              "headcount": leaf(2, "suggested"), "total_pay": leaf(9_600_000, "filled")},
        "4": {"name": leaf(None, "pending"), "headcount": leaf(0, "overridden"), "total_pay": leaf(0, "overridden")},
    }, "parameters": {}}}
    writes = {(w.sheet, w.cell): w.value for w in model_writes(state)}
    assert writes[("Appendix 2", "D5")] == 9_600_000
    assert ("Appendix 2", "C5") not in writes
    assert ("Appendix 2", "B5") not in writes
    assert writes[("Appendix 2", "C14")] == 0 and writes[("Appendix 2", "D14")] == 0


class _Raw:
    model, cost_usd = "fake", 0
    input_tokens = output_tokens = cache_read_tokens = duration_ms = 0


class _FakeLLM:
    def complete(self, req):
        from ppa.llm.provider import LLMResult
        items = []
        for line in req.user_content.splitlines():
            if line.startswith("- "):
                items.append(line.split("|", 1)[0][2:].strip())
        n = len(items)
        data = req.schema.model_validate({"assignments": [
            {"item": item, "grade": str(min(4, int(i * 4 / n) + 1)), "reason": "seniority"}
            for i, item in enumerate(items)]})
        return LLMResult(data=data, raw=_Raw(), attempts=1, total_cost_usd=0)


def _staff_book(path: Path) -> None:
    wb = Workbook()
    ws = wb.active
    ws.title = "Headcount"
    ws.append(["Northwind Components staff at 31 March 2024"])
    ws.append(["Emp. Code", "Designation", "Annual CTC", "Date of Joining", "Exit Date",
               "Status", "Employment Type", "Entity"])
    rows = []
    def add(code, title, pay, joined, left=None, status="Active", kind="Employee"):
        rows.append((code, title, pay, joined, left, status, kind, "Northwind India"))
    add("NW1", "Director", 5_000_000, date(2020, 4, 1))
    add("NW2", "Director", 4_600_000, date(2019, 4, 1))
    add("NW3", "Manager", 2_400_000, date(2021, 4, 1))
    add("NW4", "Manager", 2_200_000, date(2021, 4, 1))
    add("NW5", "Manager", 2_000_000, date(2022, 4, 1))
    for i in range(4):
        add(f"NW{6+i}", "Senior Analyst", 1_200_000, date(2022, 4, 1))
    for i in range(5):
        add(f"NW{10+i}", "Analyst", 600_000, date(2023, 4, 1))
    add("NW15", "Analyst", 600_000, date(2023, 4, 1), date(2024, 4, 15))
    add("NW16", "Analyst", 600_000, date(2023, 4, 1), kind="Contractor")
    add("NW17", "Analyst", 600_000, date(2021, 4, 1), status="Resigned")
    add("NW18", "Analyst", 600_000, date(2024, 6, 1))
    add("NW1", "Director", 1, date(2020, 4, 1))
    add("NW19", "Analyst", 500_000, date(2020, 4, 1), date(2024, 3, 31))
    for row in rows:
        ws.append(row)
    wb.save(path)


def _deal(tmp_path, auto=False):
    upload = tmp_path / "up"
    upload.mkdir()
    book = upload / "northwind_headcount.xlsx"
    _staff_book(book)
    run = tmp_path / "run"
    run.mkdir()
    state = DealState(deal=DealMeta(
        id="northwind", name="Northwind", target="Northwind Components", currency="INR",
        base_unit="INR_mn", valuation_date="2024-03-31"))
    state.files = [FileRecord(name=book.name, original_name=book.name, kind="excel",
                              size_bytes=book.stat().st_size, role="headcount")]
    state.financials.periods_actual = ["FY24A"]
    state.financials.historicals = {"employee_costs": {"FY24A": Val(
        value=-24.6, unit="INR_mn", currency="INR", status="filled", set_by="data_entry",
        sources=[SourceRef(file="statements.xlsx", sheet="P&L", cell="C20")])}}
    ctx = RunContext(deal_id="northwind", run_ts="t", run_dir=run, upload_dir=upload,
                     llm=_FakeLLM(), options={"auto_approve": auto})
    return state, ctx


def test_the_agent_asks_before_it_writes_grades(tmp_path, monkeypatch):
    monkeypatch.setattr(
        "ppa.agents.contributory_assets.agent.read_back_state",
        lambda workforce: ({"Workforce!J14": "div0"}, [{
            "id": "workforce_j14", "status": "pass", "expected": "div0", "actual": "#DIV/0!",
            "message": "blank headcount"}]))
    state, ctx = _deal(tmp_path, auto=False)
    agent = ContributoryAssetsAgent()
    result = agent.run(state, ctx)
    apply_result(state, agent, result)
    grades = state.intangibles["workforce"]["grades"]
    assert grades["1"]["headcount"]["status"] == "suggested"
    assert grades["1"]["headcount"]["value"] == 2
    assert grades["1"]["total_pay"]["value"] == 9_600_000
    assert sum(grades[str(g)]["headcount"]["value"] for g in range(1, 5)) == 15
    assert model_writes(state) == []
    asked = {q.id: q for q in result.questions}
    assert not asked["contributory_assets:grade_map"].blocking          # asked, but nothing waits for it
    assert "Director" in asked["contributory_assets:grade_map"].text
    assert asked["contributory_assets:parameters"].blocking is False
    assert asked["contributory_assets:contractors"].blocking is False
    assert state.intangibles["workforce"]["filtered"]["dropped"]["contractors"] == 1
    assert state.intangibles["workforce"]["filtered"]["dropped"]["exited"] == 2
    assert "repeat an employee id" in " ".join(result.notes)


def test_a_confirmed_mapping_is_what_the_model_writes(tmp_path, monkeypatch):
    monkeypatch.setattr(
        "ppa.agents.contributory_assets.agent.read_back_state",
        lambda workforce: ({}, [{"id": "workforce_j14", "status": "pass",
                                 "expected": 0, "actual": 0, "message": "ok"}]))
    state, ctx = _deal(tmp_path, auto=True)
    agent = ContributoryAssetsAgent()
    result = agent.run(state, ctx)
    apply_result(state, agent, result)
    writes = {(w.sheet, w.cell): w.value for w in model_writes(state)}
    assert writes[("Appendix 2", "C5")] == 2
    assert writes[("Appendix 2", "D5")] == 9_600_000
    assert writes[("Appendix 2", "C14")] == 6          # analysts, the most junior
    assert sum(writes[("Appendix 2", f"C{row}")] for row in (5, 8, 11, 14)) == 15
    assert not any(q.id == "contributory_assets:grade_map" for q in result.questions)
    assert state.intangibles["workforce"]["grades"]["1"]["headcount"]["status"] == "filled"
    assert ("Inputs_v2", "C95") not in writes          # parameters still unset


def test_j14_on_the_template_matches_the_formula():
    """One load of GT's template. Blank parameters make each grade's avoided cost zero."""
    def leaf(value, status="filled"):
        return {"value": value, "status": status, "set_by": "contributory_assets",
                "sources": [{"file": "staff.xlsx", "sheet": "Headcount"}],
                "reasoning": "summed from the employee file"}
    grades = {}
    for g, (hc, pay) in enumerate(((2, 9_600_000), (3, 6_600_000), (4, 4_800_000), (6, 3_600_000)), start=1):
        grades[str(g)] = {"name": {"value": None, "status": "pending", "set_by": "contributory_assets",
                                   "sources": [], "reasoning": "No grade name has been set."},
                          "headcount": leaf(hc), "total_pay": leaf(pay)}
    readback, checks = read_back_state({"grades": grades, "parameters": {}})
    assert checks[0]["status"] == "pass"
    assert checks[0]["expected"] == 0
    assert readback["Workforce!C14"] == 15
    assert readback["Workforce!J14"] == 0
    assert readback["Workforce!J18"] == 0
