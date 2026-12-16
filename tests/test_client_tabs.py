from pathlib import Path

from openpyxl import Workbook, load_workbook

from ppa.excel.writer import export
from ppa.excel.calc import Calc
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
    assert md["F7"].data_type == "f" and "'FS_v1 P&L'!$C$6" in md["F7"].value
    assert abs(values["Master Data"]["F7"].value - 1.0) < 1e-9
    assert not [f"{ws.title}!{cell.coordinate}" for ws in formulas.worksheets for row in ws.iter_rows()
                for cell in row if cell.data_type == "f" and "#REF!" in cell.value]
    assert "1/1 figures (100.0%)" in next(n for n in report.notes if n.startswith("Client table links:"))


def test_generated_two_year_pdf_meets_link_target(tmp_path):
    from ppa.tools.make_synthetic import write_pdf
    from ppa.intake.tables import tables_from_file

    path = tmp_path / "fictional-two-year.pdf"
    write_pdf(path, [["Fictional Limited", "Statement of Profit and Loss",
        "(In Rs. lakh)", "Particulars Note Year ended", "March 31, 2026 March 31, 2025",
        "Revenue from operations 1 100 90", "Other expenses 2 60 50",
        "Profit before tax 40 40", "Tax expense 10 10", "Profit for the year 30 30"]])
    tables, _ = tables_from_file(path, path.name)
    pnl = next(t for t in tables if t.classification == "pnl")
    revenue = next(r for r in pnl.rows if "revenue" in r.label.lower())
    periods = sorted(revenue.values)
    factor = 0.01
    state = _statement_state()
    state.financials.periods_actual = periods
    state.financials.historicals = {"revenue_from_operations": {p: Val[float](
        value=revenue.values[p] * factor, period=p, unit="INR_mn", set_by="data_entry") for p in periods}}
    state.financials.master_rows = [{"statement": "pnl", "fsa_id": "revenue_from_operations",
        "label": revenue.label, "heading": revenue.heading, "sources": pnl.where, "review": "", "role": "input",
        "values": {p: revenue.values[p] * factor for p in periods},
        "value_sources": {p: [{"file": pnl.file, "sheet": pnl.sheet, "page": pnl.page,
            "cell": revenue.cells[p], "value": revenue.values[p] * factor, "multiplier": factor}] for p in periods}}]
    state.financials.statement_tables = [{"file": pnl.file, "sheet": pnl.sheet, "page": pnl.page,
        "as_at": pnl.as_at, "kind": pnl.classification, "title": pnl.title, "unit": pnl.unit,
        "periods": pnl.periods, "version": 1, "rows": [{"label": r.label, "heading": r.heading, "note": r.note,
            "values": r.values, "cells": r.cells} for r in pnl.rows]}]
    out = tmp_path / "pdf-links.xlsx"
    report = export(state, tmp_path, out)
    assert "2/2 figures (100.0%)" in next(n for n in report.notes if n.startswith("Client table links:"))
    wb = load_workbook(out, data_only=True)
    md = wb["Master Data"]
    assert [md.cell(7, 6 + i).value for i in range(2)] == [90 * factor, 100 * factor]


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


def test_word_and_html_statement_tables_are_read(tmp_path):
    from docx import Document
    from ppa.intake.tables import tables_from_file

    doc_path = tmp_path / "fictional.docx"
    doc = Document(); doc.add_paragraph("Statement of Profit and Loss")
    table = doc.add_table(rows=3, cols=3)
    for row, vals in zip(table.rows, (("Particulars", "FY2024", "FY2023"),
                                      ("Revenue from operations", "100", "90"),
                                      ("Other expenses", "60", "50"))):
        for cell, val in zip(row.cells, vals): cell.text = val
    doc.save(doc_path)
    doc_tables, _ = tables_from_file(doc_path, doc_path.name)
    assert doc_tables and any("revenue" in row.label.lower() for row in doc_tables[0].rows)

    html_path = tmp_path / "fictional.html"
    html_path.write_text("<table><tr><th>Particulars</th><th>FY2024</th><th>FY2023</th></tr>"
                         "<tr><td>Revenue from operations</td><td>100</td><td>90</td></tr>"
                         "<tr><td>Other expenses</td><td>60</td><td>50</td></tr></table>",
                         encoding="utf-8")
    html_tables, _ = tables_from_file(html_path, html_path.name)
    assert html_tables and html_tables[0].rows[0].values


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


def _tally_state(pat_total=100, include_pat=True):
    state = _statement_state()
    file = "fictional.pdf"
    rows = [{"label": "Revenue from operations", "heading": "Income", "note": None,
             "values": {"FY24A": 100}, "cells": {"FY24A": "revenue"}, "fsa_id": "revenue_from_operations",
             "master_fsa_id": "revenue_from_operations", "client_multiplier": 0.01, "is_total": False}]
    master = [state.financials.master_rows[0]]
    if include_pat:
        rows.append({"label": "Profit for the year", "heading": "", "note": None,
                     "values": {"FY24A": pat_total}, "cells": {"FY24A": "pat"}, "fsa_id": "pat",
                     "master_fsa_id": None, "client_multiplier": 0.01, "is_total": True})
        master.append({"statement": "pnl", "fsa_id": None, "label": "Profit for the year", "heading": "",
                       "sources": file, "review": "Client total", "role": "total", "values": {"FY24A": pat_total / 100},
                       "value_sources": {"FY24A": [{"file": file, "sheet": None, "page": 1,
                           "cell": "pat", "value": pat_total / 100, "multiplier": 0.01}]}})
    state.financials.master_rows = master
    state.financials.statement_tables = [{"file": file, "sheet": None, "page": 1, "as_at": None, "kind": "pnl",
        "title": "Profit and loss", "unit": "INR_lakh", "periods": ["FY24A"], "version": 1, "rows": rows}]
    return state


def _export_gt_template(state, tmp_path, name):
    import shutil
    template = Path("templates/GT_FSA_Template.xlsx")
    uploaded = tmp_path / f"{name}-template.xlsx"
    shutil.copyfile(template, uploaded)
    state.files.append(FileRecord(name=uploaded.name, original_name=uploaded.name, kind="excel",
                                  size_bytes=uploaded.stat().st_size, role="template"))
    out = tmp_path / f"{name}.xlsx"
    export(state, tmp_path, out)
    return out


def test_pat_tally_pass_fail_and_missing_client_total(tmp_path):
    for pat, expected in ((100, "pass"), (90, "fail"), (None, "not_checked")):
        state = _tally_state(100 if pat is None else pat, include_pat=pat is not None)
        out = _export_gt_template(state, tmp_path, expected)
        if pat is not None:
            wb = load_workbook(out, data_only=False)
            check = next(wb["FSA-PL"].cell(49, c) for c in range(3, 9)
                         if wb["FSA-PL"].cell(49, c).value)
            assert check.value and check.value.startswith("=")
            assert abs(Calc(wb).value("FSA-PL", check.row, check.column)
                       - (0 if expected == "pass" else 0.1)) < 1e-9
        assert any(t["check"] == "pat" and t["status"] == expected for t in state.financials.tallies)


def test_interim_balance_sheet_fills_the_ytd_column_and_stays_interim(tmp_path):
    state = _statement_state()
    state.deal.valuation_date = "2026-09-30"
    state.financials.statement_tables.append({"file": "interim.pdf", "sheet": None, "page": 2,
        "as_at": "2026-09-30", "kind": "bs", "title": "Balance sheet", "unit": "INR_lakh",
        "periods": ["FY26A"], "version": 1, "rows": [{"label": "Trade receivables",
        "heading": "Current assets", "note": None, "values": {"FY26A": 250},
        "cells": {"FY26A": "receivables"}, "fsa_id": "trade_receivables",
        "master_fsa_id": "trade_receivables", "client_multiplier": 0.01, "is_total": False}]})
    out = _export_gt_template(state, tmp_path, "closing")
    wb = load_workbook(out, data_only=False)
    md = wb["Master Data"]
    assert md["G6"].value == "30 Sep 2026"
    bs = wb["FSA -BS"]
    assert bs["H31"].value.startswith("=SUMIFS('Master Data'")
    assert state.financials.closing_balance_sheet["date"] == "2026-09-30"
    assert Calc(wb).value("FSA -BS", 31, 8) == 2.5
