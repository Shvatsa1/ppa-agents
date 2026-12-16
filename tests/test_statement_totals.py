"""One source per year, totals counted once, lines that fit nowhere, one-date and two-sided statements.
Invented figures only."""
import re

import pytest
from openpyxl import Workbook

from ppa.intake import columns, reconcile
from ppa.intake.tables import SourceRow, extract_grid, is_derived, other_reading, parse_number
from ppa.intake.uploads import add_local_file
from ppa.llm import provider as llm_provider
from ppa.orchestrator import runner
from ppa.state import store
from ppa.state.models import DealMeta


def _grid(rows):
    return extract_grid(rows, "f.xlsx", "S", None, lambda r, c: f"{chr(65 + c)}{r + 1}")


def _rows(*items):
    return [SourceRow(key=str(i), label=lab, values=dict(zip(("FY24A", "FY25A"), v)), cells={})
            for i, (lab, *v) in enumerate(items)]


def _run(tmp_path, monkeypatch, sheets_by_file, answers=None, **deal):
    def reply(req):
        rows = re.findall(r"^#(\d+) \| ([^|]+) \|", req.user_content, re.M)
        return {"mappings": [{"row": int(n), "fsa_id": (answers or {}).get(lab.strip(), "unmapped"),
                              "confidence": "high", "reasoning": "recorded"} for n, lab in rows]}
    monkeypatch.setattr(llm_provider, "get_provider", lambda name=None: llm_provider.MockProvider(reply))
    store.create_deal(DealMeta(id="d", name="Example", base_unit="INR_mn", **deal))
    for name, sheets in sheets_by_file.items():
        wb = Workbook()
        wb.remove(wb.active)
        for title, rows in sheets.items():
            ws = wb.create_sheet(title)
            for r in rows:
                ws.append(r)
        wb.save(tmp_path / name)
        add_local_file("d", tmp_path / name)
    return runner.run_agent("d", "data_entry")


# ------------------------------------------------------------------------------------ reading cells and columns
@pytest.mark.parametrize("text,value,other", [("61,77", 6177, 61.77), ("(1,204,50)", -120450, -1204.5), ("27,3", 273, None),
                                              ("1,23,456", 123456, None), ("1,234.50", 1234.5, None)])
def test_impossible_digit_grouping_is_kept_as_printed_with_the_other_reading_at_hand(text, value, other):
    assert parse_number(text) == value and other_reading(text) == other


@pytest.mark.parametrize("total,used,open_", [(131.77, 61.77, 0), (6247, 6177, 0), (500, 6177, 1)])
def test_a_misprint_is_corrected_only_when_the_subtotal_proves_it(total, used, open_):
    t = _grid([["Balance sheet"], [None, "FY24", "FY25"], ["Inventories", 30, 40], ["Trade receivables", 20, 30],
               ["Other financial assets", 10, "61,77"], ["Total current assets", 60, total]])
    changed, still_open = reconcile.settle_misprints(t)
    assert t.rows[2].values["FY25A"] == used and len(still_open) == open_ and bool(changed) == (used == 61.77)


@pytest.mark.parametrize("label,derived", [("Tax @ 25%", False), ("Interest at 9.5% p.a.", False), ("EBITDA %", True),
                                           ("Effective tax rate (25%)", True), ("Net margin", True)])
def test_a_rate_in_a_lines_name_does_not_make_it_a_ratio(label, derived):
    assert is_derived(label) is derived


def test_value_column_is_used_not_quantity():
    t = _grid([["Product", "FY24", None, "FY25", None], [None, "Tonnes", "INR lakh", "Tonnes", "INR lakh"],
               ["Board", 900, 10, 950, 11], ["Paper", 800, 20, 700, 21], ["Pulp", 5, 1, 6, 2]])
    assert t.rows[0].values == {"FY24A": 10, "FY25A": 11}


def test_group_heading_over_the_years():
    t = _grid([["Product", "Quantity", None, "Sales value", None], [None, "FY24", "FY25", "FY24", "FY25"],
               ["Board", 900, 950, 10, 11], ["Paper", 800, 700, 20, 21]])
    assert t.rows[1].values == {"FY24A": 20, "FY25A": 21}


def test_net_of_tax_is_preferred_and_quantity_alone_is_no_amount():
    heads = {1: "FY25 Invoice value incl. GST", 2: "FY25 Taxable value", 3: "FY25 Nos"}
    assert columns.money_columns([1, 2, 3], heads) == [2]
    assert columns.money_columns([3], heads) == []


# ------------------------------------------------------------------------------------ one date, two sides
def test_balance_sheet_with_one_date():
    t = _grid([["Balance sheet"], ["Particulars", "Note", "31-Mar-2026"], ["Share capital", 1, 50],
               ["Reserves", 2, 70], ["Trade payables", 3, 30], ["Total", None, 150]])
    assert t.one_period and t.as_at == "2026-03-31" and t.rows[0].values == {"FY26A": 50}


def test_date_in_the_title_only():
    t = _grid([["Balance sheet as at 31 March 2026"], ["Particulars", "Amount"], ["Share capital", 50],
               ["Reserves", 70], ["Trade payables", 30]])
    assert t.rows[1].values == {"FY26A": 70}


def test_bare_year_over_one_column_is_not_a_statement_date():
    assert _grid([["Code", 2026], ["Alpha unit", 50], ["Beta unit", 70], ["Gamma unit", 30]]) is None


def test_two_sided_balance_sheet_reads_both_sides():
    t = _grid([["Balance sheet as at 31 March 2026"], ["Liabilities", "Amount", "Assets", "Amount"],
               ["Share capital", 50, "Plant", 90], ["Reserves", 70, "Debtors", 40], ["Creditors", 30, "Cash", 20],
               ["Total", 150, "Total", 150]])
    got = {r.label: (r.values["FY26A"], list(r.cells.values())[0]) for r in t.rows if r.label != "Total"}
    assert got["Reserves"] == (70, "B4") and got["Debtors"] == (40, "D4") and len(got) == 6


# ------------------------------------------------------------------------------------ totals
def test_total_proved_above_below_and_net_of_a_deduction():
    above = _rows(("Boards", 60, 65), ("Papers", 30, 41), ("Net sales", 90, 106))
    below = _rows(("Revenue", 90, 106), ("Domestic", 60, 65), ("Export", 30, 41))
    net = _rows(("Gross sales", 118, 131), ("Less: GST", 18, 20), ("Net sales", 100, 111))
    assert [(x.row, x.parts) for x in reconcile.proven_totals(above, 0.5)] == [(2, [0, 1])]
    assert [(x.row, x.parts) for x in reconcile.proven_totals(below, 0.5)] == [(0, [1, 2])]
    got = reconcile.proven_totals(net, 0.5)
    assert [(x.row, x.parts, x.net) for x in got] == [(2, [0, 1], True)]


def test_nil_rows_and_chance_matches_prove_nothing():
    assert reconcile.proven_totals(_rows(("A", 0, 0), ("B", 0, 0), ("C", 0, 0)), 0.5) == []
    chance = _rows(("Stock", 50, 60), ("Debtors", 50, 40), ("Cash", 100, 100), ("Total current assets", 200, 200))
    assert [x.row for x in reconcile.proven_totals(chance, 0.5) if x.row < 3] == []


# ------------------------------------------------------------------------------------ through Data Entry
PLAN = [["Plan (INR mn)"], [None, "FY25A", "FY26A", "FY27E"], ["Product one", 60, 70, 80], ["Product two", 40, 50, 60],
        ["Net sales", 100, 120, 140], ["Cost of materials consumed", 50, 60, 70], ["Employee benefit expenses", 20, 22, 24],
        ["EBITDA", 30, 38, 46], ["Depreciation", 5, 6, 7], ["Profit before tax", 25, 32, 39],
        ["Tax @ 25%", 6.25, 8, 9.75], ["Profit after tax", 18.75, 24, 29.25]]
SUMMARY = [["Financial highlights (INR mn)"], [None, "FY25", "FY26"], ["Total income from operations", 100, 120],
           ["Total expenditure", 75, 88], ["Profit before tax", 25, 32], ["Tax", -6.25, -8],
           ["Profit after tax", 18.75, 24]]
SEGMENTS = {"Product one": "revenue_from_operations", "Product two": "revenue_from_operations"}


def _pnl(state, p):
    from ppa.intake import fsa
    fin = state.financials
    vals = {k: v[p].value for s in (fin.historicals, fin.projections) for k, v in s.items() if p in v}
    return fsa.compute_subtotals(vals)


def test_a_summary_does_not_replace_a_plan_that_has_the_costs(tmp_path, monkeypatch):
    s = _run(tmp_path, monkeypatch, {"plan.xlsx": {"P&L": PLAN}, "offer.xlsx": {"P&L summary": SUMMARY}}, SEGMENTS)
    got = _pnl(s, "FY26A")
    assert (got["total_operating_revenue"], got["ebitda"], got["pbt"], got["pat"]) == (120, 38, 32, 24)
    assert _pnl(s, "FY27E")["total_operating_revenue"] == 140      # the total is not added to its parts


def test_a_summary_alone_gives_revenue_and_the_right_tax_sign(tmp_path, monkeypatch):
    s = _run(tmp_path, monkeypatch, {"offer.xlsx": {"P&L summary": SUMMARY}})
    h = s.financials.historicals
    assert h["revenue_from_operations"]["FY26A"].value == 120 and h["current_tax"]["FY26A"].value == 8


def test_audited_accounts_with_an_unmapped_line_still_beat_the_plan(tmp_path, monkeypatch):
    accounts = [["Statement of profit and loss (INR mn)"], [None, "FY25", "FY26"], ["Revenue from operations", 101, 121],
                ["Cost of materials consumed", 72, 84], ["Share of loss of an associate", 3, 4],
                ["Profit before tax", 26, 33]]
    s = _run(tmp_path, monkeypatch, {"plan.xlsx": {"P&L": PLAN}, "accounts.xlsx": {"P&L": accounts}}, SEGMENTS)
    h = s.financials.historicals
    assert h["cogs"]["FY26A"].value == 84 and "FY26A" not in h.get("employee_costs", {})


def test_a_joined_line_goes_to_the_other_row_when_the_total_needs_it(tmp_path, monkeypatch):
    bs = [["Balance sheet (INR mn)"], [None, "FY25", "FY26"], ["Property, plant and equipment", 90, 95],
          ["Trade receivables", 40, 45], ["Total assets", 130, 140], ["Share capital", 50, 50], ["Reserves", 40, 46],
          ["Deferred tax, deposits and long-term provisions", 12, 13], ["Trade payables", 28, 31], ["Total funding", 130, 140]]
    s = _run(tmp_path, monkeypatch, {"bs.xlsx": {"Balance sheet": bs}})
    assert s.financials.historicals["other_non_current_liabilities"]["FY26A"].value == 13
    got = _pnl(s, "FY26A")
    assert got["total_assets"] == got["total_equity_and_liabilities"] == 140


def test_accounts_at_a_closing_date_do_not_fill_a_year(tmp_path, monkeypatch):
    bs = [["Balance sheet (INR mn)"], ["Particulars", "30-Sep-2026"], ["Share capital", 50], ["Reserves", 40],
          ["Trade payables", 28], ["Trade receivables", 118]]
    s = _run(tmp_path, monkeypatch, {"bs.xlsx": {"Balance sheet": bs}})
    assert not s.financials.historicals
    assert any("2026-09-30" in n for n in s.agents["data_entry"].notes)


def test_a_percentage_in_the_first_line_does_not_drop_a_column():
    t = _grid([["Plan", "FY25", "FY26"], ["Sales change", "5%", 7], ["Revenue", 100, 120], ["Other costs", 60, 70]])
    assert t.rows[-1].values == {"FY25A": 60, "FY26A": 70}


def test_a_sheet_equal_to_two_others_added_is_the_same_revenue(tmp_path):
    from ppa.intake.customers import read_customer_file
    wb = Workbook()
    for title, rows in (("Regions", [("North", 70, 81), ("South", 55, 60), ("West", 30, 33)]),
                        ("Boards", [("Alpha Co", 40, 47), ("Beta Co", 33, 35), ("Gamma Co", 22, 24)]),
                        ("Papers", [("Delta Co", 25, 28), ("Epsilon Co", 20, 23), ("Zeta Co", 15, 17)])):
        ws = wb.create_sheet(title)
        ws.append(["Customer", "FY24", "FY25"])
        for r in rows:
            ws.append(r)
    wb.remove(wb["Sheet"])
    wb.save(tmp_path / "c.xlsx")
    read = read_customer_file(tmp_path / "c.xlsx")
    assert sum(r.values[2025] for r in read.rows) == 174 and len(read.rows) == 6


def test_a_trial_balance_is_named_not_dropped(tmp_path, monkeypatch):
    tb = [["Trial balance as at 31 March 2026 (INR mn)"], ["Ledger", "Debit", "Credit"], ["Share capital", None, 50],
          ["Trade receivables", 50, None], ["Cash", 20, None], ["Trade payables", None, 20]]
    s = _run(tmp_path, monkeypatch, {"tb.xlsx": {"TB": tb}})
    assert any("trial balance" in q.text for q in s.questions) and not s.financials.historicals


def test_a_formula_without_a_saved_value_is_reported(tmp_path, monkeypatch):
    rows = [r[:] for r in PLAN]
    rows[4] = ["Net sales", "=B3+B4", "=C3+C4", "=D3+D4"]
    s = _run(tmp_path, monkeypatch, {"plan.xlsx": {"P&L": rows}}, SEGMENTS)
    assert any("no saved value" in n for n in s.agents["data_entry"].notes)
