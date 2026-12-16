"""US peers typed as US:SYMBOL: betas against the US index, D/E from EDGAR, a 2-year default. No network."""
from datetime import date

from ppa.agents.comparables import agent as comp_agent
from ppa.agents.comparables.compute import (
    apply_filters, attach_unlevered, is_us, parse_settings_answer, peer_edits, settings_from, us_ticker,
)
from ppa.market import us_filings, us_prices


def _window(raw):
    return {"raw": raw, "blume": 0.67 * raw + 0.33, "weeks": 104, "zero_share": 0.0, "r2": 0.4,
            "insufficient": False}


def _fake_betas(symbols, index, as_of, years, include_returns=True, pack=None):
    return {"as_of": as_of.isoformat(), "index": index, "symbols": [
        {"symbol": symbols[0], "price_source": "fixture",
         "windows": {"2": _window(1.10), "3": _window(1.00), "5": _window(0.90)}}]}


def test_default_window_is_two_years():
    assert settings_from(None, [])["default_window_years"] == 2


def test_us_symbols_and_settings_parse():
    assert peer_edits("+US:ACME +us:zeta -ABCD") == (["US:ACME", "US:ZETA"], ["ABCD"])
    assert is_us("US:ACME") and not is_us("ABCD") and us_ticker("US:acme") == "ACME"
    out = parse_settings_answer("window=5 us_index=NASDAQCOM")
    assert out["us_index"] == "NASDAQCOM" and out["default_window_years"] == 5
    assert "default_index" not in out


def test_us_peer_measured_and_unlevered(monkeypatch):
    monkeypatch.setattr(us_prices, "weekly_betas", _fake_betas)
    monkeypatch.setattr(us_filings, "company_leverage",
                        lambda symbol, as_of, **kw: {"de": 0.25, "debt": 50.0, "market_equity": 200.0,
                                                     "filing": {"form": "10-K"}, "tags_summed": ["LongTermDebt"]})
    settings = settings_from(None, [])
    candidate = {"symbol": "US:ACME", "name": "US:ACME", "source": "typed", "similarity": 5, "include": True}
    notes = []
    comp_agent._measure_us(candidate, settings, date(2025, 3, 31), notes)
    assert notes == []
    assert candidate["index_used"] == "SP500"
    assert candidate["levered"] == 1.10                      # 2-year window by default
    assert set(candidate["betas"]) == {"2y|SP500", "3y|SP500", "5y|SP500"} or len(candidate["betas"]) == 3
    assert candidate["de"] == 0.25 and candidate["tax"] == 0.21
    attach_unlevered(candidate, settings)
    assert abs(candidate["unlevered"] - 1.10 / (1 + 0.79 * 0.25)) < 1e-9
    apply_filters([candidate], settings)
    assert candidate["status"] == "included"


def test_us_peer_with_three_year_window(monkeypatch):
    monkeypatch.setattr(us_prices, "weekly_betas", _fake_betas)
    monkeypatch.setattr(us_filings, "company_leverage", lambda symbol, as_of, **kw: {"de": 0.0})
    settings = settings_from(None, ["window=3"])
    candidate = {"symbol": "US:ACME", "name": "US:ACME", "source": "typed"}
    comp_agent._measure_us(candidate, settings, date(2025, 3, 31), [])
    assert candidate["levered"] == 1.00


def test_us_peer_without_data_is_left_unmeasured(monkeypatch):
    def boom(*a, **k):
        raise us_prices.MarketDataError("no such ticker")
    monkeypatch.setattr(us_prices, "weekly_betas", boom)
    monkeypatch.setattr(us_filings, "company_leverage", boom)
    candidate = {"symbol": "US:NOPE", "name": "US:NOPE", "source": "typed"}
    notes = []
    comp_agent._measure_us(candidate, settings_from(None, []), date(2025, 3, 31), notes)
    assert candidate["insufficient"] and candidate["de"] is None and len(notes) == 2
