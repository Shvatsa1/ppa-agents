from pathlib import Path

from openpyxl import Workbook, load_workbook

from ppa.excel.writer import export
from ppa.intake import mapper, notes
from ppa.intake.tables import SourceRow, SourceTable
from ppa.state.models import DealMeta, DealState, Financials, FileRecord, Val


def _statement_state(version=1):
    file = "fictional-report.pdf"
    cell = "p1 line 1"
    table = {"file": file, "sheet": None, "page": 1, "kind": "pnl", "title": "Profit and loss",
             "unit": "INR_lakh", "periods": ["FY24A"], "version": version,
             "rows": [{"label": "Revenue from operations", "heading": "Income", "note": None,
                       "values": {"FY24A": 100}, "cells": {"FY24A": cell}}]}
    master = {"statement": "pnl", "fsa_id": "revenue_from_operations", "label": "Revenue from operations",
              "heading": "Income", "sources": file + " p.1", "review": "", "role": "input",
              "values": {"FY24A": 1.0},
              "value_sources": {"FY24A": [{"file": file, "sheet": None, "page": 1, "cell": cell,
                                               "value": 1.0, "multiplier": 0.01}]}}
    return DealState(deal=DealMeta(id="tabs", name="Fictional", target="Fictional", base_unit="INR_mn"),
                     financials=Financials(unit="INR_mn", periods_actual=["FY24A"],
                                            historicals={"revenue_from_operations": {"FY24A": Val[float](
                                                value=1.0, period="FY24A", unit="INR_mn", set_by="data_entry")}},
                                            master_rows=[master], statement_tables=[table]))


def test_pdf_statement_table_is_saved_and_master_link_calculates(tmp_path):
    state = _statement_state()
    out = tmp_path / "fsa.xlsx"
    report = export(state, tmp_path, out)
    formulas = load_workbook(out, data_only=False)
    values = load_workbook(out, data_only=True)
    assert formulas.sheetnames.index("Client data >>") == formulas.sheetnames.index("Master Data") + 1
    assert formulas["Client data >>"]["A1"].value == "Client data >>"
    assert formulas["FS_v1 P&L"]["A1"].value == "fictional-report.pdf · 1"
    md = formulas["Master Data"]
    assert md["F7"].data_type == "f" and "'FS_v1 P&L'!$C$5" in md["F7"].value
    assert abs(values["Master Data"]["F7"].value - 1.0) < 1e-9
    assert "1/1 figures (100.0%)" in next(n for n in report.notes if n.startswith("Client table links:"))


def test_second_version_keeps_previous_statement_tab_unchanged(tmp_path):
    previous = tmp_path / "v1.xlsx"
    old = Workbook(); old.active.title = "FS_v1 P&L"; old.active["A1"] = "Earlier copy"; old.save(previous)
    out = tmp_path / "v2.xlsx"
    export(_statement_state(2), tmp_path, out, previous=previous)
    wb = load_workbook(out, data_only=False)
    assert wb["FS_v2 P&L"]["A1"].value == "fictional-report.pdf · 1"
    assert wb["FS_v1 P&L"]["A1"].value == "Earlier copy"
    assert all("FS_v1 P&L" not in (c.value or "") for row in wb["Master Data"].iter_rows()
               for c in row if isinstance(c.value, str))


def test_replaced_files_and_schedule_mapping_are_supported():
    old = FileRecord(name="old.pdf", original_name="old.pdf", kind="pdf", size_bytes=1,
                     fs_version=1, superseded_by="new.pdf")
    new = FileRecord(name="new.pdf", original_name="new.pdf", kind="pdf", size_bytes=1, fs_version=2)
    assert old.superseded_by == new.name and new.fs_version == 2
    match = mapper.deterministic_match("Profit before exceptional items and tax", "pnl", {}, "Profit")
    assert match and match.method == "schedule_iii" and match.fsa_id == "pbt"
    assert mapper.deterministic_match("Profit before exceptional items and tax", "pnl", {}, "Tax") is None


def test_explicit_note_reference_does_not_fall_back_to_a_wrong_title():
    face = SourceTable(file="a.pdf", sheet=None, page=1, orientation="columns", unit="INR_lakh",
                       unit_evidence=None, periods=["FY24A"], classification="bs", rows=[
        SourceRow(key="face", label="Other current assets", values={"FY24A": 80}, cells={}, note="9")])
    note_row = SourceRow(key="note", label="Cash", values={"FY24A": 20}, cells={}, heading="Note 8 Other current assets")
    total = SourceRow(key="total", label="Total other current assets", values={"FY24A": 20}, cells={},
                      heading="Note 8 Other current assets")
    notes_table = SourceTable(file="a.pdf", sheet=None, page=2, orientation="columns", unit="INR_lakh",
                              unit_evidence=None, periods=["FY24A"], classification="notes",
                              rows=[note_row, total])
    assert "face" not in notes.link([face], notes.blocks([notes_table]))
