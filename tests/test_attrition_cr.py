"""GT's Attrition sheet: formula shape against the template, resizing, references, lost rules, calc.py."""
import re

from openpyxl import load_workbook

from ppa.excel import attrition_cr as A
from ppa.excel import calc


def _template():
    return load_workbook(A.MODEL_TEMPLATE)


def _sheet_cells(ws, min_row=9):
    return {c.coordinate: c.value for row in ws.iter_rows(min_row=min_row) for c in row if c.value is not None}


def test_generator_reproduces_the_template_at_100_by_4():
    ws = _template()["Attrition"]
    assert A.detect_layout(ws) == (100, 4)
    gen = {**A.attrition_formulas(100, 4, "template"), **A.attrition_texts(100, 4)}
    assert _sheet_cells(ws) == gen


def test_first_drop_rule_changes_only_the_lost_block():
    tpl = A.attrition_formulas(100, 4, "template")
    d2 = A.attrition_formulas(100, 4, "first_drop")
    lay = A.Layout(100, 4)
    lost_cols = {re.sub(r"\d", "", f"{A.L(lay.lost(k))}") for k in range(1, 4)}
    changed = {k for k in tpl if tpl[k] != d2[k]}
    assert changed and all(re.sub(r"\d", "", k) in lost_cols and int(re.sub(r"\D", "", k)) >= 11 for k in changed)
    assert d2["O11"] == "=IF(AND(J11>Inputs_v2!$C$144,K11<=Inputs_v2!$C$144),J11,0)"
    assert d2["P11"] == ("=IF(AND(J11>Inputs_v2!$C$144,COUNTIF(K11:K11,\">\"&Inputs_v2!$C$144)=1,"
                         "L11<=Inputs_v2!$C$144),J11,0)")
    gt = A.attrition_formulas(100, 4, "gt_next_year")
    assert gt["O11"] == "=IF(AND(J11>Inputs_v2!$C$144,K11<=Inputs_v2!$C$144,L11<=Inputs_v2!$C$144),J11,0)"
    assert gt["Q11"] == d2["Q11"]                       # last year: no following year to test


def test_resize_to_180_by_6_and_references_follow_labels():
    wb = _template()
    lay = A.resize_attrition(wb, 180, 6, "first_drop")
    ws = wb["Attrition"]
    assert A.detect_layout(ws) == (180, 6)
    got = {k: v for k, v in _sheet_cells(ws).items() if isinstance(v, str) and v.startswith("=")}
    assert got == A.attrition_formulas(180, 6, "first_drop")
    # blocks: 6 raw, 6 merged, then 5 lost, 5 new, 5 existing
    assert [lay.raw(0), lay.merged(0), lay.lost(1), lay.new(1), lay.exist(1)] == [5, 12, 19, 25, 31]
    # every reference into Attrition from another sheet lands on the row carrying the right label
    want = {"C149": "Average new customer share, rounded up", "D149": "Average new customer share, rounded up",
            "C150": "Attrition rate used", "D150": "Average attrition, rounded up",
            "C151": "Average growth - existing customers", "D151": "Average growth - existing customers"}
    refs = 0
    for sh in wb.worksheets:
        if sh.title == "Attrition":
            continue
        for row in sh.iter_rows():
            for c in row:
                if isinstance(c.value, str) and "Attrition!" in c.value:
                    for col, r in re.findall(r"Attrition!\$?([A-Z]+)\$?(\d+)", c.value):
                        assert ws.cell(int(r), 2).value == want[c.coordinate], (sh.title, c.coordinate)
                        refs += 1
    assert refs == 6


def test_fill_writes_values_only_and_refuses_formulas():
    wb = _template()
    lay = A.resize_attrition(wb, 100, 2)
    A.fill_attrition(wb, lay, [{"name": "Alpha", "merge_into": None, "values": {"2021": 5, "2022": 0}}], 2021,
                     [2021, 2022])
    ws = wb["Attrition"]
    assert ws["B11"].value == "Alpha" and ws["E11"].value == 5 and ws["F11"].value == 0
    assert ws["D11"].value.startswith("=")
    import pytest
    with pytest.raises(ValueError):
        A.write_text(ws["D11"], "x")


def _sheet_with(rows, years, rule="first_drop", threshold=None):
    wb = _template()
    lay = A.resize_attrition(wb, 100, len(years), rule)
    A.fill_attrition(wb, lay, rows, years[0], years)
    if threshold is not None:
        wb["Inputs_v2"]["C144"] = threshold
    return wb, lay


def test_rules_by_hand_on_a_small_panel():
    # values by year 2021..2024; hand results under each rule written next to them
    rows = [
        {"name": "Drop and return", "values": {"2021": 50, "2022": 0, "2023": 40, "2024": 45}},
        {"name": "Drop one year then gone", "values": {"2021": 30, "2022": 10, "2023": 0, "2024": 0}},
        {"name": "Drop in last year", "values": {"2021": 20, "2022": 20, "2023": 20, "2024": 0}},
        {"name": "Stable", "values": {"2021": 100, "2022": 100, "2023": 100, "2024": 100}},
    ]
    years = [2021, 2022, 2023, 2024]
    expect = {
        # D2: lost the first year it drops, even if it returns
        "first_drop": {2022: 50, 2023: 30, 2024: 20},
        # GT's variant: the next year must also be zero -> the returning customer is never lost
        "gt_next_year": {2022: 0, 2023: 30, 2024: 20},
        # template: zero to the last year
        "template": {2022: 0, 2023: 30, 2024: 20},
    }
    for rule, lost in expect.items():
        wb, lay = _sheet_with(rows, years, rule)
        c = calc.Calc(wb)
        for k, y in enumerate(years[1:], 1):
            assert c.value("Attrition", lay.total + 5, lay.raw(k)) == lost[y], (rule, y)
        st = A.python_stats(rows, years, 0.0, rule)
        assert {y: st["lost"][y] for y in years[1:]} == lost
        base = 200
        assert abs(c.value("Attrition", lay.total + 7, 4) - sum(lost.values()) / 3 / base) < 1e-12


def test_threshold_and_override():
    rows = [{"name": "Small", "values": {"2021": 5, "2022": 2}}, {"name": "Big", "values": {"2021": 95, "2022": 95}}]
    wb, lay = _sheet_with(rows, [2021, 2022], threshold=3)
    c = calc.Calc(wb)
    assert c.value("Attrition", lay.total + 5, lay.raw(1)) == 5           # 2 <= 3: lost at base revenue 5
    assert c.value("Attrition", lay.total + 8, 4) == 0.05
    wb["Inputs_v2"]["C145"] = 0.2
    c = calc.Calc(wb)
    assert c.value("Attrition", lay.total + 9, 4) == 0.2
    assert abs(c.value("Inputs_v2", 150, 3) - 0.8) < 1e-12


def test_roundup_is_not_fooled_by_binary_noise():
    assert calc._round_dir(0.07, 2, True) == 0.07
    assert calc._round_dir(0.0700001, 2, True) == 0.08
    assert calc._round_dir(-0.071, 2, True) == -0.08
    assert A._roundup(0.07) == 0.07 and A._roundup(0.29 / 3 * 3) == 0.29


def test_no_ref_errors_in_template_and_attrition_has_no_errors_after_fill():
    wb = _template()
    for ws in wb.worksheets:
        for row in ws.iter_rows():
            for c in row:
                assert not (isinstance(c.value, str) and "#REF!" in c.value), (ws.title, c.coordinate)
    wb, lay = _sheet_with([{"name": "A", "values": {"2021": 1, "2022": 1, "2023": 0}}], [2021, 2022, 2023])
    c = calc.Calc(wb)
    for (r, col), cell in list(wb["Attrition"]._cells.items()):
        if isinstance(cell.value, str) and cell.value.startswith("="):
            v = c.value("Attrition", r, col)               # raises XlError on any error value
            if r >= lay.total:
                v = 0.0 if v is None else v                # a blank reached by reference shows as 0
                assert isinstance(v, (int, float)) and not isinstance(v, bool) and v == v, (r, col, v)   # summary rows: finite numbers


def test_pending_upstream_separates_pending_from_broken():
    from openpyxl import Workbook
    wb = Workbook()
    cr = wb.active
    cr.title = "CR"
    dcf = wb.create_sheet("DCF")
    cr["A1"] = "=10/DCF!A1"          # DCF!A1 blank: pending upstream input
    cr["A2"] = "=A1*2"               # inherits the pending error
    cr["A3"] = "=10/B3"              # B3 on CR itself is blank: not an upstream input -> broken
    cr["A4"] = "=Missing!A1"         # #REF!
    values = {"CR": {(1, 1): "#DIV/0!", (2, 1): "#DIV/0!", (3, 1): "#DIV/0!", (4, 1): "#REF!"}, "DCF": {}}
    res = A.pending_upstream(wb, values, "CR")
    assert sorted(res["pending"]) == ["A1", "A2"] and sorted(res["broken"]) == ["A3", "A4"]
    assert not res["pass"]
