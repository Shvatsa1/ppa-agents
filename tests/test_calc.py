"""Cached formula results: what previews and Protected View show without recalculating."""
from openpyxl import Workbook, load_workbook

from ppa.excel.calc import Calc, XlError, cache_values


def _wb():
    wb = Workbook()
    ws = wb.active
    ws.title = "FSA-PL"
    md = wb.create_sheet("Master Data")
    md.append(["key", "FY24", "FY25"])
    md.append(["Revenue", 100, 120])
    md.append(["revenue", 5, 5])                     # SUMIFS criteria are case-insensitive
    md.append(["Costs", 40, None])
    md.append(["Cost*", 1, 1])                       # a literal star, only matched with ~*
    ws["C12"] = "=SUMIFS('Master Data'!$B$2:$B$20,'Master Data'!$A$2:$A$20,\"Revenue\")"
    ws["C16"] = "=SUMIFS('Master Data'!$B$2:$B$20,'Master Data'!$A$2:$A$20,\"Costs\")"
    ws["C15"] = "=SUM(C12:C14)"
    ws["C17"] = "=C15-C16"
    ws["C18"] = "=C17/C15"
    ws["C19"] = "=C17/C20"                           # blank divisor
    ws["C20"] = None
    ws["C21"] = "=AVERAGE(C30:C33)"                  # no numbers
    ws["C22"] = "=MEDIAN(C12,C16,C17)"
    ws["C23"] = "=SUMIF('Master Data'!A2:A20,\"Cost~*\",'Master Data'!C2:C20)"
    ws["C24"] = "=IFERROR(C19,0)"
    ws["C25"] = "=#REF!"
    ws["C26"] = "=C27+1"
    ws["C27"] = "Na"
    ws["C28"] = "=-C17%"
    return wb


def test_evaluates_gt_formula_shapes():
    wb = _wb()
    c = Calc(wb)
    v = lambda ref: c.value("FSA-PL", wb["FSA-PL"][ref].row, wb["FSA-PL"][ref].column)
    assert v("C12") == 105 and v("C15") == 105 and v("C17") == 65
    assert abs(v("C18") - 65 / 105) < 1e-12
    assert v("C22") == 65 and v("C23") == 1 and v("C24") == 0 and v("C28") == -0.65
    for ref, code in (("C19", "#DIV/0!"), ("C21", "#DIV/0!"), ("C25", "#REF!"), ("C26", "#VALUE!")):
        try:
            v(ref)
            raise AssertionError(ref)
        except XlError as e:
            assert e.code == code


def test_results_stored_in_file_and_formulas_kept(tmp_path):
    wb = _wb()
    p = tmp_path / "o.xlsx"
    wb.save(p)
    stats = cache_values(p, wb)
    assert stats == {"cached": 13, "errors": 4, "skipped": 0}
    vals, forms = load_workbook(p, data_only=True)["FSA-PL"], load_workbook(p)["FSA-PL"]
    assert vals["C15"].value == 105 and vals["C17"].value == 65
    assert vals["C19"].value == "#DIV/0!"
    assert forms["C15"].value == "=SUM(C12:C14)"                 # the formula is still the authority
    assert load_workbook(p)["Master Data"]["A2"].value == "Revenue"
