"""Period headers in client workbooks: merged Actuals/Projections bands, partial-year columns, hidden
columns, date headers and units carried by the sheet name. Synthetic workbooks only."""
from datetime import datetime

from openpyxl import Workbook

from ppa.intake.tables import tables_from_file


def _plan(path, hide_partial=True):
    wb = Workbook()
    pl = wb.active
    pl.title = "P&L (INR Cr)"
    pl.append(["Example Co - statement of profit and loss"])
    pl.append(["INR crore"])
    pl.append([None, "Actuals", None, None, None, "Projections", None])
    pl.append([None, "FY23", "FY24", "FY25", "FY25 (Q3 est.)", "FY26E", "FY27E"])
    pl.append(["Revenue from operations", 100, 110, 120, 118, 130, 140])
    pl.append(["Employee benefit expenses", 50, 55, 60, 59, 65, 70])
    pl.merge_cells("B3:D3")
    pl.merge_cells("F3:G3")
    if hide_partial:
        pl.column_dimensions["E"].hidden = True
    bs = wb.create_sheet("BS (INR Cr)")
    bs.append(["Balance sheet as at"])
    bs.append([None] + [datetime(y, 3, 31) for y in (2023, 2024, 2025, 2026, 2027)])
    bs.append(["Trade receivables", 10, 11, 12, 13, 14])
    bs.append(["Trade payables", 5, 6, 7, 8, 9])
    wb.save(path)
    return path


def test_merged_actuals_band_covers_every_year_it_spans(tmp_path):
    tables, notes = tables_from_file(_plan(tmp_path / "plan.xlsx"), "plan.xlsx")
    pl = next(t for t in tables if t.sheet.startswith("P&L"))
    assert pl.periods == ["FY23A", "FY24A", "FY25A", "FY26E", "FY27E"]
    rev = next(r for r in pl.rows if r.label == "Revenue from operations")
    assert rev.values["FY24A"] == 110 and rev.values["FY25A"] == 120        # not the hidden estimate
    assert any("hidden column" in n for n in notes)


def test_partial_year_column_is_not_a_full_year(tmp_path):
    tables, _ = tables_from_file(_plan(tmp_path / "plan.xlsx", hide_partial=False), "plan.xlsx")
    pl = next(t for t in tables if t.sheet.startswith("P&L"))
    assert pl.periods == ["FY23A", "FY24A", "FY25A", "FY26E", "FY27E"]
    rev = next(r for r in pl.rows if r.label == "Revenue from operations")
    assert rev.values["FY25A"] == 120


def test_date_headers_take_unit_from_sheet_name_and_marks_from_sibling_sheet(tmp_path):
    tables, _ = tables_from_file(_plan(tmp_path / "plan.xlsx"), "plan.xlsx")
    bs = next(t for t in tables if t.sheet.startswith("BS"))
    assert bs.unit == "INR_crore" and "sheet name" in bs.unit_evidence
    # 31-03-2023 ... 31-03-2027; FY26 and FY27 are projections on the P&L sheet of the same workbook
    assert bs.periods == ["FY23A", "FY24A", "FY25A", "FY26E", "FY27E"]
    tr = next(r for r in bs.rows if r.label == "Trade receivables")
    assert tr.values["FY27E"] == 14


def test_marks_are_not_copied_when_the_workbook_never_marks_actuals(tmp_path):
    wb = Workbook()
    a = wb.active
    a.title = "Plan"
    a.append([None, "FY25E", "FY26E"])
    a.append(["Revenue", 1, 2])
    a.append(["Costs", 1, 1])
    b = wb.create_sheet("BS")
    b.append([None, "31-03-2024", "31-03-2025"])
    b.append(["Trade receivables", 3, 4])
    b.append(["Trade payables", 1, 2])
    wb.save(tmp_path / "x.xlsx")
    tables, _ = tables_from_file(tmp_path / "x.xlsx", "x.xlsx")
    bs = next(t for t in tables if t.sheet == "BS")
    assert bs.periods == ["FY24A", "FY25A"]


def test_a_statement_page_mentioning_plant_is_not_a_plan(tmp_path):
    from ppa.tools.make_synthetic import write_pdf
    p = tmp_path / "accounts.pdf"
    write_pdf(p, [["Example Limited", "(In Rs. crore)", "Balance Sheet as at March 31, 2026 March 31, 2025",
                   "Non-current assets", "Property, plant and equipment 2,000 1,900",
                   "Capital work-in-progress 60 50", "Total non-current assets 2,060 1,950"]])
    t = tables_from_file(p, p.name)[0][0]
    assert t.periods == ["FY26A", "FY25A"]


def test_projections_land_in_their_own_year_when_the_plan_skips_one():
    """Actuals FY22–FY25, plan from FY27 (no FY26): GT's header chain puts FY27 in the 2027 column and
    leaves 2026 empty, rather than sliding FY27 into the first projection column."""
    from pathlib import Path
    from openpyxl import load_workbook
    from ppa.excel import writer
    tpl = Path(__file__).resolve().parents[1] / "templates" / "GT_FSA_Template.xlsx"
    ws = next(s for s in load_workbook(tpl).worksheets if s.title.replace(" ", "").upper().startswith("FSA-PL"))
    hrow = 10
    report = writer.WriteReport(template=tpl.name)
    blocks: dict = {}
    cols = writer._period_columns(ws, hrow, ["FY22A", "FY23A", "FY24A", "FY25A"],
                                  ["FY27E", "FY28E", "FY29E", "FY30E", "FY31E"], report, blocks)
    first = ws.cell(row=hrow, column=min(blocks["actual"])).value
    year_of = {c: first + i for i, c in enumerate(blocks["actual"])}
    last = year_of[max(blocks["actual"])]
    year_of.update({c: last + 1 + i for i, c in enumerate(blocks["projected"])})
    assert {p: year_of[c] for p, c in cols.items()} == {f"FY{y % 100}{'A' if y < 2026 else 'E'}": y
                                                         for y in (2022, 2023, 2024, 2025, 2027, 2028, 2029, 2030, 2031)}


def test_partial_year_wording_and_a_company_called_3m():
    from ppa.intake.tables import PARTIAL_YEAR
    for partial in ("Nine months ended 31.12.2024", "Six months ended Sep-24", "1H FY25", "9M FY26", "Q3FY25"):
        assert PARTIAL_YEAR.search(partial), partial
    for full in ("FY24 (3M Co)", "FY2025", "Year ended March 31, 2025", "31-03-2024"):
        assert not PARTIAL_YEAR.search(full), full


def test_an_audited_sheet_in_a_plan_workbook_keeps_its_actual_years(tmp_path):
    wb = Workbook()
    a = wb.active
    a.title = "Plan"
    a.append([None, "FY24A", "FY25E", "FY26E"])
    a.append(["Revenue from operations", 1, 2, 3])
    a.append(["Other expenses", 1, 1, 1])
    b = wb.create_sheet("Audited P&L")
    b.append([None, datetime(2025, 3, 31), datetime(2024, 3, 31)])
    b.append(["Revenue from operations", 2, 1])
    b.append(["Other expenses", 1, 1])
    c = wb.create_sheet("CR Analysis")
    c.append([None, "FY24", "FY25"])
    c.append(["Revenue from operations", 2, 1])
    c.append(["Other expenses", 1, 1])
    wb.save(tmp_path / "x.xlsx")
    tables, _ = tables_from_file(tmp_path / "x.xlsx", "x.xlsx")
    assert next(t for t in tables if t.sheet == "Audited P&L").periods == ["FY25A", "FY24A"]
    assert next(t for t in tables if t.sheet == "CR Analysis").unit is None
