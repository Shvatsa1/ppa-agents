"""Audited statements laid out the ways annual reports print them: two pages side by side on one landscape
sheet (a spread), a balance sheet that runs on to the next page, labels wrapped onto a second line, and a
running footer that quotes the year. Synthetic statements only; the figures balance by construction."""
import re

import pytest

from ppa.intake import reconcile
from ppa.intake.tables import tables_from_file
from ppa.intake.uploads import add_local_file
from ppa.llm import provider as llm_provider
from ppa.orchestrator import runner
from ppa.state import store
from ppa.state.models import DealMeta
from ppa.tools.make_synthetic import write_pdf

HEAD = ["(In Rs. crore)", "Particulars Note March 31, 2026 March 31, 2025"]
ASSETS = ["ASSETS", "Non-current assets",
          ("Property, plant and equipment", "4", "1,000", "900"),
          ("Goodwill", "5", "500", "500"),
          ("Total non-current assets", "", "1,500", "1,400"),
          "Current assets",
          ("Trade receivables", "", "600", "500"),
          ("Cash and cash equivalents", "", "400", "300"),
          ("Total current assets", "", "1,000", "800"),
          ("Total assets", "", "2,500", "2,200"),
          "EQUITY AND LIABILITIES", "Equity",
          ("Equity share capital", "", "300", "300"),
          ("Other equity", "", "1,200", "1,000"),
          ("Total equity", "", "1,500", "1,300")]
LIABILITIES = ["LIABILITIES", "Non-current liabilities",
               ("Borrowings", "6", "400", "400"),
               ("Total non-current liabilities", "", "400", "400"),
               "Current liabilities",
               "Trade payables 7",
               ("(i) Total outstanding dues of micro enterprises and small", "", "50", "40"),
               "enterprises",
               ("(ii) Total outstanding dues of creditors other than micro", "", "250", "210"),
               "enterprises and small enterprises",
               ("Other current liabilities", "", "300", "250"),
               ("Total current liabilities", "", "600", "500"),
               ("Total equity and liabilities", "", "2,500", "2,200")]


def _text_lines(items) -> list[str]:
    return [it if isinstance(it, str) else " ".join(x for x in it if x) for it in items]


def _pdf_escape(s: str) -> str:
    return s.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")


def write_positioned_pdf(path, pages, width=1190, height=842):
    """A text-only PDF with every string placed at (x, y): enough to lay two printed pages side by side."""
    objs = [b"<< /Type /Catalog /Pages 2 0 R >>"]
    page_ids = [4 + 2 * i for i in range(len(pages))]
    objs.append(f"<< /Type /Pages /Kids [{' '.join(f'{p} 0 R' for p in page_ids)}] /Count {len(pages)} >>".encode())
    objs.append(b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica /Encoding /WinAnsiEncoding >>")
    for i, items in enumerate(pages):
        stream = "\n".join(f"BT /F1 9 Tf {x} {y} Td ({_pdf_escape(t)}) Tj ET" for x, y, t in items).encode("latin-1")
        objs.append(f"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 {width} {height}] /Resources << /Font << /F1 3 0 R >> >> "
                    f"/Contents {page_ids[i] + 1} 0 R >>".encode())
        objs.append(b"<< /Length " + str(len(stream)).encode() + b" >>\nstream\n" + stream + b"\nendstream")
    out = bytearray(b"%PDF-1.4\n")
    offsets = []
    for n, o in enumerate(objs, 1):
        offsets.append(len(out))
        out += f"{n} 0 obj\n".encode() + o + b"\nendobj\n"
    xref = len(out)
    out += f"xref\n0 {len(objs) + 1}\n0000000000 65535 f \n".encode()
    for off in offsets:
        out += f"{off:010d} 00000 n \n".encode()
    out += f"trailer\n<< /Size {len(objs) + 1} /Root 1 0 R >>\nstartxref\n{xref}\n%%EOF\n".encode()
    path.write_bytes(bytes(out))


def _column(items, x0, y0=800, step=14):
    """One printed page's lines: label at x0, note number, then two figure columns, one line per 14pt."""
    out = []
    for n, it in enumerate(items):
        y = y0 - n * step
        if isinstance(it, str):
            out.append((x0, y, it))
            continue
        label, note, a, b = it
        out.append((x0, y, label))
        if note:
            out.append((x0 + 300, y, note))
        out += [(x0 + 340, y, a), (x0 + 420, y, b)]
    return out


def _spread(path):
    """p.1: the balance sheet over a spread, assets and equity on the left page, liabilities on the right
    page, printed line for line so plain text extraction runs both pages into one line. p.2: a P&L."""
    left = ["Example Limited", "Balance Sheet", *HEAD, *ASSETS, "12 Annual Report 2025-26"]
    right = ["Example Limited", "Balance Sheet (Contd.)", *HEAD, *LIABILITIES,
             "See accompanying notes to the financial statements", "Annual Report 2025-26 13"]
    pnl = ["Example Limited", "Statement of Profit and Loss", *HEAD,
           ("Revenue from operations", "8", "5,000", "4,000"),
           ("Other income", "", "100", "80"),
           ("Employee benefits expense", "", "3,000", "2,500"),
           ("Other expenses", "", "1,100", "900"),
           ("Profit before tax", "", "1,000", "680"),
           ("Exchange differences on translation of financial statements of foreign", "", "10", "5"),
           "operations",
           "See accompanying notes to the financial statements"]
    write_positioned_pdf(path, [_column(left, 40) + _column(right, 640), _column(pnl, 40)])
    return path


def _bs(tables):
    return [t for t in tables if t.classification == "bs"]


def test_a_two_page_spread_is_read_as_two_pages_and_the_balance_sheet_as_one(tmp_path):
    p = _spread(tmp_path / "Example_Report.pdf")
    tables, _ = tables_from_file(p, p.name)
    (bs,) = _bs(tables)
    rows = {r.label: r.values for r in bs.rows}
    # each line holds one page's label and figures, not the left page's label with the right page's figures
    assert rows["Property, plant and equipment"] == {"FY26A": 1000, "FY25A": 900}
    assert rows["Borrowings"] == {"FY26A": 400, "FY25A": 400}
    assert rows["Total equity"] == {"FY26A": 1500, "FY25A": 1300}
    assert rows["Total equity and liabilities"] == {"FY26A": 2500, "FY25A": 2200}
    # the year in the running footer is not a line item
    assert not any("Annual Report" in r.label for r in bs.rows)
    # the liabilities half runs on from the assets half: one statement, and its totals add up
    assert bs.where == "Example_Report.pdf p.1"
    assert not [c for c in reconcile.source_arithmetic(bs, abs_tol=0.5) if c.status == "fail"]
    # rows from the two halves keep distinct references a reviewer can find
    assert len({r.key for r in bs.rows}) == len(bs.rows)
    assert any("p1 right" in c for r in bs.rows for c in r.cells.values())
    (pnl,) = [t for t in tables if t.classification == "pnl"]
    assert pnl.page == 2


def test_wrapped_labels_join_their_first_line(tmp_path):
    p = _spread(tmp_path / "Example_Report.pdf")
    tables, _ = tables_from_file(p, p.name)
    labels = [r.label for t in tables for r in t.rows]
    assert "(i) Total outstanding dues of micro enterprises and small enterprises" in labels
    assert "(ii) Total outstanding dues of creditors other than micro enterprises and small enterprises" in labels
    assert "Exchange differences on translation of financial statements of foreign operations" in labels
    # the wrapped words never become the heading of the lines below them
    (bs,) = _bs(tables)
    other = next(r for r in bs.rows if r.label == "Other current liabilities")
    assert other.heading != "enterprises and small enterprises"


def test_a_heading_in_lower_case_after_a_total_is_not_part_of_its_label(tmp_path):
    page = ["Example Limited", "Balance Sheet", *HEAD,
            "non-current assets", "Property, plant and equipment 4 1,000 900", "Total assets 1,000 900",
            "equity and liabilities", "equity", "Equity share capital 600 500", "Total equity 600 500",
            "non-current liabilities", "Borrowings 400 400", "Total equity and liabilities 1,000 900"]
    p = tmp_path / "accounts.pdf"
    write_pdf(p, [page])
    (bs,) = _bs(tables_from_file(p, p.name)[0])
    labels = [r.label for r in bs.rows]
    assert "Total assets" in labels and "Total equity" in labels
    assert next(r for r in bs.rows if r.label == "Borrowings").heading == "non-current liabilities"


def test_a_balance_sheet_that_runs_on_to_the_next_page_is_one_statement(tmp_path):
    p1 = ["Example Limited", "Balance Sheet", *HEAD, *_text_lines(ASSETS), "12"]
    p2 = ["Example Limited", "Balance Sheet", *HEAD, *_text_lines(LIABILITIES),
          "See accompanying notes to the financial statements", "13"]
    p3 = ["Example Limited", "Statement of Profit and Loss", *HEAD, "Revenue from operations 5,000 4,000",
          "Other income 100 80", "Profit before tax 1,000 680"]
    p = tmp_path / "accounts.pdf"
    write_pdf(p, [p1, p2, p3])
    tables, _ = tables_from_file(p, p.name)
    (bs,) = _bs(tables)
    assert bs.where == "accounts.pdf p.1–2"
    labels = [r.label for r in bs.rows]
    assert labels[0] == "Property, plant and equipment" and labels[-1] == "Total equity and liabilities"
    # 'Total equity and liabilities' adds the equity on p.1 to the liabilities on p.2
    assert not [c for c in reconcile.source_arithmetic(bs, abs_tol=0.5) if c.status == "fail"]
    # the liabilities page's lines keep their own page in the cell reference
    assert next(r for r in bs.rows if r.label == "Borrowings").cells["FY26A"].startswith("p2 ")
    assert [t.page for t in tables if t.classification == "pnl"] == [3]


def test_a_statement_that_ended_does_not_absorb_the_next_one(tmp_path):
    standalone = ["Example Limited", "Standalone Balance Sheet", *HEAD, "Property, plant and equipment 1,000 900",
                  "Total assets 1,000 900", "See accompanying notes to the financial statements"]
    consolidated = ["Example Limited", "Consolidated Balance Sheet", *HEAD, "Property, plant and equipment 1,200 1,100",
                    "Total assets 1,200 1,100"]
    no_footer = ["Example Limited", "Standalone Balance Sheet", *HEAD, "Property, plant and equipment 1,000 900",
                 "Total assets 1,000 900"]
    # the same title and lines again with other figures (no footer in between): a second statement
    pnl = ["Example Limited", "Statement of Profit and Loss", *HEAD, "Revenue from operations 5,000 4,000",
           "Other income 100 80", "Profit before tax 1,000 680"]
    pnl_again = [l.replace("5,000 4,000", "6,000 5,000") for l in pnl]
    p = tmp_path / "two_pnl.pdf"
    write_pdf(p, [pnl, pnl_again])
    assert len([t for t in tables_from_file(p, p.name)[0] if t.classification == "pnl"]) == 2
    for pages, expected in (([standalone, consolidated], 2), ([no_footer, consolidated], 2)):
        p = tmp_path / "accounts.pdf"
        write_pdf(p, pages)
        assert len(_bs(tables_from_file(p, p.name)[0])) == expected


def test_a_wide_table_on_a_landscape_page_is_not_split(tmp_path):
    items = [(40, 800, "Example Limited"), (40, 786, "Balance Sheet"), (40, 772, "(In Rs. crore)"),
             (40, 758, "Particulars"), (820, 758, "March 31, 2026"), (950, 758, "March 31, 2025")]
    lines = [("Goodwill", "1,000", "900"), ("Trade receivables", "600", "500"),
             ("Cash and cash equivalents", "400", "300"), ("Total assets", "2,000", "1,700")]
    for n, (label, a, b) in enumerate(lines):
        y = 744 - 14 * n
        items += [(40, y, label), (840, y, a), (970, y, b)]
    p = tmp_path / "wide.pdf"
    write_positioned_pdf(p, [items])
    (bs,) = _bs(tables_from_file(p, p.name)[0])
    assert {r.label: r.values["FY26A"] for r in bs.rows}["Total assets"] == 2000
    assert bs.part == ""


@pytest.fixture
def mapping_llm(monkeypatch):
    """Model answers for the lines synonyms do not cover; everything else is matched in code."""
    answers = {"dues of": ("trade_payables", "high"), "borrowings": ("long_term_borrowings", "high"),
               "exchange differences": ("ignore", "high")}

    def reply(req):
        out = []
        for n, label in re.findall(r"^#(\d+) \| ([^|]+) \|", req.user_content, re.M):
            fid, conf = next((v for k, v in answers.items() if k in label.lower()), ("unmapped", "low"))
            out.append({"row": int(n), "fsa_id": fid, "confidence": conf, "reasoning": "recorded"})
        return {"mappings": out}
    mock = llm_provider.MockProvider(reply)
    monkeypatch.setattr(llm_provider, "get_provider", lambda name=None: mock)


def test_data_entry_on_a_spread_balances_and_keeps_each_line(tmp_path, mapping_llm):
    store.create_deal(DealMeta(id="sp", name="Example", base_unit="INR_crore"))
    add_local_file("sp", _spread(tmp_path / "Example_Report.pdf"))
    s = runner.run_agent("sp", "data_entry")
    h = s.financials.historicals
    assert h["ppe"]["FY26A"].value == 1000
    assert h["trade_payables"]["FY26A"].value == 300          # both wrapped lines, each with its own figures
    assert h["revenue_from_operations"]["FY26A"].value == 5000
    bal = [c for c in s.financials.checks if c.id.startswith("bal:")]
    assert bal and all(c.status == "pass" for c in bal)
    assert not [c for c in s.financials.checks if c.id.startswith("src:") and c.status == "fail"]


def test_for_an_actual_year_the_reported_statement_wins_over_the_plan(tmp_path, mapping_llm):
    """The plan carries the last actual year too. Where its figure differs from the audited statement for
    that year, the audited figure is used, whichever file was uploaded first or has more lines; the
    difference is still put to the analyst."""
    from openpyxl import Workbook
    wb = Workbook()
    ws = wb.active
    ws.title = "Plan P&L (Rs crore)"
    for row in (["(In Rs. crore)"], ["Particulars", "FY26A", "FY27E", "FY28E"], ["Revenue from operations", 5000, 5500, 6000],
                ["Other income", 900, 120, 130], ["Employee benefits expense", 3000, 3300, 3600]):
        ws.append(row)
    plan = tmp_path / "Example_Plan.xlsx"
    wb.save(plan)
    # a statement page cut short: no profit line, so it is not a whole statement
    page = ["Example Limited", "Statement of Profit and Loss", *HEAD, "Revenue from operations 5,000 4,000",
            "Other income 100 80", "Employee benefits expense 3,000 2,500"]
    pdf = tmp_path / "Example_Accounts.pdf"
    write_pdf(pdf, [page])
    store.create_deal(DealMeta(id="rp", name="Example", base_unit="INR_crore"))
    add_local_file("rp", plan)
    add_local_file("rp", pdf)
    s = runner.run_agent("rp", "data_entry")
    print("CONFLICT_DEBUG", s.financials.periods_actual, [(m.source_label, m.fsa_id, m.method, m.source.file) for m in s.mapping_log], [q.text for q in s.questions], s.agents["data_entry"].notes)
    oi = s.financials.historicals["other_income"]["FY26A"]
    assert oi.value == 100 and oi.sources[0].file == "Example_Accounts.pdf"
    assert any(":conflict:" in q.id and "Other Income FY26A" in q.text for q in s.questions)


def test_a_plan_line_with_no_side_takes_the_side_the_accounts_give_it(tmp_path, monkeypatch):
    """A plan balance sheet without current / non-current headings: 'Borrowings' goes where the reported
    balance sheet holds most of it, 'Other liabilities' to the current side, both flagged for review, so the
    plan's balance sheet balances. No figure is split or changed."""
    def reply(req):
        out = []
        for n, line in re.findall(r"^#(\d+) \| (.+)$", req.user_content, re.M):
            label, head = line.split(" | ")[0].lower(), line.lower()
            fid = ("long_term_borrowings" if "borrowings" in label and "heading: non-current" in head else
                   "short_term_borrowings" if "borrowings" in label and "heading: current" in head else "unmapped")
            out.append({"row": int(n), "fsa_id": fid, "confidence": "high" if fid != "unmapped" else "low",
                        "reasoning": "recorded"})
        return {"mappings": out}
    mock = llm_provider.MockProvider(reply)
    monkeypatch.setattr(llm_provider, "get_provider", lambda name=None: mock)
    from openpyxl import Workbook
    wb = Workbook()
    ws = wb.active
    ws.title = "Plan BS"
    for row in (["(In Rs. crore)"], ["Particulars", "FY26A", "FY27E"],
                ["Property, plant and equipment", 1000, 1100], ["Cash and cash equivalents", 500, 600],
                ["Total assets", 1500, 1700], ["Equity share capital", 900, 1000], ["Total equity", 900, 1000],
                ["Borrowings", 450, 400], ["Other liabilities", 150, 300], ["Total equity and liabilities", 1500, 1700]):
        ws.append(row)
    plan = tmp_path / "Example_Plan.xlsx"
    wb.save(plan)
    accounts = ["Example Limited", "Balance Sheet", *HEAD, "Non-current assets",
                "Property, plant and equipment 1,000 900", "Current assets", "Cash and cash equivalents 500 400",
                "Total assets 1,500 1,300", "Equity", "Equity share capital 900 800", "Total equity 900 800",
                "Non-current liabilities", "Borrowings 350 300", "Current liabilities", "Borrowings 100 50",
                "Trade payables 150 150", "Total equity and liabilities 1,500 1,300"]
    pdf = tmp_path / "Example_Accounts.pdf"
    write_pdf(pdf, [accounts])
    store.create_deal(DealMeta(id="sd", name="Example", base_unit="INR_crore"))
    add_local_file("sd", plan)
    add_local_file("sd", pdf)
    s = runner.run_agent("sd", "data_entry")
    p = s.financials.projections
    assert p["long_term_borrowings"]["FY27E"].value == 400
    assert p["other_current_liabilities"]["FY27E"].value == 300
    bal = {c.period: c.status for c in s.financials.checks if c.id.startswith("bal:")}
    assert bal.get("FY27E") == "pass"
    flagged = [d for d in s.mapping_log if d.source_label in ("Borrowings", "Other liabilities") and d.source.sheet]
    assert flagged and all(d.confidence == "low" and "current or non-current" in d.reasoning for d in flagged)


def test_a_profit_line_with_no_fsa_row_is_named_not_dropped(tmp_path, mapping_llm):
    """A share of an associate's result has no row on GT's FSA, so the FSA's profit before tax differs
    from the client's by exactly that line: the question names the line instead of a generic 'a line is
    missing'."""
    page = ["Example Limited", "Statement of Profit and Loss", *HEAD,
            "Revenue from operations 5,000 4,000", "Other income 100 80", "Employee benefits expense 3,000 2,500",
            "Other expenses 1,100 900", "Profit before share of associate and tax 1,000 680",
            "Share of profit/(loss) of associate (net of tax) (250) 120", "Profit before tax 750 800",
            "Current tax 200 200", "Profit for the year 550 600"]
    pdf = tmp_path / "Example_Accounts.pdf"
    write_pdf(pdf, [page])
    store.create_deal(DealMeta(id="as", name="Example", base_unit="INR_crore"))
    add_local_file("as", pdf)
    s = runner.run_agent("as", "data_entry")
    q = [x for x in s.questions if x.id.startswith("data_entry:check:sub:pbt")]
    assert q and "Share of profit/(loss) of associate (net of tax)" in q[0].text
    assert any(r["label"].startswith("Share of profit") for r in s.financials.master_rows)


@pytest.mark.parametrize("note_lines, flagged", [
    (("Prepaid expenses 10 8", "Security deposits 6 4"), False),          # another table of the note: no flag
    (("Prepaid expenses 500 450", "Security deposits 380 380"), True),    # the breakdown, 20 short: flagged
])
def test_a_note_far_from_its_face_line_is_not_flagged_as_not_adding_up(tmp_path, mapping_llm, note_lines, flagged):
    face = ["Example Limited", "Balance Sheet", "(In Rs. crore)", "Particulars Note March 31, 2026 March 31, 2025",
            "Non-current assets", "Property, plant and equipment 1,000 900", "Current assets",
            "Other current assets 9 900 850", "Total assets 1,900 1,750", "Equity",
            "Equity share capital 1,900 1,750", "Total equity and liabilities 1,900 1,750"]
    note = ["Example Limited", "Notes to the financial statements", "9. OTHER CURRENT ASSETS", "(In Rs. crore)", "Particulars As at", "March 31, 2026 March 31, 2025",
            *note_lines, "Total other current assets " + ("16 12" if not flagged else "880 830")]
    pdf = tmp_path / "Example_Accounts.pdf"
    write_pdf(pdf, [face, note])
    store.create_deal(DealMeta(id="nf", name="Example", base_unit="INR_crore"))
    add_local_file("nf", pdf)
    s = runner.run_agent("nf", "data_entry")
    assert s.financials.historicals["other_current_assets"]["FY26A"].value == 900
    msgs = " ".join(r["review"] for r in s.financials.master_rows)
    assert ("does not add up" in msgs) is flagged


def test_a_balance_sheet_with_only_one_side_says_so(tmp_path, mapping_llm):
    """Accounts that start at the equity and liabilities page: the balance question names the missing side
    instead of pointing at mapping flags."""
    page = ["Example Limited", "Balance Sheet (contd.)", *HEAD, "Equity", "Equity share capital 300 300",
            "Total equity 300 300", "Current liabilities", "Trade payables 200 150",
            "Total equity and liabilities 500 450", "See accompanying notes to the financial statements"]
    pdf = tmp_path / "Example_Accounts.pdf"
    write_pdf(pdf, [page])
    store.create_deal(DealMeta(id="os", name="Example", base_unit="INR_crore"))
    add_local_file("os", pdf)
    s = runner.run_agent("os", "data_entry")
    q = next(x for x in s.questions if x.id == "data_entry:check:balance")
    assert "No asset lines were found for FY25A, FY26A" in q.text


def test_a_numbered_list_inside_a_note_is_not_a_note(tmp_path, monkeypatch):
    """A related-party note lists people with serial numbers ('4. Mr. A Example') that collide with the
    note numbers of face lines. Those rows are never the breakdown of note 4 or note 7, even when the model,
    asked to place them under the face line, would do so."""
    def reply(req):
        face_id = re.search(r"which is mapped to '[^']*' \(([a-z_]+)\)", req.user_content)
        rows = re.findall(r"^#(\d+) \|", req.user_content, re.M)
        return {"mappings": [{"row": int(n), "fsa_id": face_id.group(1) if face_id else "unmapped",
                              "confidence": "high" if face_id else "low", "reasoning": "recorded"} for n in rows]}
    mock = llm_provider.MockProvider(reply)
    monkeypatch.setattr(llm_provider, "get_provider", lambda name=None: mock)
    face = ["Example Limited", "Balance Sheet", "(In Rs. crore)", "Particulars Note March 31, 2026 March 31, 2025",
            "Non-current assets", "Property, plant and equipment 4 1,000 900", "Goodwill 7 500 500",
            "Total assets 1,500 1,400", "Equity", "Equity share capital 1,500 1,400",
            "Total equity and liabilities 1,500 1,400"]
    note = ["Example Limited", "Notes to the financial statements", "30. RELATED PARTY TRANSACTIONS",
            "(In Rs. crore)", "Particulars Year ended", "March 31, 2026 March 31, 2025",
            "4. Mr. A Example", "Short term employee benefits 12 10", "Share based compensation 3 2",
            "7. Ms. B Example", "Sitting fees 1 1", "Commission 2 2"]
    pdf = tmp_path / "Example_Accounts.pdf"
    write_pdf(pdf, [face, note])
    from ppa.intake import notes
    note_tables = [t for t in tables_from_file(pdf, pdf.name)[0] if t.classification == "notes"]
    assert not any(b.number in ("4", "7") for b in notes.blocks(note_tables))
    store.create_deal(DealMeta(id="rpn", name="Example", base_unit="INR_crore"))
    add_local_file("rpn", pdf)
    s = runner.run_agent("rpn", "data_entry")
    assert not [v for v in s.financials.note_splits if v["face_label"] in ("Property, plant and equipment", "Goodwill")]
    assert s.financials.historicals["ppe"]["FY26A"].value == 1000
    assert not any("Sitting fees" in r["label"] or "employee benefits" in r["label"].lower()
                   for r in s.financials.master_rows)


def test_a_plan_actual_column_is_only_compared_with_the_reported_year(tmp_path, mapping_llm):
    """The plan's FY26A column is not a source for FY26: its totals are compared with the reported ones, a
    difference is one question, and Master Data does not list the plan's FY26A figures."""
    from openpyxl import Workbook
    wb = Workbook()
    ws = wb.active
    ws.title = "Plan P&L"
    for row in (["(In Rs. crore)"], ["Particulars", "FY26A", "FY27E"], ["Revenue from operations", 5200, 5500],
                ["Employee benefits expense", 3000, 3300], ["Other expenses", 1100, 1200],
                ["Profit before tax", 1100, 1000]):
        ws.append(row)
    plan = tmp_path / "Example_Plan.xlsx"
    wb.save(plan)
    page = ["Example Limited", "Statement of Profit and Loss", *HEAD, "Revenue from operations 5,000 4,000",
            "Employee benefits expense 3,000 2,500", "Other expenses 1,100 900", "Profit before tax 900 600",
            "See accompanying notes to the financial statements"]
    pdf = tmp_path / "Example_Accounts.pdf"
    write_pdf(pdf, [page])
    store.create_deal(DealMeta(id="pc", name="Example", base_unit="INR_crore"))
    add_local_file("pc", plan)
    add_local_file("pc", pdf)
    s = runner.run_agent("pc", "data_entry")
    assert s.financials.historicals["revenue_from_operations"]["FY26A"].sources[0].file == "Example_Accounts.pdf"
    q = next(x for x in s.questions if x.id == "data_entry:plan_vs_reported")
    assert "Revenue from operations FY26A: plan 5,200.00 vs reported 5,000.00" in q.text
    plan_rows = [r for r in s.financials.master_rows if "Example_Plan.xlsx" in r["sources"] and r["role"] != "input"]
    assert plan_rows and not any("FY26A" in r["values"] for r in plan_rows)
