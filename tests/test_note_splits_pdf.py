"""Notes to accounts in a PDF annual report: notes found after an overview page, one note holding a
non-current and a current breakdown, totals never mapped with their lines, and a face line replaced by
its note lines only when they add up to it. Synthetic report only."""
import re

import pytest

from ppa.intake import notes
from ppa.intake.tables import tables_from_file
from ppa.intake.uploads import add_local_file
from ppa.llm import provider as llm_provider
from ppa.orchestrator import runner
from ppa.state import store
from ppa.state.models import DealMeta
from ppa.tools.make_synthetic import write_pdf

HEAD = ["(In Rs. crore)", "Balance Sheet as at Note March 31, 2026 March 31, 2025"]


def _report(path, nc_lines=("Security deposits 100 90", "Unbilled revenues 200 190")):
    face = ["Example Limited", *HEAD,
            "Non-current assets",
            "Property, plant and equipment 3 2,000 1,900",
            "Capital work-in-progress 5 60 50",
            "Other non-current assets 4.1 300 280",
            "Total non-current assets 2,360 2,230",
            "Current assets",
            "Trade receivables 1,000 900",
            "Other current assets 4.1 900 850",
            "Cash and cash equivalents 640 620",
            "Total current assets 2,540 2,370",
            "Total assets 4,900 4,600",
            "Equity",
            "Equity share capital 1,000 1,000",
            "Other equity 3,000 2,800",
            "Total equity 4,000 3,800",
            "Current liabilities",
            "Trade payables 900 800",
            "Total current liabilities 900 800",
            "Total equity and liabilities 4,900 4,600"]
    overview = ["Example Limited", "Overview and notes to the financial statements", "1. Overview",
                "The company makes example products."]
    note = ["4.1 OTHER ASSETS", "(In Rs. crore)", "Particulars As at", "March 31, 2026 March 31, 2025",
            "Non-current", *nc_lines,
            "Total non-current other assets 300 280",
            "Current",
            "Security deposits 50 40",
            "Unbilled revenues 700 650",
            "Others 150 160",
            "Total current other assets 900 850",
            "Total other assets 1,200 1,130",
            "5 CAPITAL WORK-IN-PROGRESS", "Particulars As at", "March 31, 2026 March 31, 2025",
            "Balance at the beginning 50 40",
            "Additions 30 20",
            "Capitalised (20) (10)",
            "Balance at the end 60 50"]
    write_pdf(path, [face, overview, note])
    return path


@pytest.fixture
def kept_on_face_llm(monkeypatch):
    """The model answers nothing useful: every row it is asked about stays where the code put it."""
    def reply(req):
        rows = re.findall(r"^#(\d+) \| ([^|]+) \|", req.user_content, re.M)
        return {"mappings": [{"row": int(n), "fsa_id": "unmapped", "confidence": "low", "reasoning": "recorded"}
                             for n, _ in rows]}
    mock = llm_provider.MockProvider(reply)
    monkeypatch.setattr(llm_provider, "get_provider", lambda name=None: mock)


def test_notes_after_an_overview_page_are_notes_and_each_breakdown_links_by_amount(tmp_path):
    p = _report(tmp_path / "Example_Annual_Report.pdf")
    tables, _ = tables_from_file(p, p.name)
    face = [t for t in tables if t.classification == "bs"]
    note_tables = [t for t in tables if t.classification == "notes"]
    assert face and note_tables                               # the note page is not read as a statement
    blocks = notes.blocks(note_tables)
    linked = notes.link(face, blocks)
    by_label = {r.label: (r, linked.get(r.key)) for t in face for r in t.rows}
    nc, cur = by_label["Other non-current assets"][1], by_label["Other current assets"][1]
    assert [ln.label for ln in nc.lines] == ["Security deposits", "Unbilled revenues"]
    assert [ln.label for ln in cur.lines] == ["Security deposits", "Unbilled revenues", "Others"]
    assert all(not ln.label.lower().startswith("total") for b in blocks for ln in b.lines)


def test_unlabelled_subtotal_lines_close_their_breakdown(tmp_path):
    page = ["9 INVESTMENTS", "(In Rs. crore)", "Particulars As at", "March 31, 2026 March 31, 2025",
            "Quoted", "Bonds 10 8", "Debentures 20 12", "30 20",
            "Unquoted", "Funds 5 5", "Equity 15 5", "20 10",
            "Total investments 50 30"]
    p = tmp_path / "inv.pdf"
    write_pdf(p, [["Example Limited", "Notes to the financial statements"], page])
    nt = [t for t in tables_from_file(p, p.name)[0] if t.classification == "notes"]
    blocks = notes.blocks(nt)
    total = next(b for b in blocks if b.total and b.total.values["FY26A"] == 50)
    assert [ln.label for ln in total.lines] == ["Bonds", "Debentures", "Funds", "Equity"]


def test_note_lines_replace_the_face_line_and_reduce_it(tmp_path, kept_on_face_llm):
    store.create_deal(DealMeta(id="pn", name="Example", base_unit="INR_crore"))
    add_local_file("pn", _report(tmp_path / "Example_Annual_Report.pdf"))
    s = runner.run_agent("pn", "data_entry")
    h = s.financials.historicals
    # unbilled revenue from the current breakdown is its own line and leaves other current assets
    assert h["unbilled_receivables"]["FY26A"].value == 700
    assert h["security_deposits"]["FY26A"].value == 50
    assert h["other_current_assets"]["FY26A"].value == 150
    # nothing double counted: the balance sheet still balances, and the note totals were never inputs
    assert all(c.status == "pass" for c in s.financials.checks if c.id.startswith("bal:"))
    assert not any(r["label"].lower().startswith("total") and r["role"] == "input"
                   for r in s.financials.master_rows)
    # a movement schedule (opens with last year's balance) is not a breakdown: the face amount stays
    assert h["cwip"]["FY26A"].value == 60
    assert not any("Balance at the beginning" in r["label"] and r["role"] == "input" for r in s.financials.master_rows)


def test_a_note_that_does_not_add_up_keeps_the_face_line(tmp_path, kept_on_face_llm):
    store.create_deal(DealMeta(id="pk", name="Example", base_unit="INR_crore"))
    # the non-current breakdown is 10 short of its face line in both years
    add_local_file("pk", _report(tmp_path / "Example_Annual_Report.pdf",
                                 nc_lines=("Security deposits 100 90", "Unbilled revenues 190 180")))
    s = runner.run_agent("pk", "data_entry")
    h = s.financials.historicals
    assert h["other_non_current_assets"]["FY26A"].value == 300
    assert all(c.status == "pass" for c in s.financials.checks if c.id.startswith("bal:"))


def test_a_contents_page_does_not_turn_the_statements_into_notes(tmp_path):
    contents = ["Example Limited", "Contents", "Balance Sheet 2", "Notes to the standalone financial statements 6"]
    face = ["Example Limited", "CIN: X00000XX0000XXX000000", "Registered office: 1 Example Road, Example City",
            "Phone: 000 000 0000", "Email: info at example", "Balance Sheet as at",
            "(In Rs. crore)", "Particulars March 31, 2026 March 31, 2025",
            "Property, plant and equipment 2,000 1,900", "Trade receivables 1,000 900", "Total assets 3,000 2,800"]
    p = tmp_path / "accounts.pdf"
    write_pdf(p, [contents, face])
    assert [t.classification for t in tables_from_file(p, p.name)[0]] == ["bs"]


def test_a_line_is_not_a_subtotal_by_coincidence(tmp_path):
    from ppa.intake.tables import SourceRow, SourceTable
    def t(rows):
        tab = SourceTable(file="f", sheet="Notes", page=None, orientation="columns", unit=None, unit_evidence=None,
                          periods=["FY26A", "FY25A"])
        tab.rows = [SourceRow(key=f"k{i}", label=lab, values={"FY26A": a, "FY25A": b}, cells={},
                              heading="9 Other assets") for i, (lab, a, b) in enumerate(rows)]
        return tab
    # 0.45 + 0.05 is not 0.40 at two decimals; 120 + 0 is not a subtotal of one line
    for rows in ([("Prepaid expenses", 0.45, 0.30), ("Advances to employees", 0.05, 0.10),
                  ("Export incentives", 0.40, 0.25), ("Government balances", 3.10, 2.80), ("Total", 4.00, 3.45)],
                 [("Security deposits", 120, 100), ("Interest accrued", 0, 0), ("Unbilled revenue", 120, 90),
                  ("Total", 240, 190)]):
        blocks = notes.blocks([t(rows)])
        assert len(blocks) == 1 and len(blocks[0].lines) == len(rows) - 1


def test_a_breakdown_with_an_unchanged_first_line_is_not_a_movement_schedule():
    from ppa.agents.data_entry.agent import DataEntryAgent
    from ppa.intake.tables import SourceRow
    face = SourceRow(key="f", label="Borrowings", values={"FY26A": 150, "FY25A": 100}, cells={})
    blk = notes.NoteBlock(table=None, heading="7 Borrowings", number="7", title="Borrowings", lines=[
        SourceRow(key="a", label="Term loan", values={"FY26A": 100, "FY25A": 100}, cells={}),
        SourceRow(key="b", label="Loan from a related party", values={"FY26A": 50, "FY25A": 0}, cells={})])
    assert not DataEntryAgent._is_movement_schedule(blk, face)
    roll = notes.NoteBlock(table=None, heading="5 CWIP", number="5", title="CWIP", lines=[
        SourceRow(key="o", label="Opening", values={"FY26A": 50, "FY25A": 40}, cells={}),
        SourceRow(key="d", label="Additions", values={"FY26A": 10, "FY25A": 10}, cells={})])
    assert DataEntryAgent._is_movement_schedule(roll, SourceRow(key="c", label="CWIP",
                                                                values={"FY26A": 60, "FY25A": 50}, cells={}))
