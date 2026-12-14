"""US prices, Friday returns and EDGAR leverage. No network: fixtures and a fake source."""
from __future__ import annotations

import json
from datetime import date, timedelta
from pathlib import Path

import pandas as pd
import pytest

from ppa.market.beta import mark_masked, weekly_beta
from ppa.market.rawstore import save_raw
from ppa.market.us_filings import (
    Fact,
    SecUserAgentMissing,
    cik_for,
    company_leverage,
    leverage_from_facts,
    sec_user_agent,
    select_debt,
)
from ppa.market.us_prices import (
    MarketDataError,
    fred_csv_url,
    history_start,
    load_index,
    load_us_config,
    load_yahoo,
    overlapping_closes,
    parse_fred_csv,
    parse_yahoo_chart,
    resolve_index,
    weekly_betas,
    weekly_returns,
    yahoo_chart_url,
)

FIXTURE = Path(__file__).resolve().parent / "fixtures" / "us_market"
AS_OF = date(2025, 12, 31)


def _series(levels: dict[date, float]) -> pd.Series:
    days = sorted(levels)
    return pd.Series([levels[day] for day in days], index=days, dtype="float64")


def _levels():
    fridays = [date(2024, 1, 5), date(2024, 1, 12), date(2024, 1, 19), date(2024, 1, 26), date(2024, 2, 2)]
    index_levels = dict(zip(fridays, [100.0, 110.0, 104.5, 125.4, 125.4]))
    stock_levels = dict(zip(fridays, [100.0, 120.0, 108.0, 151.2, 151.2]))
    # A mid-week print must not replace Friday's close.
    index_levels[date(2024, 1, 10)] = 1.0
    stock_levels[date(2024, 1, 10)] = 1.0
    return fridays, index_levels, stock_levels


def test_parsers_read_the_saved_fixtures():
    yahoo = parse_yahoo_chart((FIXTURE / "yahoo_chart.json").read_bytes(), "SYN", "https://example.test/chart")
    assert [(bar.day.isoformat(), bar.close, bar.adj_close) for bar in yahoo.bars] == [
        ("2024-01-05", 100.0, 99.0),
        ("2024-01-08", 110.0, 108.5),
    ]
    fred = parse_fred_csv((FIXTURE / "fred_sp500.txt").read_bytes(), "SP500", "https://example.test/fred")
    assert [(bar.day.isoformat(), bar.close) for bar in fred.bars] == [("2024-01-05", 100.0), ("2024-01-08", 102.0)]
    assert fred.source_id == "fred:SP500"
    with pytest.raises(MarketDataError):
        parse_yahoo_chart(b'{"chart": {"result": null, "error": {"code": "Not Found"}}}', "SYN", "https://example.test")


def test_index_names_and_friday_simple_returns_match_the_beta():
    cfg = load_us_config()
    assert resolve_index("^GSPC", cfg)["id"] == "SP500"
    assert resolve_index("S&P 500", cfg)["fred"] == "SP500"
    assert resolve_index("RUT", cfg)["fred"] is None
    assert resolve_index("^RUT", cfg)["yahoo"] == "^RUT"
    fridays, index_levels, stock_levels = _levels()
    # Thursday stands in for a Friday holiday, at the level Friday would have had.
    holiday = fridays[2]
    index_levels[holiday - timedelta(days=1)] = index_levels.pop(holiday)
    stock_levels[holiday - timedelta(days=1)] = stock_levels.pop(holiday)
    index = _series(index_levels)
    stock = _series(stock_levels)
    as_of = fridays[-1]
    result = weekly_returns({"SYN": stock}, index, as_of, years=1, index_name="SP500")
    paired = [row for row in result.rows if row.values["SYN"] is not None and row.values["SP500"] is not None]
    assert len(paired) == 4
    assert paired[0].values["SYN"] == pytest.approx(0.20)
    assert paired[0].values["SP500"] == pytest.approx(0.10)
    assert paired[1].prev_week_end == fridays[1]
    beta = weekly_beta(stock, index, as_of, 1)
    assert beta.raw == pytest.approx(2.0)
    assert beta.weeks == 4
    assert result.rows[0].week_end.weekday() == 4


def test_a_masked_day_drops_the_stock_week():
    fridays, index_levels, stock_levels = _levels()
    stock = mark_masked(_series(stock_levels), [date(2024, 1, 10)])
    index = _series(index_levels)
    result = weekly_returns({"SYN": stock}, index, fridays[-1], years=1, index_name="SP500")
    present = [row for row in result.rows if row.values["SYN"] is not None]
    assert len(present) == 2
    beta = weekly_beta(stock, index, fridays[-1], 1)
    assert beta.weeks == 2
    assert beta.raw == pytest.approx(2.0)


def test_saved_chart_is_not_fetched_again(tmp_path):
    body = (FIXTURE / "yahoo_chart.json").read_bytes()
    start, end = date(2024, 1, 1), date(2024, 1, 31)

    class Once:
        calls = 0

        def fetch_raw(self, symbol, start, end, interval):
            self.calls += 1
            return yahoo_chart_url(symbol, start, end, interval), body, "json"

        def parse(self, content, symbol, url):
            return parse_yahoo_chart(content, symbol, url)

        def close(self):
            return None

    source = Once()
    first = load_yahoo("SYN", start, end, pack=tmp_path, source=source)
    assert source.calls == 1 and first.cached is False
    assert (tmp_path / "us" / "prices" / "SYN").exists()
    sidecar = list((tmp_path / "us" / "prices" / "SYN").glob("*.meta.json"))
    assert sidecar and "fetched_at_utc" in sidecar[0].read_text(encoding="utf-8")

    class Boom:
        def fetch_raw(self, *args):
            raise AssertionError("network")

        def parse(self, content, symbol, url):
            return parse_yahoo_chart(content, symbol, url)

    second = load_yahoo("SYN", start, end, pack=tmp_path, source=Boom())
    assert second.cached is True
    assert second.as_series("close").loc[date(2024, 1, 5)] == 100.0
    assert second.as_series("adj_close").loc[date(2024, 1, 8)] == 108.5


def test_fred_is_preferred_and_yahoo_is_the_fallback(tmp_path):
    fred_body = (FIXTURE / "fred_sp500.txt").read_bytes()

    class Fred:
        def fetch_raw(self, series_id):
            return fred_csv_url(series_id), fred_body, "csv"

        def close(self):
            return None

    class YahooBoom:
        def fetch_raw(self, *args):
            raise AssertionError("yahoo")

    # The fixture only covers early January, so ask for that window.
    series = load_index("SP500", date(2024, 1, 5), date(2024, 1, 8), pack=tmp_path, fred=Fred(), yahoo=YahooBoom())
    assert series.source_id == "fred:SP500"
    assert series.as_series("close").iloc[-1] == 102.0

    class FredDown:
        def fetch_raw(self, series_id):
            raise MarketDataError("fred down")

        def close(self):
            return None

    class Yahoo:
        def fetch_raw(self, symbol, start, end, interval):
            return yahoo_chart_url(symbol, start, end, interval), (FIXTURE / "yahoo_chart.json").read_bytes(), "json"

        def parse(self, content, symbol, url):
            return parse_yahoo_chart(content, symbol, url)

        def close(self):
            return None

    fallen = load_index("^GSPC", date(2024, 1, 5), date(2024, 1, 8), pack=tmp_path / "fallback", fred=FredDown(), yahoo=Yahoo())
    assert fallen.source_id == "yahoo:^GSPC"
    assert fallen.symbol == "SP500"


def test_overlap_flags_a_level_that_is_not_the_same():
    days = [date(2024, 1, 2) + timedelta(days=i) for i in range(10)]
    fred = pd.Series([100.0 + i for i in range(10)], index=days)
    yahoo = fred.copy()
    yahoo.iloc[-1] = fred.iloc[-1] + 1
    report = overlapping_closes(fred, yahoo, days=10, tolerance=0.02, fred_source="fred:SP500", yahoo_source="yahoo:^GSPC")
    assert report["all_match"] is False
    assert report["days"][-1]["match"] is False
    assert report["days"][0]["match"] is True


def test_cik_and_leverage_use_one_filing_without_double_counting():
    payload = json.loads((FIXTURE / "company_tickers.json").read_text(encoding="utf-8"))
    assert cik_for("syn", payload) == "0000000001"
    facts = json.loads((FIXTURE / "companyfacts.json").read_text(encoding="utf-8"))
    result = leverage_from_facts(
        facts, AS_OF, symbol="SYN", cik="0000000001",
        close=20.0, price_date=AS_OF, close_source="yahoo:SYN",
    )
    assert result["filing"]["form"] == "10-Q"
    assert result["filing"]["period_end"] == "2025-09-30"
    assert result["filing"]["filed"] == "2025-11-01"
    assert set(result["tags_summed"]) == {
        "LongTermDebtNoncurrent", "LongTermDebtCurrent", "ShortTermBorrowings",
        "FinanceLeaseLiabilityNoncurrent", "FinanceLeaseLiabilityCurrent",
    }
    assert result["debt"] == 900 + 200 + 60 + 15 + 55
    omitted = {row["tag"] for row in result["debt_omitted"]}
    assert {"LongTermDebt", "DebtCurrent", "FinanceLeaseLiability", "CommercialPaper"} <= omitted
    others = {row["tag"] for row in result["other_debt_tags"]}
    assert "CommercialPaper" not in others
    assert "OperatingLeaseLiability" not in others
    assert result["cash"]["value"] == 40
    assert result["shares"]["tag"] == "EntityCommonStockSharesOutstanding"
    assert result["shares"]["value"] == 520
    assert result["market_equity"] == 520 * 20
    assert result["de"] == pytest.approx(1230 / (520 * 20))
    # A later filing and a duration fact must not be the numbers above.
    assert 88888 not in {row["value"] for row in result["debt_components"]}
    assert 99999 not in {row["value"] for row in result["debt_components"]}


def test_a_newer_filing_replaces_older_tags_and_commercial_paper_is_not_added_twice():
    """The new filing tags debt with capital leases. Notes payable already include the paper."""
    def row(end, val, accn, form, filed, start=None):
        fact = {"end": end, "val": val, "accn": accn, "form": form, "filed": filed}
        if start:
            fact["start"] = start
        return fact

    old = "0001-24-000001"
    new = "0001-25-000009"
    payload = {"cik": 1, "entityName": "Fixture Co", "facts": {"us-gaap": {
        "LongTermDebtNoncurrent": {"units": {"USD": [row("2024-03-29", 80, old, "10-Q", "2024-05-02")]}},
        "LongTermDebtCurrent": {"units": {"USD": [row("2024-03-29", 10, old, "10-Q", "2024-05-02")]}},
        "LongTermDebtAndCapitalLeaseObligations": {"units": {"USD": [
            row("2025-09-26", 43177, new, "10-Q", "2025-10-23")]}},
        "LongTermDebtAndCapitalLeaseObligationsCurrent": {"units": {"USD": [
            row("2025-09-26", 1920, new, "10-Q", "2025-10-23")]}},
        "LongTermDebtAndCapitalLeaseObligationsIncludingCurrentMaturities": {"units": {"USD": [
            row("2025-09-26", 45097, new, "10-Q", "2025-10-23")]}},
        "CommercialPaper": {"units": {"USD": [row("2025-09-26", 1992, new, "10-Q", "2025-10-23")]}},
        "NotesAndLoansPayable": {"units": {"USD": [row("2025-09-26", 2319, new, "10-Q", "2025-10-23")]}},
        "FinanceLeaseLiability": {"units": {"USD": [row("2025-09-26", 500, new, "10-Q", "2025-10-23")]}},
    }, "dei": {
        "EntityCommonStockSharesOutstanding": {"units": {"shares": [
            row("2025-10-21", 100, new, "10-Q", "2025-10-23")]}},
    }}}
    result = leverage_from_facts(payload, AS_OF, symbol="SYN", cik="0000000001", close=10.0, price_date=AS_OF, close_source="yahoo:SYN")
    assert result["filing"]["filed"] == "2025-10-23"
    assert result["filing"]["period_end"] == "2025-09-26"
    assert set(result["tags_summed"]) == {
        "LongTermDebtAndCapitalLeaseObligations",
        "LongTermDebtAndCapitalLeaseObligationsCurrent",
        "NotesAndLoansPayable",
    }
    assert result["debt"] == 43177 + 1920 + 2319
    omitted = {row["tag"] for row in result["debt_omitted"]}
    assert "CommercialPaper" in omitted
    assert "FinanceLeaseLiability" in omitted
    assert "LongTermDebtAndCapitalLeaseObligationsIncludingCurrentMaturities" in omitted
    assert result["de"] == pytest.approx(result["debt"] / 1000)


def test_commercial_paper_is_added_when_nothing_else_covers_it():
    day, filed = date(2025, 9, 27), date(2025, 10, 31)

    def fact(tag, value):
        return Fact("us-gaap", tag, value, "USD", day, filed, "10-K", "0001")

    used, omitted = select_debt({
        "LongTermDebtNoncurrent": fact("LongTermDebtNoncurrent", 80),
        "LongTermDebtCurrent": fact("LongTermDebtCurrent", 12),
        "CommercialPaper": fact("CommercialPaper", 8),
    })
    assert {row.tag for row in used} == {"LongTermDebtNoncurrent", "LongTermDebtCurrent", "CommercialPaper"}
    assert sum(row.value for row in used) == 100
    assert "CommercialPaper" not in {row["tag"] for row in omitted}


def test_long_term_total_is_not_added_to_its_current_portion():
    day = date(2025, 9, 30)
    filed = date(2025, 11, 1)

    def fact(tag, value):
        return Fact("us-gaap", tag, value, "USD", day, filed, "10-Q", "0001")

    used, omitted = select_debt({
        "LongTermDebt": fact("LongTermDebt", 100),
        "LongTermDebtCurrent": fact("LongTermDebtCurrent", 10),
        "DebtCurrent": fact("DebtCurrent", 10),
    })
    assert [row.tag for row in used] == ["LongTermDebt"]
    assert sum(row.value for row in used) == 100
    assert {row["tag"] for row in omitted} >= {"LongTermDebtCurrent", "DebtCurrent"}


def test_leverage_reads_the_saved_filing_and_does_not_call_sec(tmp_path):
    cfg = load_us_config()
    cik = "0000000001"
    tickers = (FIXTURE / "company_tickers.json").read_bytes()
    facts = (FIXTURE / "companyfacts.json").read_bytes()
    save_raw(tmp_path / "us" / "filings" / "tickers", "company_tickers", tickers, cfg["sec"]["tickers_url"], "json")
    facts_url = cfg["sec"]["facts_url"].format(cik=cik)
    save_raw(tmp_path / "us" / "filings" / f"CIK{cik}", "companyfacts", facts, facts_url, "json")

    class Boom:
        def get(self, url):
            raise AssertionError(url)

    result = company_leverage("SYN", AS_OF, pack=tmp_path, client=Boom(), close=20.0, price_date=AS_OF, close_source="yahoo:SYN")
    assert result["facts_cached"] is True
    assert result["de"] == pytest.approx(1230 / (520 * 20))


def test_missing_sec_user_agent_is_refused(monkeypatch):
    monkeypatch.setattr("ppa.market.us_filings.setting", lambda key, default=None: None)
    with pytest.raises(SecUserAgentMissing):
        sec_user_agent()


def test_betas_from_cached_prices_do_not_fetch(tmp_path):
    """A window long enough for the URL check, with a handful of Friday closes inside it."""
    as_of = date(2024, 2, 2)
    start = history_start(as_of, 2)
    fridays, index_levels, stock_levels = _levels()
    index_levels = {day: level for day, level in index_levels.items() if day <= as_of}
    stock_levels = {day: level for day, level in stock_levels.items() if day <= as_of}
    # Coverage needs a print on the as-of date and one at the start of the window.
    index_levels.setdefault(start, index_levels[fridays[0]])
    fred_lines = ["observation_date,SP500"] + [f"{day.isoformat()},{level}" for day, level in sorted(index_levels.items())]
    save_raw(
        tmp_path / "us" / "indices" / "SP500", "fred_SP500",
        ("\n".join(fred_lines) + "\n").encode(), fred_csv_url("SP500"), "csv",
    )
    body = _chart(stock_levels)
    save_raw(
        tmp_path / "us" / "prices" / "SYN", "yahoo_1d", body,
        yahoo_chart_url("SYN", start, as_of, "1d"), "json",
    )

    class Boom:
        def fetch_raw(self, *args):
            raise AssertionError("network")

        def parse(self, content, symbol, url):
            return parse_yahoo_chart(content, symbol, url)

        def close(self):
            return None

    report = weekly_betas(["SYN"], "SP500", as_of, years=[2], pack=tmp_path, include_returns=True)
    assert report["index_source"] == "fred:SP500"
    assert report["index_cached"] is True
    assert report["symbols"][0]["cached"] is True
    assert report["symbols"][0]["windows"]["2"]["raw"] == pytest.approx(2.0)
    assert report["weekly_returns"]["weeks"]
    # The boom source is not wired in: a cache miss would have opened a socket. Re-read to be sure.
    again = load_yahoo("SYN", start, as_of, pack=tmp_path, source=Boom())
    assert again.cached is True


def _chart(levels: dict[date, float]) -> bytes:
    from datetime import datetime, timezone
    stamps = []
    closes = []
    for day in sorted(levels):
        stamps.append(int(datetime(day.year, day.month, day.day, 14, 30, tzinfo=timezone.utc).timestamp()))
        closes.append(levels[day])
    body = {"chart": {"result": [{"timestamp": stamps, "indicators": {
        "quote": [{"close": closes}], "adjclose": [{"adjclose": closes}],
    }}], "error": None}}
    return json.dumps(body).encode()


def test_us_commands_read_the_cache(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("MARKET_PACK_DIR", str(tmp_path))
    cfg = load_us_config()
    cik = "0000000001"
    save_raw(tmp_path / "us" / "filings" / "tickers", "company_tickers",
             (FIXTURE / "company_tickers.json").read_bytes(), cfg["sec"]["tickers_url"], "json")
    save_raw(tmp_path / "us" / "filings" / f"CIK{cik}", "companyfacts",
             (FIXTURE / "companyfacts.json").read_bytes(), cfg["sec"]["facts_url"].format(cik=cik), "json")
    start = AS_OF - timedelta(days=14)
    save_raw(tmp_path / "us" / "prices" / "SYN", "yahoo_1d", _chart({AS_OF: 20.0}),
             yahoo_chart_url("SYN", start, AS_OF, "1d"), "json")
    monkeypatch.setattr("ppa.market.us_filings.sec_user_agent", lambda: "ppa-test")
    monkeypatch.setattr("ppa.market.us_filings.EdgarClient.get", lambda self, url: (_ for _ in ()).throw(AssertionError(url)))
    monkeypatch.setattr("ppa.market.us_prices.YahooChartSource.fetch_raw", lambda self, *args: (_ for _ in ()).throw(AssertionError("yahoo")))
    from ppa.market.cli import main
    assert main(["market", "us-leverage", "--symbols", "syn", "--as-of", "2025-12-31"]) == 0
    report = json.loads(capsys.readouterr().out)
    assert report[0]["symbol"] == "SYN"
    assert report[0]["de"] == pytest.approx(1230 / (520 * 20))
    assert report[0]["tags_summed"]

