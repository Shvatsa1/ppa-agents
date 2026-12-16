"""Reading a customer revenue file by the model's plan: code applies it and checks the figures (no model here)."""
from openpyxl import Workbook

from ppa.intake import customer_plan as cp
from ppa.intake.customers import load_grids


def _sheet(ws, title, rows):
    ws.append([title])
    ws.append([])
    ws.append(["Customer", "Type", "North", "South", "Total"])
    for r in rows:
        ws.append(r)


def _file(tmp_path):
    wb = Workbook()
    a = wb.active
    a.title = "FY 2023-24"
    _sheet(a, "FY 2023-24. INR lakhs.", [
        ["Acme Widgets Ltd", "Trade", 10, 20, 30], ["Bolt Traders Ltd", "Trade", 5, 5, 10],
        ["Trade total", None, 15, 25, 40], ["Corex Retail Ltd", "Retail", 1, 2, 3], ["Grand total", None, 16, 27, 43]])
    b = wb.create_sheet("FY 2024-25")
    _sheet(b, "FY 2024-25. INR lakhs.", [
        ["Acme Widgets Ltd", "Trade", 12, 20, 32], ["Bolt Traders Ltd", "Trade", 0, 0, 0],
        ["Trade total", None, 12, 20, 32], ["Corex Retail Ltd", "Retail", 2, 2, 4], ["Grand total", None, 14, 22, 36]])
    c = wb.create_sheet("Apr-Sep 2025")
    _sheet(c, "Apr-Sep 2025. INR million.", [["Acme Widgets Ltd", "Trade", 1, 1, 2]])
    c["E8"] = "=1.5+0.5"                        # typed arithmetic with no stored result
    path = tmp_path / "customers.xlsx"
    wb.save(path)
    return path


def _plan(skip=(6, 8)):
    def sheet(name, label, months, last):
        return cp.SheetPlan(sheet=name, use=True, layout="one_period", header_row=3, first_row=4, last_row=last,
                            name_col=1, type_col=2, unit_caption=None, period_label=label, period_months=months,
                            amount_cols=[5], total_col=5, parts_cols=[3, 4], skip_rows=list(skip),
                            skip_labels=["total"])
    return cp.FilePlan(content="customer_revenue", sheets=[
        sheet("FY 2023-24", "FY 2023-24", 12, 8), sheet("FY 2024-25", "FY 2024-25", 12, 8),
        sheet("Apr-Sep 2025", "Apr-Sep 2025", 6, None)])


def test_a_plan_reads_one_sheet_per_year_with_totals_units_and_a_part_year(tmp_path):
    path = _file(tmp_path)
    assert load_grids(path)["Apr-Sep 2025"][7][4] == 2.0
    applied = cp.apply_plan(_plan(), path, "customers.xlsx")
    read = applied.read
    assert read.unit == "INR_lakh" and read.years == [2024, 2025]
    by = {r.name: r.values for r in read.rows}
    assert by == {"Acme Widgets Ltd": {2024: 30, 2025: 32}, "Bolt Traders Ltd": {2024: 10, 2025: 0},
                  "Corex Retail Ltd": {2024: 3, 2025: 4}}
    stub, = applied.stubs
    assert stub["months"] == 6 and stub["fy"] == 2026 and stub["values"]["Acme Widgets Ltd"] == 20  # 2 mn = 20 lakh
    assert cp.check_plan(_plan(), path, applied) == []


def test_the_checks_catch_a_subtotal_read_as_a_customer(tmp_path):
    path = _file(tmp_path)
    plan = _plan(skip=())
    for s in plan.sheets:
        s.skip_labels = []
    applied = cp.apply_plan(plan, path, "customers.xlsx")
    found = cp.check_plan(plan, path, applied)
    assert any(p.row == 6 and "sum of rows" in p.what for p in found)


def test_a_part_year_given_as_a_full_year_is_refused(tmp_path):
    path = _file(tmp_path)
    plan = _plan()
    plan.sheets[2].period_months = 12
    applied = cp.apply_plan(plan, path, "customers.xlsx")
    assert any("part of a year" in p.what for p in cp.check_plan(plan, path, applied))


def test_a_file_that_repeats_other_revenue_is_not_read(tmp_path):
    path = _file(tmp_path)
    plan = _plan()
    plan.content, plan.same_as = "same_revenue_other_split", "the payor file, by doctor"
    applied = cp.apply_plan(plan, path, "customers.xlsx")
    assert not applied.read.found and "repeats" in applied.read.notes[0]
