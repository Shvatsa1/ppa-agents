import random
from datetime import date, datetime, time

import pytest
from openpyxl import Workbook
from openpyxl import load_workbook

from ppa.excel.calc import recalculate, recalculate_after


def _desktop_excel_available():
    try:
        from ppa.excel import recalc
        if not recalc.available():
            return False
        import xlwings as xw
        app = xw.App(visible=False, add_book=False)
        app.quit()
        return True
    except Exception:
        return False


def test_excel_dates_arithmetic_comparison_and_general_text():
    wb = Workbook(); ws = wb.active
    ws["A1"] = date(2025, 1, 1)
    ws["A2"] = datetime(2025, 1, 2, 12)
    ws["A3"] = time(12, 0)
    ws["B1"] = "=A1+1"
    ws["B2"] = "=A2>A1"
    ws["B3"] = '=A3&""'
    result = recalculate(wb).values
    assert result[(ws.title, 1, 2)] == 45659
    assert result[(ws.title, 2, 2)] is True
    assert result[(ws.title, 3, 2)] == "0.5"


def test_iterative_cycle_converges_and_diverging_cycle_is_reported():
    wb = Workbook(); ws = wb.active
    ws["A1"] = "=10+B1"; ws["B1"] = "=A1*0.5"
    result = recalculate(wb)
    assert abs(result.values[(ws.title, 1, 1)] - 20) < 0.0002
    assert not result.unsettled
    ws["A1"] = "=1+B1"; ws["B1"] = "=A1*1.1"
    result = recalculate(wb)
    assert result.unsettled and result.values[(ws.title, 1, 1)] == "#UNSETTLED!"


def test_error_inside_cycle_is_preserved():
    wb = Workbook(); ws = wb.active
    ws["A1"] = "=1/B1"; ws["B1"] = "=A1+1"
    result = recalculate(wb)
    assert result.values[(ws.title, 1, 1)] == "#DIV/0!"
    assert result.values[(ws.title, 1, 2)] == "#DIV/0!"


def test_incremental_interface_matches_full_after_random_edits():
    rng = random.Random(5)
    wb = Workbook(); ws = wb.active
    for row in range(1, 21):
        ws.cell(row, 1, rng.randint(1, 100))
        ws.cell(row, 2, f"=A{row}*2")
        ws.cell(row, 3, f"=SUM(A1:A{row})")
    results = recalculate(wb)
    for _ in range(12):
        row = rng.randint(1, 20); ws.cell(row, 1, rng.randint(1, 100))
        inc = recalculate_after(wb, results, {(ws.title, row, 1)})
        full = recalculate(wb)
        assert inc.values == full.values
        results = inc


def test_gt_template_function_shapes():
    wb = Workbook(); ws = wb.active; data = wb.create_sheet("Data")
    data.append(["Revenue", 10, 20]); data.append(["Costs", 2, 3]); data.append(["Cost*", 4, 5])
    ws["B1"], ws["B2"], ws["B3"] = 3, 2, 1
    formulas = {
        "A10": "=SUM(B1:B3)", "A11": "=SUMIF(Data!A1:A3,\"Revenue\",Data!B1:B3)",
        "A12": "=SUMIFS(Data!C1:C3,Data!A1:A3,\"Revenue\")", "A13": "=AVERAGE(B1:B3)",
        "A14": "=MEDIAN(B1:B3)", "A15": "=MAX(B1:B3)", "A16": "=MIN(B1:B3)",
        "A17": "=IFERROR(1/0,7)", "A18": "=ABS(-2)", "A19": "=ROUND(1.234,2)",
        "A20": "=AND(B1>0,B2>0)", "A21": "=OR(B1<0,B2>0)",
        "A22": "=COUNTIF(Data!A1:A3,\"Cost*\")", "A23": "=ROUNDUP(1.21,1)",
        "A24": "=ROUNDDOWN(1.29,1)", "A25": "=INDEX(Data!B1:C3,2,2)",
        "A26": "=MATCH(\"Costs\",Data!A1:A3,0)", "A27": "=SUMPRODUCT(Data!B1:B3,Data!C1:C3)",
        "A28": "=2^3", "A29": "=\"value \"&1.5", "A30": "=B1<>B2",
        "A31": "=IF(B1>B2,\"yes\",\"no\")",
    }
    for cell, formula in formulas.items(): ws[cell] = formula
    vals = recalculate(wb).values
    assert len(vals) == len(formulas)
    assert vals[(ws.title, 10, 1)] == 6
    assert vals[(ws.title, 12, 1)] == 20
    assert vals[(ws.title, 25, 1)] == 3
    assert vals[(ws.title, 27, 1)] == 10*20 + 2*3 + 4*5
    assert vals[(ws.title, 31, 1)] == "yes"


@pytest.mark.skipif(not _desktop_excel_available(), reason="desktop Excel is not available")
def test_optional_template_comparison_with_desktop_excel(tmp_path, record_property):
    from ppa.excel import attrition_cr, recalc

    path = tmp_path / "template_with_sample_inputs.xlsx"
    wb = load_workbook(attrition_cr.MODEL_TEMPLATE, data_only=False)
    try:
        inputs = wb["Inputs_v2"]
        inputs["C23"] = date(2025, 6, 30)
        inputs["C24"] = date(2026, 3, 31)
        pl = wb["FSA-PL"]
        for cell, value in (("C10", 2020), ("C12", 100), ("C27", 20)):
            if not (isinstance(pl[cell].value, str) and pl[cell].value.startswith("=")):
                pl[cell] = value
        wb.save(path)
        python_values = recalculate(wb).values
    finally:
        wb.close()
    excel_values = recalc.recalc_xlwings(path, save=False)
    differences, compared = [], 0
    for (sheet, row, col), value in python_values.items():
        excel = excel_values.get(sheet, {}).get((row, col))
        if excel is None:
            continue
        compared += 1
        equal = (abs(float(value) - float(excel)) <= 1e-9
                 if isinstance(value, (int, float)) and isinstance(excel, (int, float))
                 else value == excel)
        if not equal:
            differences.append((sheet, row, col, value, excel))
    record_property("desktop_excel_compared_cells", compared)
    record_property("desktop_excel_differing_cells", len(differences))
    print(f"Python/Excel comparison: {compared} formula cells, {len(differences)} differ; sample {differences[:5]}")
    assert compared > 0
