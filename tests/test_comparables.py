"""Comparables: leverage, filters, the peer sheet, and a run on synthetic prices."""
from datetime import date, timedelta

import pandas as pd
import pytest
from openpyxl import load_workbook

from ppa.agents.base import RunContext
from ppa.agents.comparables.agent import ComparablesAgent, _map_export
from ppa.agents.comparables.compute import (
    apply_filters, coverage_end, load_settings, period_end, point_leverage, read_peer_export,
    selection_formula, selection_stat,
)
from ppa.agents.comparables.workbook import model_writes
from ppa.excel.attrition_cr import MODEL_TEMPLATE
from ppa.excel.contributions import apply
from ppa.llm.provider import LLMClient, MockProvider
from ppa.market.pack import PackMissing
from ppa.orchestrator.step import apply_result, unsourced
from ppa.state.models import DealMeta, DealState, Question

PROFILE = {
    "description": "It makes industrial valves for factories.",
    "service_lines": ["valves"],
    "customer_industries": ["factories"],
    "delivery_model": "manufacturing",
    "geographies": ["India"],
    "keywords": ["valves", "factories", "industrial", "manufacturing", "components"],
    "quotes": [{"file": "consultant", "page": 1, "text": "makes industrial valves for factories"}],
}


def _fridays(start: date, count: int) -> list[date]:
    day = start + timedelta(days=(4 - start.weekday()) % 7)
    return [day + timedelta(days=7 * i) for i in range(count)]


def _prices(dates, returns, start=100.0):
    level = start
    values = []
    for i, _day in enumerate(dates):
        values.append(level)
        if i < len(returns):
            level *= 1.0 + returns[i]
    return pd.Series(values, index=dates)


def _market():
    dates = _fridays(date(2021, 1, 8), 180)
    index_ret = [0.0125 + 0.005 * ((i % 5) - 2) for i in range(179)]
    stock_ret = [1.2 * r for r in index_ret]
    index = _prices(dates, index_ret)
    stock = _prices(dates, stock_ret)
    return dates, index, stock


class FakeReader:
    def __init__(self, dates, index, stock, industries=None, securities=None):
        self.dates = dates
        self.index = index
        self.stock = stock
        self.industries = industries or []
        self.securities = securities or []

    def coverage(self):
        return {"coverage": {"prices": {"max_d": 20261231}}}

    def pack_label(self):
        return "synthetic-pack.sqlite"

    def available_indices(self):
        return ["Nifty 500", "Nifty 50"]

    def index_closes(self, name, start, end):
        return self.index

    def closes(self, symbol, start, end, adjusted=True):
        return self.stock

    def masked_dates(self, symbol, start, end):
        return []

    def security(self, symbol):
        return {"symbol": symbol, "name": f"{symbol} Ltd", "industry": "Valves", "basic_industry": "Valves"}

    def shares(self, symbol, on):
        return {"shares": 1e8, "period_end": date(2024, 3, 31), "source": "synthetic"}

    def actions_between(self, symbol, start, end):
        return False

    def industry_values(self):
        return list(self.industries)

    def securities_in(self, industries, on):
        return list(self.securities)

    def by_isin(self, isin):
        return None

    def match_name(self, name):
        return None


class Page:
    def __init__(self, symbol, about, debt):
        self.symbol = symbol
        self.name = f"{symbol} Ltd"
        self.about = about
        self.sector = "Industrials"
        self.industry = "Valves"
        self.market_cap = 800.0
        self.face_value = 10.0
        self.basis = "consolidated"
        self.tables = {
            "balance-sheet": {"Borrowings": {"Mar 2024": debt}, "Equity Capital": {"Mar 2024": 20}},
            "profit-loss": {"Tax %": {"Mar 2022": 25, "Mar 2023": 25, "Mar 2024": 25}},
        }


class FakeScreener:
    def __init__(self, debt, about="Makes industrial valves for factories."):
        self.debt = debt
        self.about = about
        self.calls = []

    def company(self, symbol):
        self.calls.append(symbol)
        return Page(symbol, self.about, self.debt)

    def industry_peers(self, page):
        return []

    def search(self, query):
        return []

    def borrowings_breakdown(self, page, period):
        return None


def _state(valuation: date) -> DealState:
    return DealState(
        deal=DealMeta(id="t", name="Synthetic", valuation_date=valuation.isoformat(), target="Pinnacle Demo"),
        questions=[Question(
            id="comparables:describe", agent="comparables", field_path="comparables.target_profile",
            text="Describe the business.", blocking=True,
            answer="Pinnacle Demo Ltd makes industrial valves for factories.")])


def _ctx(tmp_path, mock, **options):
    return RunContext(
        deal_id="t", run_ts="ts", run_dir=tmp_path / "run", upload_dir=tmp_path / "up",
        options=options, llm=LLMClient(mock))


def test_leverage_tax_and_filters():
    assert period_end("Mar 2024") == date(2024, 3, 31)
    assert coverage_end({"coverage": {"prices": {"max_d": 20260407}}}) == date(2026, 4, 7)
    page = {
        "basis": "consolidated", "face_value": 10, "market_cap": 500,
        "tables": {
            "balance-sheet": {"Borrowings": {"Mar 2024": 100}, "Equity Capital": {"Mar 2024": 50}},
            "profit-loss": {"Tax %": {"Mar 2024": 25, "Mar 2023": 30, "Mar 2022": 20}},
        },
    }
    row = point_leverage(
        page, date(2024, 6, 30), 100, 100, 110, {"shares": 1e8, "source": "pack"}, False,
        {"debt_includes_leases": True}, None)
    assert row["market_cap_cr"] == pytest.approx(1000)
    assert row["de"] == pytest.approx(0.1)
    assert row["tax"] == pytest.approx(0.25)
    leased = point_leverage(
        page, date(2024, 6, 30), 100, 100, 110, None, False,
        {"debt_includes_leases": False}, {"Lease liabilities": 40})
    assert leased["debt_cr"] == pytest.approx(60)
    assert selection_formula("median", "K", 4, 8) == "=MEDIAN(K4:K8)"
    assert selection_formula("mean", "I", 4, 8) == "=AVERAGE(I4:I8)"
    assert selection_stat([1.0, 3.0], "median") == 2.0
    settings = load_settings()
    peer = {"symbol": "P001", "source": "industry", "similarity": 2, "include": True, "reason": "different products",
            "levered": 1.1, "de": 0.2, "unlevered": 0.9, "insufficient": False, "zero_share": 0.0, "rank_cap": 10}
    apply_filters([peer], settings)
    assert peer["status"] == "excluded"
    assert peer["exclusion_reason"].startswith("business not comparable")
    typed = dict(peer, source="typed", similarity=5, include=True, levered=4.0, reason="named by the consultant")
    apply_filters([typed], settings)
    assert typed["status"] == "included"


def test_peer_export_maps_an_exchange_ticker(tmp_path):
    path = tmp_path / "peers.csv"
    path.write_text("Ticker,Company Name,Levered Beta,Debt/Equity\nNSEI:P001,Synthetic Peer,1.1,0.2\n",
                    encoding="utf-8")
    rows = read_peer_export(path)
    assert rows[0]["ticker_clean"] == "P001"
    assert rows[0]["levered_beta"] == pytest.approx(1.1)

    class Names:
        def security(self, symbol):
            return {"symbol": "P001"} if symbol == "P001" else None

        def by_isin(self, isin):
            return None

        def match_name(self, name):
            return None

    assert _map_export(rows[0], Names()) == ("P001", "ticker")


def test_run_fills_median_beta_and_the_sheet_formula(tmp_path):
    dates, index, stock = _market()
    valuation = dates[-1]
    debt = 0.25 * float(stock.iloc[-1]) * 10
    agent = ComparablesAgent()
    agent.reader = FakeReader(dates, index, stock)
    agent.screener = FakeScreener(debt)
    mock = MockProvider({"target profile": PROFILE})
    state = _state(valuation)
    result = agent.run(state, _ctx(tmp_path, mock, peers=["P001", "P002", "P003", "P004"], auto_approve=True))
    assert unsourced(result.updates) == []
    comp = result.updates["comparables"]
    included = [c for c in comp["candidates"] if c["status"] == "included"]
    assert [c["symbol"] for c in included] == ["P001", "P002", "P003", "P004"]
    assert comp["selected"]["unlevered_beta"]["status"] == "filled"
    assert comp["selected"]["unlevered_beta"]["value"] == pytest.approx(1.2 / (1 + 0.75 * 0.25))
    assert comp["selected"]["de"]["value"] == pytest.approx(0.25)
    assert not any(q.blocking for q in result.questions)
    apply_result(state, agent, result)
    writes = model_writes(state)
    formulas = {w.cell: w.formula for w in writes if w.formula}
    assert formulas["CK19"] == "=MEDIAN(K4:K7)"
    assert formulas["CJ19"] == "=MEDIAN(I4:I7)"
    wb = load_workbook(MODEL_TEMPLATE)
    try:
        report = apply(wb, writes, wb)
    finally:
        wb.close()
    assert not report.refused_not_owned
    assert not report.refused_formula
    assert any(row["cell"] == "CK19" for row in report.written)


def test_the_agents_own_peer_list_is_written_without_approval(tmp_path):
    dates, index, stock = _market()
    agent = ComparablesAgent()
    agent.reader = FakeReader(dates, index, stock)
    agent.screener = FakeScreener(100)
    state = _state(dates[-1])
    result = agent.run(state, _ctx(tmp_path, MockProvider({"target profile": PROFILE}),
                                   peers=["P001", "P002", "P003", "P004"]))
    selected = result.updates["comparables"]["selected"]["unlevered_beta"]
    assert selected["status"] == "filled"
    assert any(s.get("file") == "default" and s.get("quote", "").startswith("peer list:")
               for s in selected["sources"])
    peers = next(q for q in result.questions if q.id == "comparables:peers")
    assert not peers.blocking
    apply_result(state, agent, result)
    written = {w.cell for w in model_writes(state)}
    assert "CK19" in written and "CJ19" in written


def test_an_unverified_quote_drops_the_peer(tmp_path):
    dates, index, stock = _market()
    reader = FakeReader(dates, index, stock, industries=["Valves"], securities=[
        {"symbol": "P009", "name": "Other Co", "industry": "Valves", "basic_industry": "Valves"}])
    agent = ComparablesAgent()
    agent.reader = reader
    agent.screener = FakeScreener(100, about="Builds pumps for mines and nothing else.")
    mock = MockProvider({
        "target profile": PROFILE,
        "industries": {"industries": [{"name": "Valves", "reason": "The target makes valves."}]},
        "similarity": {"peers": [{
            "symbol": "P009", "similarity": 5, "include": True,
            "reason": "It builds the same valves.", "quote": "this phrase is not written there",
        }]},
    })
    state = _state(dates[-1])
    result = agent.run(state, _ctx(tmp_path, mock, peers=["P001", "P002", "P003", "P004"], auto_approve=True))
    dropped = next(c for c in result.updates["comparables"]["candidates"] if c["symbol"] == "P009")
    assert dropped["status"] == "excluded"
    assert dropped["similarity"] == 2
    assert dropped["judgement"]["verified"] is False
    assert "same valves" not in dropped["exclusion_reason"]      # no exclusion that argues for the peer


def test_a_misquoted_peer_is_asked_once_more_and_kept(tmp_path):
    dates, index, stock = _market()
    agent = ComparablesAgent()
    agent.reader = FakeReader(dates, index, stock)
    from ppa.llm.provider import LLMResult
    calls = []

    class Twice:
        def complete(self, req):
            calls.append(req)
            quote = "valves for plants" if len(calls) > 1 else "valves in plants"
            data = req.schema.model_validate({"peers": [{
                "symbol": "P009", "similarity": "4", "include": True, "reason": "Same valves.", "quote": quote}]})
            return LLMResult(data=data, raw=None, attempts=1, total_cost_usd=0.0)
    ctx = _ctx(tmp_path, MockProvider({}))
    ctx.llm = Twice()
    peer = {"symbol": "P009", "source": "industry", "about": "Builds valves for plants.",
            "about_excerpt": "Builds valves for plants.", "about_hash": "h"}
    agent._judge(ctx, [peer], PROFILE, {}, [])
    assert len(calls) == 2 and peer["similarity"] == 4 and peer["include"] is True


def test_web_peers_must_be_in_the_market_package(tmp_path, monkeypatch):
    from ppa.llm.provider import LLMError
    dates, index, stock = _market()
    reader = FakeReader(dates, index, stock)
    reader.match_name = lambda n: {"symbol": "REAL", "name": "Real Valves Limited"} if n == "Real Valves Limited" else None
    reader.security = lambda s: {"symbol": s, "name": "Another Company Limited"}
    mock = MockProvider({"listed peers": {"peers": [{"name": "Real Valves"}, {"name": "Made Up Valves", "symbol": "ANOTH"}]}})
    agent, notes, prof = ComparablesAgent(), [], {"industries_chosen": [{"name": "Valves"}]}
    got = agent._web_peers(_ctx(tmp_path, mock), reader, prof, "Target Co", {}, notes)
    assert got == [("REAL", "Real Valves Limited")]                      # a wrong symbol does not let a name in
    assert mock.calls[0].web and "Target Co Valves listed peers" in mock.calls[0].user_content
    again = agent._web_peers(_ctx(tmp_path, mock), reader, {**prof}, "Target Co", {"web_search": prof["web_search"]}, notes)
    assert again == got and len(mock.calls) == 2      # a second search when few are named, then kept
    down = MockProvider({"listed peers": LLMError("no web")})
    assert agent._web_peers(_ctx(tmp_path, down), reader, prof, "Another Co", {}, notes) == []
    monkeypatch.setenv("PPA_WEB_PEERS", "false")
    assert agent._web_peers(_ctx(tmp_path, mock), reader, prof, "Target Co", {}, notes) == [] and len(mock.calls) == 2


def test_missing_pack_asks_instead_of_guessing(tmp_path):
    class Missing(FakeReader):
        def coverage(self):
            raise PackMissing(tmp_path / "market")

    dates, index, stock = _market()
    agent = ComparablesAgent()
    agent.reader = Missing(dates, index, stock)
    result = agent.run(_state(dates[-1]), _ctx(tmp_path, MockProvider({}), peers=["P001"]))
    assert any(q.blocking and "market data package" in q.text for q in result.questions)
    assert "comparables" not in result.updates or not (result.updates.get("comparables") or {}).get("selected")


def test_empty_state_writes_nothing():
    assert model_writes(DealState(deal=DealMeta(id="t", name="t"))) == []
