"""Cell ownership, what may be written, and the fiscal year-end the platform asks for."""
import pytest
from openpyxl import load_workbook

from ppa.excel.attrition_cr import MODEL_TEMPLATE
from ppa.excel.contributions import CellWrite, apply, pending_inputs
from ppa.excel.ownership import AGENT_FORMULA_CELLS, OWNERSHIP, STATEMENT_RANGES, VARIABLE
from ppa.orchestrator.step import apply_answer, parse_fye
from ppa.state.models import DealMeta, DealState, Question


def test_placeholders_are_pending_and_formulas_are_not_owned():
    wb = load_workbook(MODEL_TEMPLATE)
    try:
        pending = {(r["sheet"], r["cell"]): r for r in pending_inputs(wb, set())}
        assert pending[("Consideration", "F51")]["template_value"] == 1
        assert pending[("Consideration", "F51")]["agent"] == "consideration_fv"
        assert pending[("DCF", "D19")]["template_value"] == 0
        assert pending[("Inputs_v2", "C144")]["template_value"] == 0
        assert ("Inputs_v2", "C149") not in OWNERSHIP
        assert ("CIQ", "A3") not in pending          # variable table: owned, not listed
        assert OWNERSHIP[("CIQ", "A3")] == "comparables"
        assert ("CIQ", "CJ19") in AGENT_FORMULA_CELLS
        owned_fsa = next(key for key in OWNERSHIP if key[0] == "FSA-PL")
        assert owned_fsa in VARIABLE
        assert owned_fsa not in pending
        for sheet, rng in STATEMENT_RANGES:
            assert pending[(sheet, rng)]["agent"] == "data_entry"
            assert not any(s == sheet and ":" not in c for s, c in pending)
        partial = {(r["sheet"], r["cell"]): r for r in pending_inputs(wb, {("FSA-PL", owned_fsa[1])})}
        assert ("FSA-PL", STATEMENT_RANGES[0][1]) not in partial
        assert ("FSA -BS", STATEMENT_RANGES[1][1]) in partial
    finally:
        wb.close()


def test_apply_refuses_unowned_and_formulas_and_skips_suggested():
    wb = load_workbook(MODEL_TEMPLATE)
    try:
        skipped = apply(wb, [CellWrite("Inputs_v2", "C20", "Northwind", agent="deal", status="suggested")], wb)
        assert skipped.skipped_status and not skipped.written
        assert wb["Inputs_v2"]["C20"].value in (None, "")

        written = apply(wb, [CellWrite("Inputs_v2", "C20", "Northwind", agent="deal",
                                       state_path="deal.acquirer")], wb)
        assert written.written[0]["value"] == "Northwind"

        refused = apply(wb, [CellWrite("Inputs_v2", "C22", 1, agent="deal")], wb)
        assert any(item.endswith("C22") for item in refused.refused_not_owned)
        assert not any(row["cell"] == "C22" for row in refused.written)

        formula = apply(wb, [CellWrite("Inputs_v2", "C21", formula="=1+1", agent="deal")], wb)
        assert any(item.endswith("C21") for item in formula.refused_formula)
    finally:
        wb.close()


def test_fiscal_year_end_is_stored_from_the_answer_and_has_no_default():
    state = DealState(deal=DealMeta(id="t", name="t"), questions=[Question(
        id="deal:fiscal_year_end", agent="data_entry", field_path="deal.fiscal_year_end",
        text="What is the fiscal year-end? Enter it as MM-DD.", blocking=True)])
    assert state.deal.fiscal_year_end is None
    apply_answer(state, "deal:fiscal_year_end", "03-31")
    assert state.deal.fiscal_year_end == "03-31"
    with pytest.raises(ValueError):
        apply_answer(state, "deal:fiscal_year_end", "31-03")
    assert state.deal.fiscal_year_end == "03-31"
    with pytest.raises(ValueError):
        parse_fye("02-31")


def test_reupload_records_an_override(tmp_path):
    import json
    from openpyxl import Workbook
    from ppa.excel.contributions import record_model_overrides
    book = Workbook()
    book.active.title = "Inputs_v2"
    book["Inputs_v2"]["C20"] = "Changed"
    path = tmp_path / "model.xlsx"
    book.save(path)
    sidecar = tmp_path / "model_inputs.json"
    sidecar.write_text(json.dumps({"cells": [{
        "sheet": "Inputs_v2", "cell": "C20", "value": "Buyer Co", "agent": "deal",
        "state_path": "deal.acquirer", "sources": []}]}), encoding="utf-8")
    state = DealState(deal=DealMeta(id="t", name="t", acquirer="Buyer Co"))
    changed = record_model_overrides(state, path, sidecar)
    assert changed == ["deal.acquirer"]
    assert state.deal.acquirer == "Changed"


def test_header_uses_the_next_fiscal_year_end():
    from datetime import date
    from ppa.excel.contributions import excel_serial
    from ppa.excel.model import header_writes
    state = DealState(deal=DealMeta(
        id="t", name="t", acquirer="Buyer Co", target="Target Co",
        valuation_date="2024-06-30", fiscal_year_end="03-31"))
    cells = {w.cell: w.value for w in header_writes(state)}
    assert cells["C23"] == excel_serial(date(2024, 6, 30))
    assert cells["C24"] == excel_serial(date(2025, 3, 31))


def test_export_each_step_is_on_in_config():
    from ppa.config import load_yaml
    assert load_yaml("platform")["EXPORT_EACH_STEP"] is True


def test_market_command_uses_the_module_when_it_imports(monkeypatch, capsys):
    import sys
    import types
    mod = types.ModuleType("ppa.market.cli")

    def register(subparsers):
        market = subparsers.add_parser("market")
        commands = market.add_subparsers(dest="market_cmd", required=True)
        commands.add_parser("status")

    def run(args):
        print(f"ran {args.market_cmd}")
        return 7

    mod.register = register
    mod.run = run
    monkeypatch.setitem(sys.modules, "ppa.market.cli", mod)
    from ppa.__main__ import main
    assert main(["market", "status"]) == 7
    assert "ran status" in capsys.readouterr().out


def test_market_status_reports_a_missing_package(monkeypatch, capsys, tmp_path):
    from ppa.market import cli
    monkeypatch.setattr(cli, "manifest_path", lambda: tmp_path / "missing.json")
    from ppa.__main__ import main
    assert main(["market", "status"]) == 1
    assert "not installed" in capsys.readouterr().out


def test_assemble_returns_a_workbook_and_does_not_save(tmp_path):
    from datetime import date
    from openpyxl.workbook.workbook import Workbook
    from ppa.excel.contributions import excel_serial
    from ppa.excel.model import assemble
    state = DealState(deal=DealMeta(
        id="t", name="t", acquirer="Buyer Co", target="Target Co",
        valuation_date="2024-06-30", fiscal_year_end="03-31"))
    wb = assemble(state, tmp_path)
    try:
        assert isinstance(wb, Workbook)
        assert wb["Inputs_v2"]["C20"].value == "Buyer Co"
        assert wb["Inputs_v2"]["C21"].value == "Target Co"
        assert wb["Inputs_v2"]["C23"].value == excel_serial(date(2024, 6, 30))
        assert wb["Inputs_v2"]["C24"].value == excel_serial(date(2025, 3, 31))
        assert wb.calculation.iterate is True
        assert wb.calculation.iterateCount == 100
        assert wb.calculation.iterateDelta == 0.0001
        assert wb.calculation.fullCalcOnLoad is True
        assert list(tmp_path.iterdir()) == []
    finally:
        wb.close()


def test_write_model_saves_the_assembled_workbook(tmp_path, monkeypatch):
    from openpyxl import Workbook
    from ppa.agents.base import RunContext
    from ppa.excel import model

    built = Workbook()
    built.assemble_report = {
        "notes": ["Attrition left as in the template (fewer than two years of customer data)."],
        "inputs": [{"sheet": "Inputs_v2", "cell": "C20", "value": "Buyer Co", "agent": "deal",
                    "state_path": "deal.acquirer", "sources": []}],
        "pending": [],
        "copied_cells": [("FSA-PL", "C15")],
        "cells_by_agent": {"deal": 1},
        "pending_count": 0,
        "refused_not_owned": [],
        "refused_formula": [],
        "skipped_status": [],
    }

    def fake_assemble(state, upload_dir, *, include_attrition=None):
        return built

    monkeypatch.setattr(model, "assemble", fake_assemble)
    monkeypatch.setattr("ppa.excel.calc.cache_values", lambda *args, **kwargs: {"cached": 0, "errors": 0, "skipped": 0})
    state = DealState(deal=DealMeta(id="t", name="t", acquirer="Buyer Co"))
    ctx = RunContext(deal_id="t", run_ts="run1", run_dir=tmp_path, upload_dir=tmp_path)
    report = model.write_model(state, ctx)
    assert (tmp_path / "model.xlsx").is_file()
    assert report["path"] == "run1/model.xlsx"
    assert report["cells_by_agent"]["deal"] == 1
    assert "copied_cells" not in report
    assert "inputs" not in report
    assert "Stored results for 0 formula cell(s)" in report["notes"][-1]


def test_a_dated_heading_sets_the_fiscal_year_end_and_fy_labels_do_not(tmp_path, monkeypatch):
    from openpyxl import Workbook
    from ppa.orchestrator.fye import year_ends_in_workbook
    from ppa.orchestrator.step import ensure_fiscal_year_end
    from ppa.state.models import FileRecord
    import ppa.config

    book = Workbook()
    book.active.append(["Particulars", "FY24", "FY23"])
    book.active.append(["Turnover", 1, 2])
    labels = tmp_path / "labels.xlsx"
    book.save(labels)
    assert year_ends_in_workbook(labels) == []

    dated = Workbook()
    ws = dated.active
    ws.append(["Statement of Profit and Loss for the year ended 31 March 2024"])
    ws.append(["Particulars", "31-Mar-2024", "31-Mar-2023"])
    path = tmp_path / "dated.xlsx"
    dated.save(path)
    assert year_ends_in_workbook(path) == ["03-31"]
    from pathlib import Path
    messy = Path("fixtures/synthetic/acme_minimal/acme_financials_messy.xlsx")
    assert year_ends_in_workbook(messy) == ["03-31"]

    monkeypatch.setattr(ppa.config, "DATA_DIR", tmp_path)
    uploads = tmp_path / "uploads" / "acme01"
    uploads.mkdir(parents=True)
    stored = uploads / "dated.xlsx"
    stored.write_bytes(path.read_bytes())
    state = DealState(deal=DealMeta(id="acme01", name="Acme", currency="INR", base_unit="INR_mn"),
                      files=[FileRecord(name="dated.xlsx", original_name="dated.xlsx", kind="excel",
                                        size_bytes=stored.stat().st_size, role="client_data")])
    ensure_fiscal_year_end(state)
    assert state.deal.fiscal_year_end == "03-31"
    assert not any(q.field_path == "deal.fiscal_year_end" and not q.answer for q in state.questions)

    state.deal.fiscal_year_end = "12-31"
    ensure_fiscal_year_end(state)
    assert state.deal.fiscal_year_end == "12-31"


def test_deal_create_does_not_require_a_fiscal_year_end(tmp_path, monkeypatch, capsys):
    import ppa.config
    monkeypatch.setattr(ppa.config, "DATA_DIR", tmp_path)
    from ppa.__main__ import main
    assert main(["deal", "create", "--name", "Acme", "--valuation-date", "2025-03-31"]) == 0
    deal_id = capsys.readouterr().out.strip()
    from ppa.state import store
    state = store.load(deal_id)
    assert state.deal.fiscal_year_end is None
    assert state.deal.currency == "INR"
    assert state.deal.base_unit == "INR_mn"
    assert state.deal.valuation_date == "2025-03-31"
