import copy

from conftest import SPA_REPLY, load_into_deal

from ppa.llm import provider as llm_provider
from ppa.orchestrator import runner
from ppa.state import store
from ppa.state.models import DealMeta


def _deal():
    store.create_deal(DealMeta(id="spa", name="Acme", base_unit="INR_mn"))
    return "spa"


def test_spa_extraction_verified_and_summed_in_python(recorded_llm):
    d = _deal()
    load_into_deal(d, "acme_full", only=["Acme_SPA.pdf"])
    s = runner.run_agent(d, "spa_reader")
    assert s.agents["spa_reader"].status == "done"
    c = s.consideration
    by = {i.type: i for i in c.items}
    assert by["cash_at_close"].amount.value == 1250.0 and by["deferred"].amount.value == 150.0
    assert by["cash_at_close"].amount.sources[0].clause == "3.2" and by["cash_at_close"].amount.sources[0].page == 2
    assert all(i.amount.confidence == "high" for i in c.items)               # every quote found verbatim
    assert c.total_excl_contingent.value == 1400.0                           # escrow and earn-out not added
    assert c.contingent_max.value == 200.0 and by["contingent_earnout"].needs_fair_value
    from ppa.state.dates import effective_valuation_date
    assert s.deal.valuation_date is None
    assert effective_valuation_date(s) == ("2024-07-15", True)
    ids = {q.id.split(":")[1] for q in s.questions}
    assert {"earnout_fv", "deferred_pv", "adjustments"} <= ids
    req = recorded_llm.calls[0]
    assert req.role == "judgement" and "[p.2 · clause 3.4]" in req.user_content


def test_docx_spa_gives_same_answer(recorded_llm):
    d = _deal()
    load_into_deal(d, "acme_full", only=["Acme_SPA.docx"])
    s = runner.run_agent(d, "spa_reader")
    assert s.consideration.total_excl_contingent.value == 1400.0


def test_invented_quote_is_downgraded(monkeypatch):
    reply = copy.deepcopy(SPA_REPLY)
    reply["components"][0]["cite"]["quote"] = "The price is INR 9,999 payable at once"
    reply["components"][0]["amount_text"] = "INR 9,999"
    mock = llm_provider.MockProvider(lambda req: reply)
    monkeypatch.setattr(llm_provider, "get_provider", lambda name=None: mock)
    d = _deal()
    load_into_deal(d, "acme_full", only=["Acme_SPA.pdf"])
    s = runner.run_agent(d, "spa_reader")
    cash = next(i for i in s.consideration.items if i.type == "cash_at_close")
    assert cash.amount.confidence == "low"
    assert s.consideration.terms["unverified_quotes"]


def test_model_down_raises_blocking_question():
    d = _deal()
    load_into_deal(d, "acme_full", only=["Acme_SPA.pdf"])
    s = runner.run_agent(d, "spa_reader")          # conftest: mock provider with no answers
    assert s.agents["spa_reader"].status == "blocked"
    assert any(q.id == "spa_reader:model" and not q.answer for q in s.questions)
