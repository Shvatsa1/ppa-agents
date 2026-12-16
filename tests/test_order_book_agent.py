"""Customer contracts: stub total, questions, statement-of-work flags, and the order-book cells."""
from datetime import date

from openpyxl import Workbook

from ppa.agents.base import RunContext
from ppa.agents.customer_contracts.agent import (
    Q_CR, Q_MATCH, Q_MISSING, Q_PERIOD, Q_TOTAL, Q_UNIT, CustomerContractsAgent,
)
from ppa.agents.customer_contracts.allocate import use_lone_total
from ppa.agents.customer_contracts.read_table import read_grid
from ppa.agents.customer_contracts.schema import AmountColumn, OrderBookLayout, SowExtract, SowItem
from ppa.agents.customer_contracts.sow import facts_from, flags_for
from ppa.llm.provider import LLMResult, RawResult
from ppa.orchestrator.step import unsourced
from ppa.state.models import DealMeta, DealState, FileRecord, Question, SourceRef, Val

FYE = "03-31"
AGENT = CustomerContractsAgent()


class _LLM:
    def __init__(self, layout=None, sow=None):
        self.layout, self.sow, self.purposes = layout, sow, []

    def complete(self, req):
        self.purposes.append(req.purpose)
        data = self.layout if req.purpose.startswith("layout") else self.sow
        return LLMResult(data=data, raw=RawResult(), attempts=1, total_cost_usd=0.0)


def _deal(**kw):
    meta = dict(id="acme", name="Acme", target="Acme Components", acquirer="Zenith Holdings",
                valuation_date="2025-09-30", fiscal_year_end=FYE, base_unit="INR_mn", currency="INR")
    meta.update(kw)
    return DealState(deal=DealMeta(**meta))


def _ctx(folder, llm=None):
    up, run = folder / "up", folder / "run"
    up.mkdir()
    run.mkdir()
    return RunContext("acme", "t", run, up, llm=llm)


def _sheet(folder, rows, headers=None, caption="Open orders (Rs. in lakhs)", name="book.xlsx"):
    wb = Workbook()
    ws = wb.active
    ws.title = "Signed book"
    if caption is not None:
        ws.append([caption])
    ws.append(headers or ["Customer", "SOW", "Oct-25"])
    for row in rows:
        ws.append(row)
    path = folder / "up" / name
    path.parent.mkdir(parents=True, exist_ok=True)
    wb.save(path)
    return path


def _file(name, role="order_book", kind="excel"):
    return FileRecord(name=name, original_name=name, kind=kind, size_bytes=100, role=role)


def _run(state, ctx):
    return AGENT.run(state, ctx)


def _cc(result):
    return result.updates["intangibles.customer_contracts"]


def _revenue(state, amount):
    state.financials.historicals = {"revenue_from_operations": {
        "FY25A": Val(value=amount, set_by="data_entry", status="filled",
                     sources=[SourceRef(file="fsa.xlsx", sheet="P&L", cell="C10")])}}


def test_precheck_does_not_stop_work_for_missing_optional_dates():
    assert AGENT.precheck(_deal(valuation_date=None)) is None
    assert AGENT.precheck(_deal(fiscal_year_end=None)) is None
    assert AGENT.precheck(_deal(fiscal_year_end="13-40"))
    assert AGENT.precheck(_deal()) is None


def test_dated_lakhs_fill_the_stub_and_the_cells(tmp_path):
    ctx = _ctx(tmp_path)
    _sheet(tmp_path, [["Acme Components", "SOW-1", 100]])
    state = _deal()
    state.files = [_file("book.xlsx")]
    result = _run(state, ctx)
    cc = _cc(result)
    assert cc["b32_thousands"]["value"] == 10000
    assert cc["b32_thousands"]["status"] == "filled"
    assert cc["total_stub"]["value"] == 10
    assert cc["stub"]["days"] == 183
    assert cc["rows"][0]["lines"][0]["stub_amount"] == 10
    assert not unsourced(cc)
    assert not result.questions

    state.intangibles = {"customer_contracts": cc}
    from ppa.agents.customer_contracts.workbook import HEADERS, model_writes
    writes = model_writes(state)
    assert writes[0].cell == "B32" and writes[0].value == 10000
    assert writes[1].rows[0] == HEADERS
    assert writes[1].rows[1][0] == "Acme Components"
    assert writes[1].rows[1][5] == "book.xlsx, Signed book, 3"


def test_no_book_is_blocking_and_none_writes_zero(tmp_path):
    ctx = _ctx(tmp_path)
    state = _deal()
    missing = _run(state, ctx)
    assert missing.questions[0].id == Q_MISSING and missing.questions[0].blocking
    assert "updates" not in missing.model_dump() or "intangibles.customer_contracts" not in missing.updates

    state.questions = [Question(id=Q_MISSING, agent="customer_contracts", field_path="files",
                                text="No order book", blocking=True, answer="none")]
    done = _run(state, ctx)
    cc = _cc(done)
    assert cc["b32_thousands"]["value"] == 0
    assert cc["b32_thousands"]["status"] == "filled"
    assert cc["b32_thousands"]["sources"][0]["file"] == "answer"
    assert cc["b32_thousands"]["sources"][0]["quote"] == "none"
    assert cc["rows"] == []
    state.intangibles = {"customer_contracts": cc}
    from ppa.agents.customer_contracts.workbook import model_writes
    writes = model_writes(state)
    assert len(writes) == 1 and writes[0].value == 0


def test_no_caption_within_revenue_is_the_base_unit(tmp_path):
    ctx = _ctx(tmp_path)
    _sheet(tmp_path, [["Acme Components", "SOW-1", 10]], caption=None)
    state = _deal()
    state.files = [_file("book.xlsx")]
    _revenue(state, 100)
    result = _run(state, ctx)
    cc = _cc(result)
    assert cc["b32_thousands"]["value"] == 10000
    assert cc["b32_thousands"]["confidence"] == "medium"
    assert "150%" in cc["b32_thousands"]["reasoning"]
    assert not unsourced(cc)
    asked = next(q for q in result.questions if q.id == Q_UNIT)
    assert not asked.blocking
    assert "₹ million" in asked.text and "10,000.00" in asked.text

    state.questions = [asked.model_copy(update={"answer": "₹ million [INR_mn]"})]
    confirmed = _run(state, ctx)
    assert _cc(confirmed)["b32_thousands"]["value"] == 10000
    assert _cc(confirmed)["b32_thousands"]["status"] == "overridden"
    assert not any(q.id == Q_UNIT for q in confirmed.questions)


def test_no_caption_above_revenue_asks_and_writes_nothing(tmp_path):
    ctx = _ctx(tmp_path)
    _sheet(tmp_path, [["Acme Components", "SOW-1", 10000]], caption=None)
    state = _deal()
    state.files = [_file("book.xlsx")]
    _revenue(state, 10)
    result = _run(state, ctx)
    cc = _cc(result)
    assert any(q.id == Q_UNIT and not q.blocking for q in result.questions)
    assert cc["b32_thousands"]["value"] is None
    assert cc["b32_thousands"]["status"] == "needs_answer"
    state.intangibles = {"customer_contracts": cc}
    from ppa.agents.customer_contracts.workbook import model_writes
    assert model_writes(state) == []


def test_a_sheet_total_that_disagrees_is_still_filled(tmp_path):
    ctx = _ctx(tmp_path)
    _sheet(tmp_path, [["Acme Components", "SOW-1", 100], ["Grand total", None, 150]])
    state = _deal()
    state.files = [_file("book.xlsx")]
    result = _run(state, ctx)
    cc = _cc(result)
    assert cc["b32_thousands"]["status"] == "filled"
    assert cc["b32_thousands"]["value"] == 10000
    assert any(q.id == Q_TOTAL for q in result.questions)
    assert any(c["id"] == "cc:total" and c["status"] == "fail" for c in cc["checks"])


def test_undated_amounts_wait_then_take_the_share(tmp_path):
    ctx = _ctx(tmp_path)
    _sheet(tmp_path, [["Acme Components", 40]], headers=["Customer", "Unexecuted"])
    state = _deal()
    state.files = [_file("book.xlsx")]
    first = _run(state, ctx)
    assert any(q.id == Q_PERIOD and not q.blocking for q in first.questions)
    assert _cc(first)["b32_thousands"]["value"] is None

    state.questions = [Question(id=Q_PERIOD, agent="customer_contracts",
                                field_path="intangibles.customer_contracts.total_stub",
                                text="share", blocking=False, answer="All within the stub")]
    full = _cc(_run(state, ctx))
    assert full["b32_thousands"]["status"] == "overridden"
    assert full["b32_thousands"]["set_by"] == "user:analyst"
    assert full["b32_thousands"]["value"] == 4000

    state.questions[0].answer = "40%"
    part = _cc(_run(state, ctx))
    assert part["b32_thousands"]["value"] == 1600


def test_relationship_revenue_and_unmatched_names(tmp_path):
    ctx = _ctx(tmp_path)
    _sheet(tmp_path, [["Acme Components Limited", "SOW-1", 100]])
    state = _deal()
    state.files = [_file("book.xlsx")]
    state.intangibles = {"customer_relationships": {"customers": [
        {"name": "Acme Components Pvt Ltd"},
        {"name": "Acme Components Limited", "merge_into": "Acme Components Pvt Ltd"},
    ], "stub_revenue": 100}}
    matched = _run(state, ctx)
    assert not any(q.id == Q_MATCH for q in matched.questions)
    assert _cc(matched)["rows"][0]["matched_customer"] == "Acme Components Pvt Ltd"
    assert any(c["id"] == "cc:vs_cr" and c["status"] == "pass" for c in _cc(matched)["checks"])

    _sheet(tmp_path, [["Northwind Traders", "SOW-9", 100]])
    state.intangibles["customer_relationships"]["stub_revenue"] = 1
    over = _run(state, ctx)
    assert any(q.id == Q_MATCH and "Northwind Traders" in q.text for q in over.questions)
    assert any(q.id == Q_CR for q in over.questions)
    assert any(c["id"] == "cc:vs_cr" and c["status"] == "fail" for c in _cc(over)["checks"])

    state.intangibles = {"customer_relationships": {"customers": [{"name": "Acme Components Pvt Ltd"}]}}
    warned = _run(state, ctx)
    assert any(c["id"] == "cc:vs_cr" and c["status"] == "warn" for c in _cc(warned)["checks"])
    assert not any(q.id == Q_CR for q in warned.questions)


def test_revenue_after_the_stub_is_a_note(tmp_path):
    ctx = _ctx(tmp_path)
    _sheet(tmp_path, [["Acme Components", "SOW-1", 10, 90]],
           headers=["Customer", "SOW", "Oct-25", "Apr-26"])
    state = _deal()
    state.files = [_file("book.xlsx")]
    result = _run(state, ctx)
    cc = _cc(result)
    assert cc["beyond_note"]
    assert any(c["id"] == "cc:beyond" and c["status"] == "warn" for c in cc["checks"])
    assert not result.questions
    assert cc["total_stub"]["value"] == 1
    assert cc["total_beyond_stub"]["value"] == 9


def test_a_lone_total_is_the_book(tmp_path):
    ctx = _ctx(tmp_path)
    _sheet(tmp_path, [["Grand total", None, 50]])
    state = _deal()
    state.files = [_file("book.xlsx")]
    cc = _cc(_run(state, ctx))
    assert cc["b32_thousands"]["value"] == 5000
    assert cc["b32_thousands"]["status"] == "filled"
    assert all(c["id"] != "cc:total" or c["status"] == "pass" for c in cc["checks"])


def test_use_lone_total_moves_the_only_total_into_the_rows():
    grid = [["Customer", "Oct-25"], ["Grand total", 50]]
    table = read_grid(grid, "book.xlsx", "Book", FYE)
    assert table.rows == [] and table.totals
    use_lone_total(table)
    assert table.totals == []
    assert table.rows[0].customer == "Grand total"
    assert table.rows[0].amounts == {"Oct-25": 50}


def test_layout_reading_fills_a_sheet_the_rules_miss(tmp_path):
    ctx = _ctx(tmp_path, _LLM(layout=OrderBookLayout(
        header_row=2, customer_column="A",
        amount_columns=[AmountColumn(column="B", period_text="Oct-25"),
                        AmountColumn(column="C", period_text="not on the sheet")],
        unit_caption="Rs. in lakhs")))
    _sheet(tmp_path, [["Acme Components", 100, None]],
           headers=["Counterparty", "Oct-25", "Window B"], caption="Rs. in lakhs")
    state = _deal()
    state.files = [_file("book.xlsx")]
    result = _run(state, ctx)
    assert ctx.llm.purposes[0].startswith("layout")
    cc = _cc(result)
    assert cc["b32_thousands"]["value"] == 10000
    assert cc["source"]["file"] == "book.xlsx"


def test_a_quote_that_is_not_in_the_document_is_dropped_and_a_real_one_flags():
    pages = [(1, "Statement of work SOW-1 for Acme Components. The work ends 31 January 2025. "
                 "Contract value INR 1,000.")]
    items = [
        SowItem(customer_quote="Zenith Holdings", sow_quote="SOW-9",
                end_quote="31 January 2025", value_quote="INR 1,000"),
        SowItem(customer_quote="Acme Components", sow_quote="SOW-1",
                end_quote="31 January 2025", value_quote="INR 1,000"),
        SowItem(customer_quote="Acme Components", sow_quote="SOW-1",
                end_quote="not in the document", value_quote="made up"),
    ]
    facts, rejected = facts_from(items, pages, "acme_sow.docx")
    # Zenith is not in the document. The third item's end and value are each rejected.
    assert rejected == 3
    assert len(facts) == 2
    assert facts[0].end == date(2025, 1, 31) and facts[0].absolute == 1000
    assert facts[1].end is None and facts[1].absolute is None
    flags = flags_for(
        [{"customer": "Acme Components", "sow": "SOW-1", "absolute": 10_000_000}],
        facts, date(2025, 9, 30), {"INR": 1.0})
    assert len(flags) == 1
    assert "before the valuation date" in flags[0]
    assert "above the statement-of-work" in flags[0]


def test_statement_of_work_flags_become_one_question(tmp_path):
    from docx import Document
    ctx = _ctx(tmp_path, _LLM(sow=SowExtract(items=[
        SowItem(customer_quote="Zenith Holdings", sow_quote="SOW-9",
                end_quote="31 January 2025", value_quote="INR 1,000"),
        SowItem(customer_quote="Acme Components", sow_quote="SOW-1",
                end_quote="31 January 2025", value_quote="INR 1,000"),
    ])))
    doc = Document()
    doc.add_paragraph("Statement of work SOW-1 for Acme Components. The work ends 31 January 2025. "
                      "Contract value INR 1,000.")
    doc.save(tmp_path / "up" / "acme_sow.docx")
    _sheet(tmp_path, [["Acme Components", "SOW-1", 100]])
    state = _deal()
    state.files = [_file("book.xlsx"), _file("acme_sow.docx", role="client_data", kind="word")]
    result = _run(state, ctx)
    sow_q = [q for q in result.questions if q.id == "customer_contracts:sow"]
    assert len(sow_q) == 1 and not sow_q[0].blocking
    assert "before the valuation date" in sow_q[0].text
    assert "above the statement-of-work" in sow_q[0].text
    assert _cc(result)["b32_thousands"]["value"] == 10000
    assert any("left out" in n for n in result.notes)


def test_detail_table_follows_the_setting_and_a_formula_is_refused(tmp_path, monkeypatch):
    from ppa.agents.customer_contracts.workbook import HEADERS, model_writes
    from ppa.excel.contributions import CellWrite, apply

    section = {"b32_thousands": {
        "value": 5800, "status": "filled", "set_by": "customer_contracts",
        "sources": [{"file": "book.xlsx"}],
    }, "rows": [{"customer": "Acme Components", "sow": "SOW-1",
                 "lines": [{"period": "Oct-25", "amount": 5.8, "stub_amount": 5.8}],
                 "source": {"file": "book.xlsx", "sheet": "Signed book", "row": 3}}]}
    state = _deal()
    state.intangibles = {"customer_contracts": section}
    both = model_writes(state)
    assert both[0].value == 5800 and both[1].rows[0] == HEADERS

    monkeypatch.setenv("ORDER_BOOK_WRITE_DETAIL", "false")
    assert len(model_writes(state)) == 1

    section["b32_thousands"]["status"] = "suggested"
    assert model_writes(state) == []

    def _book():
        wb = Workbook()
        wb.active.title = "Order book details"
        return wb

    template = _book()
    template.active["B32"] = "=1+1"
    out = _book()
    refused = apply(out, [CellWrite("Order book details", "B32", 5800,
                                    agent="customer_contracts", status="filled")], template)
    assert refused.refused_formula and not refused.written
    assert out["Order book details"]["B32"].value is None

    blank = _book()
    landed = apply(out, [CellWrite("Order book details", "B32", 5800, number_format="#,##0.00",
                                   agent="customer_contracts", status="filled")], blank)
    assert landed.written[0]["value"] == 5800
    assert out["Order book details"]["B32"].value == 5800


def test_amounts_before_the_valuation_date_stay_out_of_the_total(tmp_path):
    ctx = _ctx(tmp_path)
    _sheet(tmp_path, [["Acme Components", "SOW-1", 100]], headers=["Customer", "SOW", "Aug-25"])
    state = _deal()
    state.files = [_file("book.xlsx")]
    cc = _cc(_run(state, ctx))
    assert cc["b32_thousands"]["value"] == 0
    assert cc["b32_thousands"]["status"] == "filled"
    assert cc["rows"][0]["stub_amount"] == 0
