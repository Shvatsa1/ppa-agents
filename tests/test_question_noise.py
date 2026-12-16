"""Fewer, truer questions: units stated anywhere on a page or by the document, no 'conflict' between two
pages of the same document, and client totals checked against the right rows. Synthetic files only."""
import re

import pytest
from openpyxl import Workbook

from ppa.intake import reconcile
from ppa.intake.tables import extract_grid, tables_from_file
from ppa.intake.uploads import add_local_file
from ppa.llm import provider as llm_provider
from ppa.orchestrator import runner
from ppa.state import store
from ppa.state.models import DealMeta
from ppa.tools.make_synthetic import write_pdf

PL = ["Example Limited", "(In Rs. crore)",
      "Statement of Profit and Loss for the year ended March 31, 2026 March 31, 2025",
      "Revenue from operations 1,000 900",
      "Other income 50 40",
      "Total income 1,050 940",
      "Employee benefit expenses 600 550",
      "Other expenses 250 200",
      "Total expenses 850 750",
      "Profit before tax 200 190",
      "Tax expense 50 45",
      "Profit for the year 150 145"]


@pytest.fixture
def no_model_needed(monkeypatch):
    def reply(req):
        rows = re.findall(r"^#(\d+) \| ([^|]+) \|", req.user_content, re.M)
        return {"mappings": [{"row": int(n), "fsa_id": "unmapped", "confidence": "low", "reasoning": "recorded"}
                             for n, _ in rows]}
    mock = llm_provider.MockProvider(reply)
    monkeypatch.setattr(llm_provider, "get_provider", lambda name=None: mock)


def test_unit_caption_lower_on_the_page_and_the_documents_unit(tmp_path):
    other = ["Example Limited", "Schedule of other income", "The table below gives the detail.",
             "(In Rs. crore)", "Particulars March 31, 2026 March 31, 2025",
             "Interest income 30 25", "Other income 20 15"]
    no_caption = ["Example Limited", "Schedule of employee benefit expenses",
                  "Particulars March 31, 2026 March 31, 2025", "Salaries 500 450", "Staff welfare 100 100"]
    p = tmp_path / "accounts.pdf"
    write_pdf(p, [PL, other, no_caption])
    tables, _ = tables_from_file(p, p.name)
    units = {t.page: (t.unit, t.unit_evidence) for t in tables}
    assert units[2][0] == "INR_crore" and "crore" in units[2][1]
    assert units[3] == ("INR_crore", "same unit as the statements in this file")


def test_a_page_stating_another_unit_keeps_it_and_no_unit_anywhere_still_asks(tmp_path):
    lakh = ["Example Limited", "Schedule of other income", "(In Rs. lakh)",
            "Particulars March 31, 2026 March 31, 2025", "Interest income 3,000 2,500", "Other income 2,000 1,500"]
    p = tmp_path / "accounts.pdf"
    write_pdf(p, [PL, lakh])
    assert {t.page: t.unit for t in tables_from_file(p, p.name)[0]}[2] == "INR_lakh"
    bare = tmp_path / "bare.pdf"
    write_pdf(bare, [[l for l in PL if "crore" not in l]])
    assert tables_from_file(bare, bare.name)[0][0].unit is None


def test_two_pages_of_one_document_never_raise_a_conflict(tmp_path, no_model_needed):
    detail = ["Example Limited", "(In Rs. crore)", "Particulars March 31, 2026 March 31, 2025",
              "Revenue from operations 1,000 900",
              "Other income 20 15", "Employee benefit expenses 100 90"]
    p = tmp_path / "accounts.pdf"
    write_pdf(p, [PL, detail])
    store.create_deal(DealMeta(id="cf", name="Example", base_unit="INR_crore"))
    add_local_file("cf", p)
    s = runner.run_agent("cf", "data_entry")
    assert not [q for q in s.questions if ":conflict:" in q.id]
    h = s.financials.historicals
    assert h["other_income"]["FY26A"].value == 50 and h["employee_costs"]["FY26A"].value == 600
    assert any("the statement page is used" in n for n in s.agents["data_entry"].notes)


def test_conflict_between_two_files_is_still_asked(tmp_path, no_model_needed):
    a, b = tmp_path / "accounts_a.pdf", tmp_path / "accounts_b.pdf"
    write_pdf(a, [PL])
    write_pdf(b, [[l.replace("Other income 50 40", "Other income 55 40")
                   .replace("Total income 1,050 940", "Total income 1,055 940") for l in PL]])
    store.create_deal(DealMeta(id="cf2", name="Example", base_unit="INR_crore"))
    add_local_file("cf2", a)
    add_local_file("cf2", b)
    s = runner.run_agent("cf2", "data_entry")
    # one question per pair of files, naming each line and year that differs
    assert any(":conflict:" in q.id and "Other Income FY26A" in q.text for q in s.questions)


def test_grand_total_adds_the_totals_before_it():
    grid = [["Particulars", "FY24", "FY25"],
            ["Equity share capital", 10, 10], ["Other equity", 90, 100], ["Total equity", 100, 110],
            ["Non-current liabilities", None, None], ["Lease liabilities", 20, 25], ["Borrowings", 30, 30],
            ["Current liabilities", None, None], ["Trade payables", 40, 45], ["Provisions", 10, 15],
            ["Total equity and liabilities", 200, 225]]
    t = extract_grid(grid, "f.xlsx", "BS", None, lambda r, c: f"{chr(65 + c)}{r + 1}")
    checks = reconcile.source_arithmetic(t, abs_tol=0.5)
    assert checks and all(c.status == "pass" for c in checks)
    grid[-1] = ["Total equity and liabilities", 200, 230]          # a real gap is still caught
    t = extract_grid(grid, "f.xlsx", "BS", None, lambda r, c: f"{chr(65 + c)}{r + 1}")
    assert [c.period for c in reconcile.source_arithmetic(t, abs_tol=0.5) if c.status == "fail"] == ["FY25A"]


def test_two_statements_of_one_document_that_disagree_are_still_asked(tmp_path, no_model_needed):
    consolidated = [l.replace("Revenue from operations 1,000 900", "Revenue from operations 1,200 1,000")
                    .replace("Total income 1,050 940", "Total income 1,250 1,040")
                    .replace("Profit before tax 200 190", "Profit before tax 400 290") for l in PL]
    p = tmp_path / "annual_report.pdf"
    write_pdf(p, [PL, consolidated])
    store.create_deal(DealMeta(id="sc", name="Example", base_unit="INR_crore"))
    add_local_file("sc", p)
    s = runner.run_agent("sc", "data_entry")
    assert any(":conflict:" in q.id and "FY26A" in q.text and "p.1" in q.text and "p.2" in q.text
               for q in s.questions)


def test_a_sentence_mentioning_an_amount_is_not_a_unit_caption():
    from ppa.intake.tables import _is_unit_caption
    assert _is_unit_caption("(In Rs. crore, except per share data)")
    assert _is_unit_caption("Amounts in INR lakh")
    assert not _is_unit_caption("In the opinion of management, an amount of Rs. 2 crore is recoverable.")
