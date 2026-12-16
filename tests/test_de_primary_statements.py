"""Annual reports: only the primary statements and their notes feed the FSA, one entity scope is read,
a later report's restated comparatives win, conflicts are asked once per pair of files, a header with no
space after the comma is a date, and the year-end comes from period headings only. Synthetic files only."""
from openpyxl import Workbook

from ppa.agents.data_entry.agent import DataEntryAgent, _fy_of
from ppa.intake.periods import parse_period
from ppa.intake.tables import tables_from_file
from ppa.orchestrator.fye import year_ends_in_workbook
from ppa.state.models import SourceRef
from ppa.tools.make_synthetic import write_pdf

HEAD = ["(In Rs. million)", "Particulars Note March 31, 2026 March 31, 2025"]
PNL = [("Revenue from operations", "5,000", "4,000"), ("Other income", "100", "80"),
       ("Employee benefits expense", "3,000", "2,500"), ("Profit before tax", "2,100", "1,580")]


def _pnl_page(title, rows=PNL, head=HEAD):
    return ["Example Limited", title, *head, *(" ".join(r) for r in rows),
            "See accompanying notes to the financial statements"]


def test_tables_outside_the_statements_are_left_out(tmp_path):
    report = ["Directors' Report", "Environmental performance", "Particulars FY 2025-26 FY 2024-25",
              "Total electricity consumption (A) 1,000 900", "Total water withdrawn 300 280",
              "Total (A+B) 1,300 1,180"]
    p = tmp_path / "annual_report.pdf"
    write_pdf(p, [report, _pnl_page("Statement of Profit and Loss for the year ended March 31, 2026")])
    tables, notes = tables_from_file(p, p.name)
    assert [t.page for t in tables] == [2]
    assert tables[0].classification == "pnl" and tables[0].in_statements
    assert any("left out" in n for n in notes)


def test_a_document_without_a_titled_statement_is_read_as_before(tmp_path):
    pack = ["Management pack", "Particulars FY 2025-26 FY 2024-25",
            "Revenue from operations 5,000 4,000", "Employee benefits expense 3,000 2,500",
            "Profit before tax 2,000 1,500"]
    p = tmp_path / "pack.pdf"
    write_pdf(p, [pack])
    tables, notes = tables_from_file(p, p.name)
    assert len(tables) == 1 and not any("left out" in n for n in notes)


def _two_scopes(tmp_path):
    p = tmp_path / "report.pdf"
    small = [(a, str(int(b.replace(",", "")) // 2), str(int(c.replace(",", "")) // 2)) for a, b, c in PNL]
    write_pdf(p, [_pnl_page("Standalone Statement of Profit and Loss", small),
                  _pnl_page("Consolidated Statement of Profit and Loss")])
    tables, _ = tables_from_file(p, p.name)
    return tables


def test_consolidated_is_read_by_default_and_standalone_on_request(tmp_path, monkeypatch):
    tables = _two_scopes(tmp_path)
    assert sorted(t.scope for t in tables) == ["consolidated", "standalone"]
    notes: list[str] = []
    monkeypatch.delenv("PPA_STATEMENT_SCOPE", raising=False)
    kept = DataEntryAgent._one_scope(tables, notes)
    assert [t.scope for t in kept] == ["consolidated"] and notes
    monkeypatch.setenv("PPA_STATEMENT_SCOPE", "standalone")
    assert [t.scope for t in DataEntryAgent._one_scope(tables, [])] == ["standalone"]


def test_one_scope_alone_is_used_whichever_it_is(tmp_path):
    tables = [t for t in _two_scopes(tmp_path) if t.scope == "standalone"]
    assert DataEntryAgent._one_scope(tables, []) == tables


def test_no_space_after_the_comma_is_still_a_date(tmp_path):
    assert parse_period("March 31,2025").fy == 2025
    head = ["(In Rs. million)", "Particulars Note March 31,2026 March 31, 2025"]
    p = tmp_path / "a.pdf"
    write_pdf(p, [_pnl_page("Statement of Profit and Loss", head=head)])
    tables, _ = tables_from_file(p, p.name)
    assert tables[0].periods == ["FY26A", "FY25A"]


def test_an_actual_year_after_the_valuation_date_is_dropped():
    raw = {"revenue": {"FY25A": [1], "FY31A": [2], "FY30E": [3]}}
    notes: list[str] = []
    DataEntryAgent._no_actuals_after_valuation(raw, "2026-03-31", notes)
    assert sorted(raw["revenue"]) == ["FY25A", "FY30E"] and "FY31A" in notes[0]
    assert _fy_of("FY25A") == 2025 and _fy_of("FY2031E") == 2031 and _fy_of("Q1") is None


def _group(file, value):
    return [(value, SourceRef(file=file, page=1), "high", None)]


def test_the_later_report_wins_for_a_comparative_year():
    latest = {"report_2025.pdf": 2025, "report_2026.pdf": 2026}
    groups = [_group("report_2025.pdf", 100.0), _group("report_2026.pdf", 104.0)]
    ordered = DataEntryAgent._later_report_first(groups, latest)
    assert ordered[0][0][1].file == "report_2026.pdf"
    assert DataEntryAgent._is_restatement(ordered, latest)
    # a plan workbook is not a reported statement: that disagreement is still asked
    assert not DataEntryAgent._is_restatement([_group("report_2026.pdf", 1.0), _group("plan.xlsx", 2.0)], latest)


def test_conflicts_between_the_same_files_are_one_question():
    a, b = "pack.xlsx", "accounts.pdf"
    conflicts = [(fid, "FY25A", [_group(a, 1.0), _group(b, 2.0)], [1.0, 2.0])
                 for fid in ("revenue_from_operations", "employee_costs", "other_income")]
    qs = DataEntryAgent()._conflict_questions(conflicts)
    assert len(qs) == 1 and qs[0].text.startswith("3 figure(s) differ")
    assert set(qs[0].options) == {f"{a} p.1", f"{b} p.1"}


def test_a_draft_date_on_a_cover_sheet_is_not_a_year_end(tmp_path):
    book = Workbook()
    cover = book.active
    cover.title = "Cover"
    cover.append(["FP&A draft 12 Dec 2026. Actuals from the audited statements."])
    plan = book.create_sheet("Plan")
    plan.append(["Particulars", "FY25A", "FY26A", "FY27E"])
    plan.append(["Revenue", 1, 2, 3])
    path = tmp_path / "plan.xlsx"
    book.save(path)
    assert year_ends_in_workbook(path) == []

    plan.insert_rows(1)
    plan["A1"], plan["B1"], plan["C1"] = "As at", "31-Mar-2025", "31-Mar-2026"
    book.save(path)
    assert year_ends_in_workbook(path) == ["03-31"]


def test_a_later_reports_note_never_breaks_down_an_earlier_reports_line():
    """Next year's report repeats this year's figure as its comparative. Its note explains its own
    statement; it is not borrowed by the earlier report's statement for the shared year."""
    from ppa.intake.notes import NoteBlock, link
    from ppa.intake.tables import SourceRow, SourceTable

    def face(file, values):
        row = SourceRow(key=f"{file}|r", label="Employee benefits expense", values=values, cells={}, note="18")
        return SourceTable(file=file, sheet=None, page=1, orientation="columns", unit=None,
                           unit_evidence=None, periods=list(values), rows=[row], classification="pnl")

    older = face("report_2025.pdf", {"FY25A": 100.0, "FY24A": 90.0})
    newer = face("report_2026.pdf", {"FY26A": 120.0, "FY25A": 100.0})
    note_table = SourceTable(file="report_2026.pdf", sheet=None, page=9, orientation="columns", unit=None,
                             unit_evidence=None, periods=["FY26A", "FY25A"], classification="notes")
    total = SourceRow(key="n|t", label="Total", values={"FY26A": 120.0, "FY25A": 100.0}, cells={})
    block = NoteBlock(table=note_table, heading="18. Employee benefits expense", number="18",
                      title="Employee benefits expense", lines=[], total=total)
    linked = link([older, newer], [block])
    assert linked == {"report_2026.pdf|r": block}


def test_a_customer_revenue_export_is_a_customer_list_and_a_plan_is_not():
    from ppa.intake.classifier import classify_sheet
    header = ["Account (as exported)", "Geo / vertical", "CCY", "FY25 amount", "INR mn"]
    texts = header + ["Ties to revenue from operations in the audited accounts."]
    assert classify_sheet("Latest year", header, texts)[0] == "customer_list"
    # a plan's revenue build that names customers once stays out of the customer list
    plan = ["Revenue build", "Top customers growth", "Revenue from operations", "EBITDA"]
    assert classify_sheet("Rev build", plan, plan)[0] != "customer_list"
