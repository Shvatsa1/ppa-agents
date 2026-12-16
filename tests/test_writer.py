import re
import shutil
from pathlib import Path

import pytest
from conftest import FIXTURES, linked_value, load_into_deal
from openpyxl import load_workbook

from ppa.excel.writer import export
from ppa.orchestrator import runner
from ppa.state import store
from ppa.state.models import DealMeta


@pytest.fixture
def filled_state(recorded_llm):
    store.create_deal(DealMeta(id="w", name="Acme", base_unit="INR_mn"))
    load_into_deal("w", "acme_full", only=["Acme_Audited_Financials_FY22-FY24.xlsx"])
    return runner.run_agent("w", "data_entry")


def test_generated_workbook_has_formulas_values_and_sources(filled_state):
    wb = load_workbook(store.deal_dir("w") / filled_state.output_workbook)
    ws = wb["FSA -BS"]
    labels = {ws.cell(row=r, column=2).value: r for r in range(1, ws.max_row + 1)}
    r_ta = labels["Total Asset"]
    assert r_ta == 45 and labels["BS Check"] == 79                         # GT's row layout
    assert str(ws.cell(row=r_ta, column=3).value).startswith("=")          # live formula
    r_rec = labels["Trade receivables"]
    # input cells link to the Master Data sheet; the linked total equals the client's figure
    assert str(ws.cell(row=r_rec, column=3).value).startswith("=SUMIFS('Master Data'")
    assert linked_value(wb, "FSA -BS", f"C{r_rec}") == 160.0
    md = wb["Master Data"]
    row = next(r for r in range(7, md.max_row + 1) if md.cell(r, 5).value == "Trade receivables")
    heads = [md.cell(6, c).value for c in range(1, md.max_column + 1)]
    assert md.cell(row, 3).value                                               # the client's own label
    assert md.cell(row, heads.index("Source") + 1).value                       # where it came from
    pl = wb["FSA-PL"]
    pl_rows = {pl.cell(row=r, column=2).value: r for r in range(1, pl.max_row + 1)}
    assert pl.cell(row=10, column=3).value.startswith("FY 20")
    assert linked_value(wb, "FSA-PL", f"C{pl_rows['Employee Benefits Expense']}") > 0   # GT adds expenses as positives
    assert wb.sheetnames[:5] == ["FSA-PL", "FSA -BS", "Master Data", "Link Check", "Client Files"]
    assert all(n.startswith("C") for n in wb.sheetnames[5:]) and len(wb.sheetnames) > 5      # the client's own files
    master_cell = md.cell(row, 6)
    assert master_cell.data_type == "f"
    sheet, col, source_row = re.search(r"'([^']+)'!\$([A-Z]+)\$(\d+)", master_cell.value).groups()
    source = wb[sheet][f"{col}{source_row}"]
    assert sheet.startswith("C")                               # a client tab
    source.value *= 2
    assert linked_value(wb, "FSA -BS", f"C{r_rec}") == 320.0


def test_full_model_keeps_source_links(filled_state, tmp_path):
    from ppa.excel.attrition_cr import export_model

    output = tmp_path / "model.xlsx"
    from ppa.intake.uploads import add_local_file

    add_local_file("w", Path("templates/GT_FSA_Template.xlsx"), role="template")
    state = store.load("w")
    data_entry_output = tmp_path / "output.xlsx"
    export(state, store.upload_dir("w"), data_entry_output)
    export_model(state, store.upload_dir("w"), output, data_entry_output)
    wb = load_workbook(output)
    assert {"Link Check", "Client Files"} <= set(wb.sheetnames)
    assert not [(ws.title, cell.coordinate) for ws in wb.worksheets for row in ws.iter_rows()
                for cell in row if cell.data_type == "f" and "#REF!" in cell.value]
    assert linked_value(wb, "FSA -BS", "E31") == 160.0
    assert load_workbook(output, data_only=True)["FSA -BS"]["E31"].value == 160.0


def test_template_mode_never_overwrites_formulas(filled_state, tmp_path):
    tpl = tmp_path / "GT FSA template.xlsx"
    shutil.copyfile(FIXTURES / "fsa_template" / "FSA_template.xlsx", tpl)
    wb = load_workbook(tpl)
    ws = wb["FSA-PL"]
    # a GT-style trap: an input row that GT computes with a formula
    rows = {ws.cell(row=r, column=2).value: r for r in range(1, ws.max_row + 1)}
    ws.cell(row=rows["Other Income"], column=4, value="=1+1")
    wb.save(tpl)
    from ppa.intake.uploads import add_local_file
    add_local_file("w", tpl, role="template")
    state = store.load("w")
    out = tmp_path / "out.xlsx"
    rep = export(state, store.upload_dir("w"), out)
    assert rep.template == "GT FSA template.xlsx" and rep.written > 40
    assert any(ref.endswith(f"D{rows['Other Income']}") for ref in rep.skipped_formula)
    wb2 = load_workbook(out)
    assert wb2["FSA-PL"].cell(row=rows["Other Income"], column=4).value == "=1+1"
    seg1, seg2 = rows["Revenue Segment 1"], rows["Revenue Segment 2"]
    assert linked_value(wb2, "FSA-PL", f"D{seg1}") == 820.0           # revenue stream 1
    assert linked_value(wb2, "FSA-PL", f"D{seg2}") == 12.0            # other operating income, stream 2
    # the segment label cells now carry the client's stream names (they were constants in the template)
    assert wb2["FSA-PL"].cell(row=seg1, column=2).value == state.financials.segment_labels["revenue_from_operations"]
    assert wb2["FSA-PL"].cell(row=seg1, column=2).value != "Revenue Segment 1"
    assert len(rep.renamed) == 2
    # template sheets untouched in order and name; extras appended after
    assert wb2.sheetnames[:2] == ["FSA-PL", "FSA -BS"]


GT_WORDING = {   # labels exactly as they appear on GT's FSA sheets (notes, dashes and typos included)
    "Other Income": "Other Income (other income should be kept as +ve)",
    "Finance Cost other than ROU": "Finance Cost other then ROU",
    "Amortisation of Intangibles": "Ammortisation of Intangibles",
    "ROU Depreciation": "ROU Depreciation- to be kept blank if actual rent avalaible",
    "Security Deposit": "Secutity Deposit",
    "Other Non Current Assets": "Other Non Current Assets (please specify nature in colum Q)",
    "Provisions": "Provisions (specify nature in column Q)",
}


def test_rows_found_with_gt_wording_and_repeated_labels(tmp_path):
    from ppa.excel.writer import _row_index, build_default_template
    p = build_default_template(tmp_path / "t.xlsx", ["FY24A", "FY25A", "FY26E"], "T", "INR_mn")
    wb = load_workbook(p)
    for ws in wb:
        for r in range(11, ws.max_row + 1):
            v = ws.cell(row=r, column=2).value
            if v in GT_WORDING:
                ws.cell(row=r, column=2, value=GT_WORDING[v])
    pl = _row_index(wb["FSA-PL"], "pnl", 10, {})
    bs = _row_index(wb["FSA -BS"], "bs", 10, {})
    assert {"other_income", "finance_costs", "amortisation", "rou_depreciation"} <= set(pl)
    assert pl["d_and_a"] != pl["amortisation"]
    assert bs["security_deposits"] == 35 and bs["other_non_current_assets"] == 25
    # repeated labels go to the right section, top-down
    assert (bs["lease_liabilities_non_current"], bs["lease_liabilities_current"]) == (53, 64)
    assert (bs["long_term_provisions"], bs["short_term_provisions"]) == (58, 74)
    assert (bs["loan_receivables_non_current"], bs["loan_receivables_current"]) == (21, 41)


def test_blank_subtotal_cells_get_the_rows_own_formula():
    """GT's template has subtotal formulas only from the 4th year column; the earlier blank cells get the
    same formula, shifted. Inputs, 'Na' cells and first-year 'change' cells stay as GT left them."""
    from openpyxl import Workbook

    from ppa.excel.writer import WriteReport, _complete_subtotals
    ws = Workbook().active
    for c in "FG":
        ws[f"{c}15"] = f"=SUM({c}12:{c}14)"                     # Total Revenue
        ws[f"{c}30"] = f"={c}27-SUM({c}28:{c}29)"              # EBITDA pre Ind AS
    ws["C52"] = "Na"
    for c, prev in zip("DEFG", "CDEF"):
        ws[f"{c}52"] = f"={c}12/{prev}12-1"                     # growth: no prior year for C
        ws[f"{c}86"] = f"={c}85-{prev}85"                       # change: GT leaves C blank
    rep = WriteReport(template="t")
    _complete_subtotals(ws, [3, 4, 5, 6, 7], 11, rep)
    assert ws["C15"].value == "=SUM(C12:C14)" and ws["E15"].value == "=SUM(E12:E14)"
    assert ws["D30"].value == "=D27-SUM(D28:D29)"
    assert ws["C52"].value == "Na" and ws["C86"].value is None
    assert ws["C12"].value is None                              # input rows (no formula) untouched
    assert len(rep.completed) == 6


def test_total_rows_gt_left_empty_get_sum_formulas(tmp_path):
    """GT's BS has no formula on Total Non-Current / Current liabilities / Total Equity & Liabilities; they
    get =SUM over their component rows in GT's own style. Rows that already have formulas are untouched."""
    from ppa.excel.writer import WriteReport, _build_missing_totals, _row_index, build_default_template
    p = build_default_template(tmp_path / "t.xlsx", ["FY24A", "FY25A"], "T", "INR_mn")
    ws = load_workbook(p)["FSA -BS"]
    rows = _row_index(ws, "bs", 10, {})
    r_ncl, r_tel, r_ta = rows["total_non_current_liabilities"], rows["total_equity_and_liabilities"], rows["total_assets"]
    keep = ws.cell(row=r_ta, column=3).value
    for r in (r_ncl, r_tel):
        for c in (3, 4):
            ws.cell(row=r, column=c).value = None
    rep = WriteReport(template="t")
    _build_missing_totals(ws, "bs", rows, [3, 4], rep)
    assert ws.cell(row=r_ncl, column=3).value.startswith("=SUM(C")
    tel = ws.cell(row=r_tel, column=4).value
    assert tel.startswith("=SUM(") and f"D{rows['total_equity']}" in tel and f"D{r_ncl}" in tel
    assert ws.cell(row=r_ta, column=3).value == keep
    assert len(rep.completed) == 4
