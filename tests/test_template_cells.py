"""A named cell of GT's model follows the analyst's row inserts and deletes in a case."""
import pytest
from openpyxl import load_workbook
from openpyxl.utils import get_column_letter

from ppa.config import ROOT
from ppa.excel import cells
from ppa.state import store as deals
from ppa.state.models import DealMeta
from ppa.workbook import update
from ppa.workbook.session import Case

TEMPLATE = ROOT / "templates" / "GT_PPA_Model_Template.xlsx"


def _model(deal: str, run: str, tax: float | None = None, customers: int = 0) -> str:
    folder = deals.deal_dir(deal) / run
    folder.mkdir(parents=True)
    wb = load_workbook(TEMPLATE)
    for name in ("Rf_US", "CIQ", "CRP", "IRP"):          # long tables this test does not read
        wb[name].delete_rows(20, wb[name].max_row)
    if tax is not None:
        sheet, cell = cells.ref("dcf.tax_rate")
        wb[sheet][cell] = tax
    first = cells.row("attrition.first_customer")
    for i in range(customers):                         # a candidate whose customer list changed in many cells
        wb["Attrition"].cell(first + i, 2, f"Customer {i + 1}")
    wb.save(folder / "model.xlsx")
    return f"{run}/model.xlsx"


def test_every_named_cell_is_in_the_template():
    wb = load_workbook(TEMPLATE)
    m = cells._map()
    for kind in ("cells", "blocks", "rows"):
        for name, e in (m.get(kind) or {}).items():
            assert e["sheet"] in wb.sheetnames, name


def test_a_new_figure_lands_on_the_row_the_analyst_moved_and_never_on_a_deleted_one(monkeypatch):
    monkeypatch.setattr("ppa.orchestrator.runner.is_running", lambda _: False)
    deal = "cell-map"
    deals.create_deal(DealMeta(id=deal, name="Example"))
    update.model_written(deal, _model(deal, "run-1"))
    sheet, at = cells.ref("dcf.tax_rate")
    row = int(at[1:])

    Case(deal).act({"type": "insert_rows", "sheet": sheet, "before": row, "count": 1}, "Tester")
    case = Case(deal)
    assert cells.cell("dcf.tax_rate", case) == f"C{row + 1}"

    update.model_written(deal, _model(deal, "run-2", tax=0.2517))
    if update.waiting(deal):
        update.apply(deal, {}, "Tester")
    case = Case(deal)
    sheet, r, c = case.at("dcf.tax_rate")
    assert (r, c) == (row + 1, 3)
    assert case.wb[sheet].cell(r, c).value == 0.2517      # written on the moved row
    assert case.value(sheet, r, c) == 0.2517              # and read back from it
    assert case.wb[sheet].cell(row, c).value is None      # the inserted row stays blank

    # the one formula reading the tax row is typed over first, else the delete is refused
    reader = next((ws.title, cell.coordinate) for ws in case.wb for cell in ws._cells.values()
                  if isinstance(cell.value, str) and cell.value.replace("$", "") == f"={sheet}!C{row + 1}")
    case.act({"type": "set", "sheet": reader[0], "cell": reader[1], "value": "25%", "reason": "Agreed with GT"}, "Tester")
    Case(deal).act({"type": "delete_rows", "sheet": sheet, "before": row + 1, "count": 1}, "Tester")
    case = Case(deal)
    with pytest.raises(cells.Gone):
        case.at("dcf.tax_rate")

    update.model_written(deal, _model(deal, "run-3", tax=0.30))
    if update.waiting(deal):
        update.apply(deal, {}, "Tester")
    case = Case(deal)
    assert 0.30 not in {cell.value for cell in case.wb[sheet]._cells.values()}   # refused: nowhere to go


def test_shift_and_unshift_agree():
    class Moved:
        moves = {"Inputs_v2": [(55, 2), (10, -1)]}
        col_moves = {"Inputs_v2": [(2, 1)]}
    case = Moved()
    assert cells.shift("Inputs_v2", "C118", case) == "D119"
    assert cells.unshift("Inputs_v2", "D119", case) == "C118"
    assert cells.unshift("Inputs_v2", "D55", case) is None        # a row the analyst added
    with pytest.raises(cells.Gone):
        cells.shift("Inputs_v2", "C10", case)


def test_a_figure_typed_in_an_added_row_does_not_break_the_update_of_a_changed_list(monkeypatch):
    monkeypatch.setattr("ppa.orchestrator.runner.is_running", lambda _: False)
    deal = "cell-map-list"
    deals.create_deal(DealMeta(id=deal, name="Example"))
    update.model_written(deal, _model(deal, "run-1"))
    first = cells.row("attrition.first_customer")
    Case(deal).act({"type": "insert_rows", "sheet": "Attrition", "before": first, "count": 1}, "Tester")
    Case(deal).act({"type": "set", "sheet": "Attrition", "cell": f"B{first}", "value": "Added by hand"}, "Tester")

    update.model_written(deal, _model(deal, "run-2", customers=12))
    rows = update.preview(deal)["rows"]
    listed = [r for r in rows if r["sheet"] == "Attrition"]
    assert listed and listed[0]["cell"] is None and not listed[0]["typed"]     # one summary row, not the typed cell


def test_a_change_to_a_deleted_row_is_listed_with_what_the_row_held_and_never_applied(monkeypatch):
    monkeypatch.setattr("ppa.orchestrator.runner.is_running", lambda _: False)
    deal = "cell-map-deleted"
    deals.create_deal(DealMeta(id=deal, name="Example"))
    update.model_written(deal, _model(deal, "run-1", tax=0.25))
    sheet, at = cells.ref("dcf.tax_rate")
    row = int(at[1:])
    case = Case(deal)
    reader = next((ws.title, cell.coordinate) for ws in case.wb for cell in ws._cells.values()
                  if isinstance(cell.value, str) and cell.value.replace("$", "") == f"={sheet}!{at}")
    case.act({"type": "set", "sheet": reader[0], "cell": reader[1], "value": "25%", "reason": "Agreed with GT"}, "Tester")
    Case(deal).act({"type": "delete_rows", "sheet": sheet, "before": row, "count": 1}, "Tester")
    label = load_workbook(TEMPLATE)[sheet].cell(row, 2).value

    update.model_written(deal, _model(deal, "run-2", tax=0.30))
    gone = [r for r in update.preview(deal)["rows"] if r.get("gone")]
    assert len(gone) == 1 and gone[0]["gt_cell"] == at
    held = gone[0]["current"]
    assert held not in ("", "blank") and "25" in held
    assert gone[0]["what"] == f"{(label or '').strip() or at} row was deleted (it held {held})"

    update.apply(deal, {f"{sheet}!{at}": "new"}, "Tester")
    case = Case(deal)
    assert 0.30 not in {cell.value for cell in case.wb[sheet]._cells.values()}


def test_a_change_to_a_deleted_column_is_listed_with_the_row_label_and_never_applied(monkeypatch):
    monkeypatch.setattr("ppa.orchestrator.runner.is_running", lambda _: False)
    deal = "cell-map-deleted-col"
    deals.create_deal(DealMeta(id=deal, name="Example"))
    update.model_written(deal, _model(deal, "run-1"))
    sheet, at = cells.ref("dcf.tax_rate")
    row = int(at[1:])
    case = Case(deal)
    col = next(c for c in range(4, case.wb[sheet].max_column + 1)          # a GT column no formula reads alone
               if not any(cc == c and cell.value not in (None, "") for (r, cc), cell in case.wb[sheet]._cells.items()))
    label = case.label_of(sheet, row, col)
    case.act({"type": "delete_cols", "sheet": sheet, "before": col, "count": 1}, "Tester")

    gt = f"{get_column_letter(col)}{row}"
    folder = deals.deal_dir(deal) / "run-2"
    _model(deal, "run-2")
    wb = load_workbook(folder / "model.xlsx")
    wb[sheet][gt] = 0.30
    wb.save(folder / "model.xlsx")
    update.model_written(deal, "run-2/model.xlsx")
    gone = [r for r in update.preview(deal)["rows"] if r.get("gone")]
    assert len(gone) == 1 and gone[0]["gt_cell"] == gt
    assert gone[0]["what"] == f"{label or gt} column was deleted (it held blank)"

    update.apply(deal, {f"{sheet}!{gt}": "new"}, "Tester")
    assert 0.30 not in {cell.value for cell in Case(deal).wb[sheet]._cells.values()}
