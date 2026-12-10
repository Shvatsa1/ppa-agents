"""The full model file recalculated in desktop Excel (xlwings), iterative calculation on.

Skipped where Excel or xlwings is not available (the GT laptop and Shantanu's machine have Excel).
FSA revenue, EBITDA, the YTD column and the valuation dates are filled with test values in Excel before
calculating; the dummy figures test the wiring, not the valuation.
"""
import math
from datetime import datetime

import pytest

from ppa.excel import attrition_cr, recalc
from ppa.intake.uploads import add_local_file
from ppa.state import store

from test_customer_relationships_agent import (ATT_AVG, ATT_ROUNDED, GROWTH_AVG, RENEWAL, SHARE_ROUNDED, TOTAL,
                                               _answer_all_merges, _deal, _run)


def _excel_available():
    if not recalc.available():
        return False
    try:
        import xlwings as xw
        app = xw.App(visible=False, add_book=False)
        app.quit()
        return True
    except Exception:
        return False


pytestmark = pytest.mark.skipif(not _excel_available(), reason="desktop Excel not available")


def _fill_test_inputs(book):
    pl, bs, iv = book.sheets["FSA-PL"], book.sheets["FSA -BS"], book.sheets["Inputs_v2"]
    pl.range("C10").value = 2020                                   # actual years 2020-2024, projections 2025-
    for i, col in enumerate("CDEFGHIJKLMNOPQRS"):
        rev = 200.0 * (1.08 ** i)
        target = "12" if str(pl.range(f"{col}15").formula).startswith("=") else "15"
        pl.range(f"{col}{target}").value = rev
        pl.range(f"{col}30").value = rev * 0.2 if not str(pl.range(f"{col}30").formula).startswith("=") else None
        if not str(pl.range(f"{col}27").formula).startswith("="):
            pl.range(f"{col}27").value = rev * 0.2
    for y, col in zip((2021, 2022, 2023, 2024), "DEFG"):           # actual years = the customer totals
        target = "12" if str(pl.range(f"{col}15").formula).startswith("=") else "15"
        pl.range(f"{col}{target}").value = TOTAL[y] / 10
    pl.range("I12").value = 100.0                                  # YTD revenue before the valuation date
    for i, col in enumerate("CDEFGHIJKLMNO"):
        if not str(bs.range(f"{col}85").formula).startswith("="):
            bs.range(f"{col}85").value = 100.0 + 10 * i
    iv.range("C23").value = datetime(2024, 9, 30)                  # valuation date
    iv.range("C24").value = datetime(2025, 3, 31)                  # next fiscal year end


def test_model_recalculates_in_excel(customer_files, cr_llm):
    d = _deal("cr-xl")
    add_local_file(d, customer_files["wide"], role="customer_list")
    _run(d)
    _answer_all_merges(d)
    st = _run(d)
    cr = st.intangibles["customer_relationships"]
    out = store.deal_dir(d) / "model_xl.xlsx"
    attrition_cr.export_model(st, store.upload_dir(d), out, None)
    values = recalc.recalc_xlwings(out, save=False, before_calc=_fill_test_inputs)

    # no #REF! or #NAME? anywhere in the workbook
    bad = [(sh, rc, v) for sh, dd in values.items() for rc, v in dd.items() if v in ("#REF!", "#NAME?")]
    assert not bad, bad[:10]
    # Attrition: no error cell, and the hand answer key
    att_err = [(rc, v) for rc, v in values["Attrition"].items() if isinstance(v, str) and v.startswith("#")]
    assert not att_err, att_err[:10]
    n = attrition_cr.size_for(len(cr["customers"]))
    wbr = attrition_cr.workbook_rates(values, n, 4)
    assert abs(wbr["attrition_avg"] - ATT_AVG) < 1e-6
    assert abs(wbr["attrition_rounded"] - ATT_ROUNDED) < 1e-12
    assert abs(wbr["new_share_rounded"] - SHARE_ROUNDED) < 1e-12
    assert abs(wbr["existing_growth_avg"] - GROWTH_AVG) < 1e-6
    assert abs(values["Inputs_v2"][(150, 3)] - RENEWAL) < 1e-12
    # Python's recomputation agrees with Excel to 1e-9
    stats = attrition_cr.python_stats(cr["workbook_inputs"]["customers"], cr["years"], 0.0,
                                      cr["workbook_inputs"]["lost_rule"])
    assert attrition_cr.compare_rates(wbr, stats, cr["years"]) == []
    # tie-out rows: FSA revenue found for every customer year, difference 0
    lay = attrition_cr.Layout(n, 4)
    for k in range(4):
        assert abs(values["Attrition"][(lay.total + 2, lay.raw(k))]) < 1e-6
    # CR revenue rows are finite numbers (stub, then the projection years)
    cr_vals = values["CR"]
    from openpyxl import load_workbook
    tpl_cr = load_workbook(attrition_cr.MODEL_TEMPLATE)["CR"]
    for row in (9, 57, 59, 71):
        for col in range(4, 13):                                    # D:L, where the template has a formula
            if tpl_cr.cell(row, col).value is None:
                continue
            v = cr_vals.get((row, col))
            assert isinstance(v, (int, float)) and math.isfinite(v), ("CR", row, col, v)
    assert cr_vals[(64, 3)] == pytest.approx(RENEWAL)
    # remaining CR errors trace to blank upstream inputs (WACC, contributory assets), nothing broken
    pend = attrition_cr.pending_upstream(load_workbook(out), values, "CR")
    assert pend["pass"], pend["broken"][:10]
