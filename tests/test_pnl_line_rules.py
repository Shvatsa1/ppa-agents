"""P&L and balance sheet line rules: an exceptional item is counted once, lease interest is not deducted
twice, and a non-current line stays non-current. Synthetic workbooks only."""
import re

import pytest
from openpyxl import Workbook

from ppa.intake import fsa
from ppa.intake.uploads import add_local_file
from ppa.llm import provider as llm_provider
from ppa.orchestrator import runner
from ppa.state import store
from ppa.state.models import DealMeta

ASKED: list[str] = []


@pytest.fixture
def model(monkeypatch):
    """A model that puts every income tax asset on the current row (what a label-only reading does)."""
    ASKED.clear()

    def reply(req):
        rows = re.findall(r"^#(\d+) \| ([^|]+) \|", req.user_content, re.M)
        ASKED.extend(lab.strip() for _, lab in rows)
        answer = {"income tax assets (net)": "current_tax_assets"}
        return {"mappings": [{"row": int(n), "fsa_id": answer.get(lab.strip().lower(), "unmapped"),
                              "confidence": "high", "reasoning": "recorded"} for n, lab in rows]}
    mock = llm_provider.MockProvider(reply)
    monkeypatch.setattr(llm_provider, "get_provider", lambda name=None: mock)


def _accounts(path, lease_sheet=True):
    wb = Workbook()
    pl = wb.active
    pl.title = "Statement of profit and loss"
    pl.append(["Example Co statement of profit and loss (INR crore)"])
    pl.append([None, "FY25", "FY26"])
    for row in (["Revenue from operations", 1000, 1100], ["Employee benefit expenses", 500, 550],
                ["Other expenses", 200, 210], ["Depreciation and amortisation expense", 40, 45],
                ["Finance costs", 50, 60], ["Profit before exceptional items and tax", 210, 235],
                ["Exceptional items"], ["Impact of new regulation", 0, 30], ["Profit before tax", 210, 205],
                ["Tax expense", 50, 55], ["Profit for the year", 160, 150]):
        pl.append(row)
    bs = wb.create_sheet("Balance sheet")
    bs.append(["Example Co balance sheet (INR crore)"])
    bs.append([None, "FY25", "FY26"])
    for row in (["Non-current assets"], ["Property, plant and equipment", 400, 420], ["Financial assets"],
                ["Income tax assets (net)", 60, 66], ["Total non-current assets", 460, 486],
                ["Current assets"], ["Trade receivables", 200, 214], ["Financial assets"],
                ["Income tax assets (net)", 20, 18], ["Total current assets", 220, 232],
                ["Total assets", 680, 718],
                ["Equity and liabilities"], ["Equity share capital", 100, 100], ["Other equity", 480, 510],
                ["Total equity", 580, 610], ["Current liabilities"], ["Trade payables", 100, 108],
                ["Total current liabilities", 100, 108], ["Total equity and liabilities", 680, 718]):
        bs.append(row)
    if lease_sheet:
        ls = wb.create_sheet("Leases")
        ls.append(["Leases: amounts recognised in profit and loss (INR crore)"])
        ls.append([None, "FY25", "FY26"])
        ls.append(["Interest on lease liabilities", 20, 25])
        ls.append(["Expense relating to short-term leases", 5, 6])
    wb.save(path)
    return path


def _run(tmp_path, deal_id, **kw):
    store.create_deal(DealMeta(id=deal_id, name="Example", base_unit="INR_crore"))
    add_local_file(deal_id, _accounts(tmp_path / f"{deal_id}.xlsx", **kw))
    return runner.run_agent(deal_id, "data_entry")


def _pbt(s, p):
    flat = {k: v[p].value for k, v in s.financials.historicals.items() if p in v}
    return fsa.compute_subtotals(flat)["pbt"]


def test_exceptional_item_counted_once(tmp_path, model):
    s = _run(tmp_path, "ex", lease_sheet=False)
    h = s.financials.historicals
    assert h["exceptional_items"]["FY26A"].value == 30
    assert h["employee_costs"]["FY26A"].value == 550 and "FY26A" not in h.get("other_income", {})
    assert "Impact of new regulation" not in ASKED          # decided from the heading, in code
    assert _pbt(s, "FY26A") == 205 and _pbt(s, "FY25A") == 210


def test_lease_interest_from_another_table_is_not_deducted_twice(tmp_path, model):
    s = _run(tmp_path, "ls")
    h = s.financials.historicals
    assert h["rou_interest"]["FY26A"].value == 25
    assert h["finance_costs"]["FY26A"].value == 35            # 60 on the statement, of which 25 is lease interest
    assert _pbt(s, "FY26A") == 205 and _pbt(s, "FY25A") == 210
    less = next(r for r in s.financials.master_rows if r["label"].startswith("Less: ROU Interest"))
    assert less["values"]["FY26A"] == -25


def test_non_current_income_tax_asset_stays_non_current(tmp_path, model):
    s = _run(tmp_path, "tx", lease_sheet=False)
    h = s.financials.historicals
    assert h["current_tax_assets"]["FY26A"].value == 18
    assert h["other_non_current_assets"]["FY26A"].value == 66
    assert all(c.status == "pass" for c in s.financials.checks if c.id.startswith(("bal:", "sub:total_")))


def test_section_ends_at_its_total_and_at_equity():
    from ppa.intake.tables import extract_grid
    grid = [["Particulars", "FY24", "FY25"], ["Current assets:"], ["Cash", 10, 12], ["Receivables", 20, 22],
            ["Total current assets", 30, 34], ["Property and equipment, net", 50, 55], ["Goodwill", 40, 40],
            ["Current liabilities:"], ["Accounts payable", 15, 16], ["Total current liabilities", 15, 16],
            ["Long-term debt", 60, 58], ["Stockholders' equity"], ["Common stock", 1, 1], ["Retained earnings", 44, 55]]
    t = extract_grid(grid, "f.xlsx", "BS", None, lambda r, c: f"{chr(65 + c)}{r + 1}")
    sec = {r.label: r.section for r in t.rows}
    assert sec["Receivables"] == "Current assets:" and sec["Goodwill"] == "" and sec["Long-term debt"] == ""
    assert sec["Retained earnings"] == ""


def test_lines_after_the_exceptional_block_are_not_exceptional(tmp_path, model):
    wb = Workbook()
    pl = wb.active
    pl.title = "Statement of profit and loss"
    pl.append(["Example Co statement of profit and loss (INR crore)"])
    pl.append([None, "FY25", "FY26"])
    for row in (["Revenue from operations", 1000, 1100], ["Other expenses", 700, 760],
                ["Exceptional items"], ["Impairment of an investment", 0, 30], ["Profit before tax", 300, 310],
                ["Current tax", 70, 75], ["Tax relating to earlier years", 3, 5], ["Profit for the year", 227, 230]):
        pl.append(row)
    wb.save(tmp_path / "e.xlsx")
    store.create_deal(DealMeta(id="e2", name="Example", base_unit="INR_crore"))
    add_local_file("e2", tmp_path / "e.xlsx")
    s = runner.run_agent("e2", "data_entry")
    m = {d.source_label: d.fsa_id for d in s.mapping_log}
    assert m["Impairment of an investment"] == "exceptional_items"
    assert m["Tax relating to earlier years"] != "exceptional_items"
