"""The workbook a run fills in, and GT's look on it."""
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from openpyxl import load_workbook

from app.routes import workbook as screen
from ppa.excel import look
from ppa.config import ROOT
from ppa.state import store as deals
from ppa.state.models import DealMeta
from ppa.workbook import changes, store, update, view
from ppa.workbook.session import Case, parse

TEMPLATE = ROOT / "templates" / "GT_PPA_Model_Template.xlsx"


@pytest.fixture(scope="module")
def dressed():
    wb = load_workbook(TEMPLATE)
    look.dress(wb)
    return wb


def test_the_look_changes_no_value_and_no_layout(dressed):
    plain = load_workbook(TEMPLATE)
    assert dressed.sheetnames == plain.sheetnames
    for ws in plain:
        want = {k: c.value for k, c in ws._cells.items() if c.value is not None}
        assert {k: c.value for k, c in dressed[ws.title]._cells.items() if c.value is not None} == want, ws.title


@pytest.mark.parametrize("sheet, cell, label", [
    ("Summary", "B8", "PURCHASE PRICE ALLOCATION"), ("Summary", "B37", "GOODWILL ACQUIRED"),
    ("Consideration", "B8", "Computation of Fair Value"), ("CR", "B7", "Particulars"), ("CR", "B41", "Total Value of Customer"),
    ("CC", "B37", "Total Value of Customer"), ("Brand", "B35", "Total Value of Brand"), ("Workforce", "B9", "Designation"),
    ("Contributory Assets", "B7", "Contributory Assets"), ("WACC_US", "B29", "Weighted Average Cost"), ("WARA", "B8", "Assets"),
    ("DCF", "B7", "Discounted Cash Flow"), ("DCF", "B63", "Gross Enterprise Value"), ("DCF", "B70", "Fair Equity Value"),
    ("DCF", "B74", "IRR"), ("Earnout", "B7", "Particulars"), ("Revenue Disc Rate", "B24", "Short-term WACC"),
    ("Operational Leverage", "B8", "Fixed Cost")])
def test_header_and_result_rows_are_white_on_black(dressed, sheet, cell, label):
    c = dressed[sheet][cell]
    assert str(c.value).startswith(label)
    assert c.fill.fgColor.rgb == look.BLACK and c.font.color.rgb == look.WHITE and c.font.b


def test_columns_fit_what_they_show():
    wb = load_workbook(TEMPLATE)
    look.dress(wb)
    ws = wb["DCF"]
    need = look.widths(ws, lambda c: "1,234,567,890.12" if c.coordinate == "E9" else view.shown(c.value, c.number_format)
                       if not str(c.value).startswith("=") else "1.00")
    assert need[5] > len("1,234,567,890.12") and need[1] == look.NARROW
    look.fit(wb["FSA-PL"], lambda c: "12 Months" if c.coordinate == "J11" else "")
    assert wb["FSA-PL"].column_dimensions["J"].width > len("12 Months")


def test_a_percentage_can_be_typed_three_ways(dressed):
    cell = dressed["Inputs_v2"]["C118"]
    assert "%" in cell.number_format
    assert [parse(x, cell) for x in ("15", "15%", "0.15")] == [0.15, 0.15, 0.15]


def test_the_workbook_opens_during_the_first_run_and_is_edited_after_it(monkeypatch):
    deal = "hand-over"
    deals.create_deal(DealMeta(id=deal, name="Example"))
    run = deals.deal_dir(deal) / "run-1"
    run.mkdir(parents=True)
    wb = load_workbook(TEMPLATE)
    for name in ("Rf_US", "CIQ", "CRP", "IRP"):          # long tables this test does not read
        wb[name].delete_rows(20, wb[name].max_row)
    wb.save(run / "model.xlsx")
    going = SimpleNamespace(on=True)
    monkeypatch.setattr("ppa.orchestrator.runner.is_running", lambda _: going.on)
    app = FastAPI()
    app.include_router(screen.router)
    client = TestClient(app)
    client.cookies.set("ppa_case_person", "Tester")
    edit = {"sheet": "Inputs_v2", "cell": "C118", "value": "15%"}

    update.model_written(deal, "run-1/model.xlsx", final=False)
    assert client.get(f"/deals/{deal}/workbook").json()["filling"]
    assert client.post(f"/deals/{deal}/workbook/edit", json=edit).status_code == 409

    update.model_written(deal, "run-1/model.xlsx")
    going.on = False
    assert [(v["n"], v["note"]) for v in changes.versions(deal)] == [(1, "First build")]
    assert client.post(f"/deals/{deal}/workbook/edit", json=edit).status_code == 200

    update.model_written(deal, "run-1/model.xlsx", final=False)      # a later run part-way: nothing moves
    assert not update.waiting(deal) and Case(deal).wb["Inputs_v2"]["C118"].value == 0.15
    assert store.exists(deal)


def test_a_calculated_cell_takes_a_formula_with_a_reason_and_can_be_restored(monkeypatch):
    deal = "override"
    deals.create_deal(DealMeta(id=deal, name="Example"))
    run = deals.deal_dir(deal) / "run-1"
    run.mkdir(parents=True)
    wb = load_workbook(TEMPLATE)
    for name in ("Rf_US", "CIQ", "CRP", "IRP"):
        wb[name].delete_rows(20, wb[name].max_row)
    wb.save(run / "model.xlsx")
    monkeypatch.setattr("ppa.orchestrator.runner.is_running", lambda _: False)
    update.model_written(deal, "run-1/model.xlsx")
    app = FastAPI()
    app.include_router(screen.router)
    client = TestClient(app)
    client.cookies.set("ppa_case_person", "Tester")
    url = f"/deals/{deal}/workbook"
    case = Case(deal)
    ws = case.wb["Inputs_v2"]
    row, col = next((r, c) for (r, c), cell in ws._cells.items()
                    if isinstance(cell.value, str) and cell.value.startswith("=") and case.may_override("Inputs_v2", r, c))
    coord = f"{ws.cell(row, col).column_letter}{row}"
    gt = ws.cell(row, col).value

    assert client.get(f"{url}/cell?sheet=Inputs_v2&row={row}&col={col}").json()["override"]
    refused = client.post(f"{url}/edit", json={"sheet": "Inputs_v2", "cell": coord, "value": "=1+1"})
    assert refused.status_code == 422 and "reason" in refused.json()["message"]
    done = client.post(f"{url}/edit", json={"sheet": "Inputs_v2", "cell": coord, "value": "=1+1", "reason": "Agreed with GT"})
    assert done.status_code == 200 and done.json()["cells"]["Inputs_v2"][str(row)][str(col)]["v"] == 2
    listed = next(c for c in client.get(f"{url}/changes").json()["changes"] if c["cell"] == coord)
    assert listed["reason"] == "Agreed with GT" and listed["needs_reason"] and listed["restore"] == gt

    client.post(f"{url}/edit", json={"sheet": "Inputs_v2", "cell": coord, "value": gt, "reason": "Formula restored"})
    assert not [c for c in client.get(f"{url}/changes").json()["changes"] if c["cell"] == coord]

    client_tab = "FS_v1 test"
    assert not case.may_override(client_tab, 1, 1)


def test_widths_and_hidden_lines_are_kept_and_downloaded(monkeypatch):
    deal = "layout"
    deals.create_deal(DealMeta(id=deal, name="Example"))
    run = deals.deal_dir(deal) / "run-1"
    run.mkdir(parents=True)
    wb = load_workbook(TEMPLATE)
    for name in ("Rf_US", "CIQ", "CRP", "IRP"):
        wb[name].delete_rows(20, wb[name].max_row)
    wb.save(run / "model.xlsx")
    monkeypatch.setattr("ppa.orchestrator.runner.is_running", lambda _: False)
    update.model_written(deal, "run-1/model.xlsx")
    app = FastAPI()
    app.include_router(screen.router)
    client = TestClient(app)
    url = f"/deals/{deal}/workbook"

    client.post(f"{url}/layout", json={"sheet": "Summary", "cols": {"3": 300}, "hide": {"rows": [4], "cols": [6]}})
    shown = client.get(f"{url}/sheet/Summary").json()
    assert shown["widths"]["3"] == 300 and shown["widths"]["6"] == 0 and 4 in shown["hidden"]

    out = store.folder(deal) / "check.xlsx"
    changes.save_workbook(Case(deal), out, 1)
    ws = load_workbook(out)["Summary"]
    assert ws.column_dimensions["C"].width == round((300 - 5) / 7, 2)
    assert ws.column_dimensions["F"].hidden and ws.row_dimensions[4].hidden

    client.post(f"{url}/layout", json={"sheet": "Summary", "show_all": True})
    shown = client.get(f"{url}/sheet/Summary").json()
    assert shown["widths"].get("6") != 0 and 4 not in shown["hidden"]
