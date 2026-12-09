"""Reported (audited) statements beat a plan's columns for the same year. Synthetic files only."""
import re

import pytest
from openpyxl import Workbook

from ppa.intake.uploads import add_local_file
from ppa.llm import provider as llm_provider
from ppa.orchestrator import runner
from ppa.state import store
from ppa.state.models import DealMeta

ANSWERS = {"travel expenses": "selling_marketing"}


@pytest.fixture
def mapping_llm(monkeypatch):
    def reply(req):
        rows = re.findall(r"^#(\d+) \| ([^|]+) \|", req.user_content, re.M)
        return {"mappings": [{"row": int(n), "fsa_id": ANSWERS.get(lab.strip().lower(), "unmapped"),
                              "confidence": "high", "reasoning": "recorded"} for n, lab in rows]}
    mock = llm_provider.MockProvider(reply)
    monkeypatch.setattr(llm_provider, "get_provider", lambda name=None: mock)


def _plan(path):
    wb = Workbook()
    ws = wb.active
    ws.title = "Plan P&L"
    ws.append(["Example Co plan", None, None, None, None])
    ws.append(["INR crore"])
    ws.append([None, "FY24A", "FY25A", "FY26E", "FY27E"])
    ws.append(["Revenue from operations", 1000, 1100, 1200, 1300])
    ws.append(["Travel expenses", 20, 22, 24, 26])
    ws.append(["Other expenses", 300, 330, 360, 390])
    ws.append(["Depreciation and amortisation expenses", 48, 49, 50, 51])
    wb.save(path)
    return path


def _reported(path):
    wb = Workbook()
    ws = wb.active
    ws.title = "Statement of profit and loss"
    ws.append(["Example Co audited statement of profit and loss (INR crore)"])
    ws.append([None, "FY25", "FY26"])
    ws.append(["Revenue from operations", 1105, 1210])
    ws.append(["Other expenses", 352, 385])          # includes travel
    ws.append(["Depreciation and amortisation expenses", 49.5, 50.5])
    ws.append(["Profit before tax", 703.5, 774])
    wb.save(path)
    return path


def test_reported_years_take_no_plan_figures(tmp_path, mapping_llm):
    store.create_deal(DealMeta(id="rp", name="Example", base_unit="INR_crore"))
    add_local_file("rp", _plan(tmp_path / "Example_plan.xlsx"))
    add_local_file("rp", _reported(tmp_path / "Example_accounts.xlsx"))
    s = runner.run_agent("rp", "data_entry")
    fin = s.financials
    assert fin.periods_actual == ["FY24A", "FY25A", "FY26A"]
    assert fin.periods_estimate == ["FY27E"]
    h = fin.historicals
    # reported years: the accounts only, even where the plan uses a line the accounts do not (travel)
    assert h["revenue_from_operations"]["FY25A"].value == 1105
    assert h["d_and_a"]["FY26A"].value == 50.5
    assert "FY25A" not in h.get("selling_marketing", {}) and "FY26A" not in h.get("selling_marketing", {})
    assert h["other_expenses"]["FY26A"].value == 385
    # a year only the plan has keeps the plan; projections stay
    assert h["revenue_from_operations"]["FY24A"].value == 1000
    assert h["selling_marketing"]["FY24A"].value == 20
    assert fin.projections["revenue_from_operations"]["FY27E"].value == 1300
    assert not [q for q in s.questions if ":conflict:" in q.id]
    assert any("Plan figures for FY25, FY26 not used in the P&L" in n for n in s.agents["data_entry"].notes)
    # Master Data carries no plan row for a reported year
    travel = next(r for r in fin.master_rows if r["label"] == "Travel expenses" and r["role"] == "input")
    assert set(travel["values"]) == {"FY24A", "FY27E"}


def _with_summary(path):
    wb = Workbook()
    ws = wb.active
    ws.title = "P&L"
    ws.append(["Example Co statement of profit and loss (INR crore)"])
    ws.append([None, "FY24", "FY25"])
    ws.append(["Revenue from operations", 1000, 1100])
    ws.append(["Other expenses", 300, 330])
    ws.append(["Employee benefit expenses", 400, 420])
    sm = wb.create_sheet("Summary")
    sm.append(["Top accounts (INR crore)"])
    sm.append([None, "FY24", "FY25"])
    for i, (a, b) in enumerate([(400, 420), (350, 380), (250, 300)], 1):
        sm.append([f"Account {chr(64 + i)}", a, b])
    sm.append(["Total", 1000, 1100])
    wb.save(path)
    return path


def test_a_sheet_that_is_not_a_statement_does_not_feed_the_fsa(tmp_path, mapping_llm):
    store.create_deal(DealMeta(id="ns", name="Example", base_unit="INR_crore"))
    add_local_file("ns", _with_summary(tmp_path / "Example.xlsx"))
    s = runner.run_agent("ns", "data_entry")
    h = s.financials.historicals
    assert h["revenue_from_operations"]["FY25A"].value == 1100
    assert not [k for k in h if k.startswith("revenue_segment")]
    assert not any(m.source_label.startswith("Account ") for m in s.mapping_log)
    assert any("Not read as a financial statement" in n and "Summary" in n for n in s.agents["data_entry"].notes)


def test_analyst_setting_a_sheet_to_other_wins(tmp_path, mapping_llm):
    store.create_deal(DealMeta(id="ov", name="Example", base_unit="INR_crore"))
    add_local_file("ov", _with_summary(tmp_path / "Example.xlsx"))
    with store.edit("ov") as st:
        f = st.files[0]
        for sh in f.sheets:
            if sh.name == "Summary":          # what the file panel does when 'Other' is chosen
                sh.classification, sh.classification_overridden = "pnl", True
    s = runner.run_agent("ov", "data_entry")
    assert any(m.source_label.startswith("Account ") for m in s.mapping_log)   # the analyst's choice is read
    with store.edit("ov") as st:
        next(sh for sh in st.files[0].sheets if sh.name == "Summary").classification = "other"
    s = runner.run_agent("ov", "data_entry")
    assert not any(m.source_label.startswith("Account ") for m in s.mapping_log)
    assert not [k for k in s.financials.historicals if k.startswith("revenue_segment")]


def test_a_plan_lines_note_breakdown_is_dropped_with_it(tmp_path, mapping_llm):
    wb = Workbook()
    ws = wb.active
    ws.title = "Plan P&L"
    ws.append(["Example Co plan (INR crore)"])
    ws.append([None, "FY24A", "FY25A", "FY26E"])
    ws.append(["Revenue from operations", 1000, 1100, 1200])
    ws.append(["Other expenses (Note 5)", 300, 330, 360])
    nt = wb.create_sheet("Notes")
    nt.append(["Notes to accounts (INR crore)"])
    nt.append([None, "FY24", "FY25"])
    nt.append(["Note 5 Other expenses"])
    nt.append(["Rent", 100, 110])
    nt.append(["Power and fuel", 200, 220])
    nt.append(["Total", 300, 330])
    wb.save(tmp_path / "Example_plan.xlsx")
    store.create_deal(DealMeta(id="pg", name="Example", base_unit="INR_crore"))
    add_local_file("pg", tmp_path / "Example_plan.xlsx")
    add_local_file("pg", _reported(tmp_path / "Example_accounts.xlsx"))
    s = runner.run_agent("pg", "data_entry")
    h = s.financials.historicals
    assert h["other_expenses"]["FY25A"].value == 352                   # the accounts only
    assert not [r for r in s.financials.master_rows if "(Note 5)" in r["label"] and "FY25A" in r["values"]]


def test_a_partial_actual_table_does_not_switch_off_the_plan(tmp_path, mapping_llm):
    """A revenue split with actual years is not a reported statement: the plan's costs stay."""
    wb = Workbook()
    ws = wb.active
    ws.title = "Revenue split"
    ws.append(["Example Co revenue by product (INR crore)"])
    ws.append([None, "FY24", "FY25"])
    ws.append(["Product A", 600, 650])
    ws.append(["Product B", 400, 450])
    ws.append(["Revenue from operations", 1000, 1100])
    wb.save(tmp_path / "split.xlsx")
    store.create_deal(DealMeta(id="ps", name="Example", base_unit="INR_crore"))
    add_local_file("ps", _plan(tmp_path / "Example_plan.xlsx"))
    add_local_file("ps", tmp_path / "split.xlsx")
    s = runner.run_agent("ps", "data_entry")
    assert s.financials.historicals["other_expenses"]["FY25A"].value == 330


def test_a_statement_in_unusual_wording_is_still_read(tmp_path, mapping_llm):
    wb = Workbook()
    ws = wb.active
    ws.title = "Sheet1"
    ws.append(["Example Inc (USD in millions)"])
    ws.append([None, "FY24", "FY25"])
    for row in (["Total revenues", 100, 120], ["Cost of revenues", 40, 45], ["Sales and marketing", 10, 12],
                ["General and administrative", 8, 9], ["Research and development", 6, 7],
                ["Income from operations", 36, 47], ["Other income (expense), net", 1, 1],
                ["Provision for income taxes", 9, 12], ["Net income", 28, 36]):
        ws.append(row)
    wb.save(tmp_path / "us.xlsx")
    store.create_deal(DealMeta(id="us", name="Example", base_unit="USD_mn"))
    add_local_file("us", tmp_path / "us.xlsx")
    s = runner.run_agent("us", "data_entry")
    assert not any("Not read as a financial statement" in n for n in s.agents["data_entry"].notes)
