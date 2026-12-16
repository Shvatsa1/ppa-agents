"""gt_top_n lost rule and customer exclusions: the sheet's formulas (evaluated by calc.py) against python_stats,
and hand results on a small fictional panel."""
from openpyxl import load_workbook

from ppa.excel import attrition_cr as A
from ppa.excel import calc

YEARS = [2021, 2022, 2023]
# base-year (2021) revenue ranks: Alpha 500, Beta 300, Gamma 300 (tie), Delta 40, Echo 20, Foxtrot 10
ROWS = [
    {"name": "Alpha", "values": {"2021": 500, "2022": 0, "2023": 0}},       # top: never counted lost
    {"name": "Beta", "values": {"2021": 300, "2022": 320, "2023": 350}},
    {"name": "Gamma", "values": {"2021": 300, "2022": 310, "2023": 0}},     # top (tie at N-th place)
    {"name": "Delta", "values": {"2021": 40, "2022": 0, "2023": 0}},        # lost in 2022
    {"name": "Echo", "values": {"2021": 20, "2022": 25, "2023": 0}},        # lost in 2023
    {"name": "Foxtrot", "values": {"2021": 10, "2022": 0, "2023": 12}},     # returns: not lost under template
    {"name": "Golf", "values": {"2021": 0, "2022": 30, "2023": 35}},        # new
]


def _sheet(rows, n):
    wb = load_workbook(A.MODEL_TEMPLATE)
    lay = A.resize_attrition(wb, 100, len(YEARS), "gt_top_n", n)
    A.fill_attrition(wb, lay, rows, YEARS[0], YEARS)
    return wb, lay


def test_hand_results_top_2_with_a_tie():
    s = A.python_stats(ROWS, YEARS, rule="gt_top_n", top_n=2)
    assert set(s["top_customers"]) == {"alpha", "beta", "gamma"}       # 300 ties at the 2nd place
    assert s["top_cut"] == 300
    assert s["others_base"] == 70                                       # 40 + 20 + 10
    assert s["lost"] == {2022: 40.0, 2023: 20.0}
    assert abs(s["attrition_avg_others"] - (40 / 70 + 20 / 70) / 2) < 1e-12
    share_last = 350 / (350 + 35 + 12)                                  # Beta only has 2023 revenue among the top
    assert abs(s["attrition_avg"] - s["attrition_avg_others"] * (1 - share_last)) < 1e-12


def test_n_zero_is_the_template_rule():
    a = A.python_stats(ROWS, YEARS, rule="gt_top_n", top_n=0)
    b = A.python_stats(ROWS, YEARS, rule="template")
    for key in ("lost", "attrition_pct", "attrition_avg", "attrition_rounded"):
        assert a[key] == b[key], key


def test_workbook_formulas_agree_with_python_and_store_without_excel():
    for n in (0, 2, 3, 50):
        wb, lay = _sheet(ROWS, n)
        assert A.top_n_row(wb["Attrition"]) == lay.total + A.TOP_N_ROW
        c = calc.Calc(wb)
        got = {}
        for key, (r, col) in {"avg": (lay.total + 7, 4), "used": (lay.total + 9, 4),
                              "others": (lay.total + 24, 4)}.items():
            got[key] = c.value("Attrition", r, col)                     # raises on an error or unsupported function
        s = A.python_stats(ROWS, YEARS, rule="gt_top_n", top_n=n)
        assert abs(got["avg"] - s["attrition_avg"]) < 1e-9, (n, got, s["attrition_avg"])
        assert abs(got["others"] - s["attrition_avg_others"]) < 1e-9, n
        assert abs(got["used"] - s["attrition_used"]) < 1e-9, n


def test_other_rules_write_no_top_n_rows():
    wb = load_workbook(A.MODEL_TEMPLATE)
    lay = A.resize_attrition(wb, 100, 3, "template")
    assert A.top_n_row(wb["Attrition"]) is None
    assert wb["Attrition"].cell(lay.total + A.TOP_N_ROW, 2).value is None


def test_typed_n_is_read_back_as_an_override(tmp_path):
    wb, lay = _sheet(ROWS, 4)
    wb["Attrition"].cell(lay.total + A.TOP_N_ROW, 4).value = 7
    path = tmp_path / "m.xlsx"
    wb.save(path)
    assert A.read_overrides(path)["top_n"] == 7


def test_exclusions_drop_confirmed_merged_names_only():
    rows = ROWS + [{"name": "Alpha Inc", "merge_into": "Alpha", "values": {"2021": 5, "2022": 0, "2023": 0}}]
    ex = [{"name": "alpha", "reason": "related_party", "status": "confirmed"},
          {"name": "Beta", "reason": "not_a_customer", "status": "suggested"}]
    kept, left = A.apply_exclusions(rows, ex)
    assert left == ["Alpha"]
    assert [r["name"] for r in kept] == ["Beta", "Gamma", "Delta", "Echo", "Foxtrot", "Golf"]
    assert A.excluded_names(ex) == {"alpha": "related_party"}
    assert A.excluded_names(ex, include_suggested=True) == {"alpha": "related_party", "beta": "not_a_customer"}


def test_large_in_calc():
    wb, lay = _sheet(ROWS, 2)
    assert calc.Calc(wb).value("Attrition", lay.total + 21, 4) == 300
