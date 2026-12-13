"""SPA reader additions: HTML input, long-document selection, PPA deal terms, deal set-up prefill."""
from conftest import FIXTURES, load_into_deal

from ppa.agents.spa_reader import agent as spa
from ppa.intake import doc_text
from ppa.intake.html_text import html_pages
from ppa.intake.uploads import guess_role
from ppa.llm import provider as llm_provider
from ppa.orchestrator import runner
from ppa.state import store
from ppa.state.models import DealMeta
from ppa.tools.data_guard import violations

HTML = FIXTURES / "html_spa" / "Acme_SPA.html"


def C(clause, page, quote):
    return {"clause": clause, "page": page, "quote": quote}


REPLY = {
    "buyer": "Zenith Holdings Inc", "sellers": ["R. Example", "S. Specimen"], "target": "Acme Components Pvt Ltd",
    "closing_date": {"iso": "2024-07-15", "cite": C("1.1", 2, "Closing Date means 15 July 2024")},
    "pct_acquired_text": "100%", "pct_cite": C("1.2", 2, "representing 100% of its issued share capital"),
    "price_mechanism": "completion_accounts",
    "components": [
        {"type": "cash_at_close", "description": "Closing Payment", "amount_text": "INR 1,250,000,000",
         "cite": C("3.2", 3, "the Purchaser shall pay INR 1,250,000,000 in cash")},
        {"type": "contingent_earnout", "description": "Earn-out", "amount_text": "INR 200,000,000",
         "amount_is_maximum": True, "cite": C("3.4", 3, "an additional amount of up to INR 200,000,000")},
    ],
    "deal_structure": "share_purchase",
    "structure_cite": C("2.1", 3, "The Sellers shall sell and the Purchaser shall purchase the Sale Shares"),
    "currency_text": "Indian Rupees (INR)",
    "currency_cite": C("3.1", 3, "shall be paid in Indian Rupees (INR)"),
    "earn_out_terms": [{"metric": "FY26 EBITDA (clause 1.4)", "periods": "financial year ending 31 March 2026",
                        "thresholds_text": "at least INR 320,000,000", "cap_text": "up to INR 200,000,000",
                        "payout_formula_text": "straight line from nil at INR 320,000,000 to the full amount at "
                                               "INR 380,000,000",
                        "payment_dates_text": "within 30 days after the audited accounts for that year are signed",
                        "cite": C("3.4", 3, "if FY26 EBITDA is at least INR 320,000,000")}],
    "working_capital_peg_text": "INR 80,000,000",
    "peg_cite": C("1.3", 2, "Target Working Capital means INR 80,000,000"),
    "transaction_costs": [{"description": "Each party bears its own costs",
                           "cite": C("5.1", 4, "Each party shall bear its own transaction costs")}],
    "specific_indemnities": [{"matter": "Income tax demand FY2021-22", "amount_text": "INR 30,000,000",
                              "cite": C("6.1", 4, "INR 30,000,000 of the Closing Payment shall be held in escrow")}],
    "governing_law": "India", "law_cite": C("7.1", 4, "This Agreement is governed by the laws of India"),
}


def _deal(**meta):
    store.create_deal(DealMeta(id="v2", name="Acme", base_unit="INR_mn", **meta))
    return "v2"


def _mock(monkeypatch, reply):
    mock = llm_provider.MockProvider(lambda req: reply)
    monkeypatch.setattr(llm_provider, "get_provider", lambda name=None: mock)
    return mock


def test_html_pages_breaks_and_number_only_clause_lines():
    pages = html_pages(HTML.read_text(encoding="utf-8"))
    assert len(pages) == 4                                     # three <hr> breaks
    assert "SHARE PURCHASE AGREEMENT" in pages[0][1] and "<" not in pages[0][1]
    ps = doc_text.passages(pages)
    clauses = {p.clause: p for p in ps}
    assert clauses["1.1"].text.startswith("1.1 Closing Date means")   # number on its own line joined
    assert clauses["3.4"].page == 3


def test_html_without_breaks_is_chunked_into_pages():
    body = "".join(f"<p>{n}. Clause {n} text " + "word " * 120 + "</p>" for n in range(1, 40))
    pages = html_pages(f"<html><body>{body}</body></html>")
    assert len(pages) > 3 and all(len(t) <= 3_800 for _, t in pages)


def test_long_clause_is_split_into_parts_with_same_clause():
    pages = [(1, "12.1 Definitions\n" + "\n".join(f"Term {i} means something long enough." for i in range(400)))]
    ps = doc_text.passages(pages, part_chars=2_000)
    assert len(ps) > 3 and all(p.clause == "12.1" for p in ps)


def test_select_keeps_every_topic_within_budget():
    filler = [doc_text.Passage(1, f"9.{i}", "purchase price consideration adjustment " * 60) for i in range(40)]
    earn = doc_text.Passage(5, "4.2", "The earn-out is payable on the milestone.")
    ps = [doc_text.Passage(1, None, "Agreement between the parties")] + filler + [earn]
    chosen = doc_text.select(ps, spa.KEYWORDS, spa.TOPICS, budget=8_000)
    assert earn in chosen and sum(len(p.text) for p in chosen) <= 8_000


def test_html_role_and_guard():
    assert guess_role("SPA_Target_Buyer.html", "html") == "spa"
    assert guess_role("Share-Subscription-and-Purchase-Agreement.htm", "html") == "spa"
    assert violations(["fixtures/synthetic/html_spa/a.html", "app/templates/x.html"]) == []
    assert len(violations(["docs/real_spa.htm", "SPA.html"])) == 2


def test_html_spa_end_to_end_fills_terms_and_deal(monkeypatch):
    _mock(monkeypatch, REPLY)
    d = _deal()
    load_into_deal(d, "html_spa")
    s = runner.run_agent(d, "spa_reader")
    assert s.agents["spa_reader"].status == "done"
    c = s.consideration
    assert c.deal_structure.value == "share_purchase" and c.deal_structure.confidence == "high"
    assert c.currency.value == "INR"
    assert c.earn_out_terms[0]["verified"] and c.earn_out_terms[0]["metric"].startswith("FY26 EBITDA")
    assert c.working_capital_peg["verified"] and c.specific_indemnities[0]["verified"]
    assert c.governing_law.value == "India"
    assert s.deal.target == "Acme Components Pvt Ltd" and s.deal.acquirer == "Zenith Holdings Inc"
    assert s.deal.pct_acquired == 100.0 and s.deal.deal_structure == "share_purchase"
    assert s.deal.prefilled["target"] == "spa_reader"
    assert not any(q.id == "spa_reader:currency" for q in s.questions)


def test_analyst_values_are_never_overwritten(monkeypatch):
    _mock(monkeypatch, REPLY)
    d = _deal(target="Analyst Target Name")
    load_into_deal(d, "html_spa")
    s = runner.run_agent(d, "spa_reader")
    assert s.deal.target == "Analyst Target Name" and "target" not in s.deal.prefilled
    assert s.deal.acquirer == "Zenith Holdings Inc"              # was empty, so filled


def test_currency_mismatch_raises_question(monkeypatch):
    reply = dict(REPLY, currency_text="US$", currency_cite=None)
    _mock(monkeypatch, reply)
    d = _deal()
    load_into_deal(d, "html_spa")
    s = runner.run_agent(d, "spa_reader")
    q = next(q for q in s.questions if q.id == "spa_reader:currency")
    assert "USD" in q.options[0] and s.deal.currency == "INR"
