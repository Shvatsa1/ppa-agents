"""Market pack: stitching, the read API, a tiny build, bhavcopy adjustments, Screener parsing."""
from __future__ import annotations

import json
import sqlite3
from datetime import date
from pathlib import Path

import pytest

from ppa.market.actions import classify_factor, today_adjusted
from ppa.market.build import build_pack
from ppa.market.dates import parse_d
from ppa.market.httpclient import FetchError
from ppa.market.pack import PackMissing, closes, coverage, masked_dates, rate_series, security, shares_outstanding
from ppa.market.rates import files_named
from ppa.market.rawstore import save_raw
from ppa.market.screener import borrowings_breakdown, company, fetch_raw, parse_number
from ppa.market.stitch import alias_table, sector_index, stitch_closes, stitching_map
from ppa.market.update import parse_bhav, update_pack


def test_module_entry_accepts_the_command(capsys, monkeypatch, tmp_path):
    monkeypatch.setenv("MARKET_PACK_DIR", str(tmp_path))
    from ppa.market.cli import main
    assert main(["market", "status"]) == 1
    assert "market data package not installed" in capsys.readouterr().out


def test_dates_and_index_stitching():
    assert parse_d("2011-01-03T09:15:00") == 20110103
    assert parse_d("02-06-2014") == 20140602
    names = {"CNX Nifty", "Nifty 50", "CNX 500", "Nifty 500", "CNX DEFTY"}
    mapping = stitching_map(names, {"Nifty 50": ["CNX Nifty"]})
    assert mapping["CNX Nifty"] == "Nifty 50"
    assert mapping["CNX 500"] == "Nifty 500"
    assert "CNX DEFTY" not in mapping
    aliases = alias_table()
    assert "CNX Nifty Junior" in aliases["Nifty Next 50"]
    junior = stitching_map(
        {"CNX Nifty Junior", "Nifty Junior", "Nifty Next 50", "CNX DEFTY"},
        aliases,
    )
    assert junior["CNX Nifty Junior"] == "Nifty Next 50"
    assert "CNX DEFTY" not in junior
    merged, report = stitch_closes([
        ("CNX 500", 20200101, 1.0),
        ("Nifty 500", 20200101, 2.0),
        ("CNX 500", 20200102, 3.0),
    ], {"CNX 500": "Nifty 500"})
    assert ("Nifty 500", 20200101, 2.0) in merged
    assert ("Nifty 500", 20200102, 3.0) in merged
    assert all(name != "CNX 500" for name, _, _ in merged)
    row = report[0]
    assert row["dates_kept_canonical"] == 1 and row["dates_filled_from_source"] == 1
    assert sector_index("Information Technology") == "Nifty IT"
    assert sector_index("Oil Gas & Consumable Fuels") == "Nifty Oil & Gas"
    assert sector_index("Textiles") is None


def test_factor_band_and_simple_ratio():
    assert classify_factor(100, 100) is None
    assert classify_factor(99, 100) is None
    factor, status = classify_factor(50, 100)
    assert factor == 0.5 and status == "auto"
    factor, status = classify_factor(1, 100)
    assert factor == 0.01 and status == "flagged"
    assert today_adjusted(100, 100, 51) == 51
    assert today_adjusted(None, None, 10) == 10


def test_pack_build_and_reads(tmp_path, monkeypatch):
    root = tmp_path / "truedata"
    _source(root)
    pack = tmp_path / "market"
    (pack / "reference").mkdir(parents=True)
    _write_csv(pack / "reference" / "ind_nifty500list_20260101.csv",
               ["preamble", "Symbol,Company Name,Industry,ISIN Code", "SYN,Synthetic Co,Information Technology,INE000TEST01"])
    manifest = build_pack(root, pack, log=lambda _m: None)
    assert manifest["coverage"]["prices"]["rows"] == 2
    assert manifest["coverage"]["indices"]["names"] == 2  # Nifty 50 and CNX DEFTY; CNX Nifty stitched
    assert any(item["from"] == "CNX Nifty" and item["to"] == "Nifty 50" for item in manifest["stitching"])
    monkeypatch.setenv("MARKET_PACK_DIR", str(pack))
    series = closes("SYN", date(2024, 1, 1), date(2024, 1, 31))
    assert list(series.index) == [date(2024, 1, 2), date(2024, 1, 3)]
    assert series.iloc[0] == 40
    raw = closes("SYN", date(2024, 1, 1), date(2024, 1, 31), adjusted=False)
    assert raw.iloc[0] == 80
    assert masked_dates("SYN", date(2024, 1, 1), date(2024, 1, 31)) == [date(2024, 1, 2)]
    assert security("SYN")["name"] == "Synthetic Co"
    assert security("SYN")["industry"] == "Information Technology"
    assert shares_outstanding("SYN", date(2023, 6, 1)) == (200.0, "a.html")
    assert shares_outstanding("SYN", date(2024, 6, 1)) == (300.0, "c.html")
    assert coverage()["coverage"]["prices"]["symbols"] == 1
    with pytest.raises(PackMissing):
        monkeypatch.setenv("MARKET_PACK_DIR", str(tmp_path / "missing"))
        closes("SYN", date(2024, 1, 1), date(2024, 1, 31))


def test_from_date_drops_earlier_prices(tmp_path):
    root = tmp_path / "truedata"
    _source(root)
    manifest = build_pack(root, tmp_path / "market", from_date=date(2024, 1, 3), log=lambda _m: None)
    assert manifest["coverage"]["prices"]["rows"] == 1
    assert manifest["coverage"]["prices"]["min_d"] == 20240103


def test_rate_series_skips_missing_observations(tmp_path, monkeypatch):
    pack = tmp_path / "market"
    (pack / "rates").mkdir(parents=True)
    (pack / "rates" / "DGS20_20260101.csv").write_text(
        "observation_date,DGS20\n2024-01-02,4.21\n2024-01-03,.\n2024-01-04,4.30\n", encoding="utf-8")
    monkeypatch.setenv("MARKET_PACK_DIR", str(pack))
    series = rate_series("DGS20")
    assert list(series.index) == [date(2024, 1, 2), date(2024, 1, 4)]
    assert series.iloc[0] == 4.21


def test_raw_save_never_overwrites(tmp_path):
    first = save_raw(tmp_path, "DGS20", b"a", "https://example.test/a", "csv")
    second = save_raw(tmp_path, "DGS20", b"b", "https://example.test/b", "csv")
    assert first.read_bytes() == b"a"
    assert second.read_bytes() == b"b"
    assert first.with_name(first.name + ".meta.json").is_file()


def test_rate_file_list_skips_the_sidecar(tmp_path):
    folder = tmp_path / "rates"
    folder.mkdir()
    data = folder / "damodaran_histimpl_20261214.xls"
    data.write_bytes(b"xls")
    (folder / "damodaran_histimpl_20261214.xls.meta.json").write_text("{}", encoding="utf-8")
    found = files_named(tmp_path, "damodaran_histimpl_")
    assert found == [data]


def test_bhav_adjustment_and_resume(tmp_path):
    root = tmp_path / "truedata"
    _source(root)
    pack = tmp_path / "market"
    build_pack(root, pack, log=lambda _m: None)
    calls = []

    def fetch(url: str) -> bytes:
        calls.append(url)
        if "BhavCopy" in url:
            return b"TckrSymb,SctySrs,ClsPric,PrvsClsgPric\nSYN,EQ,50,50\nOTHER,SM,9,9\n"
        raise FetchError(url, 404, "404")

    # Source prices end 2024-01-03. The next weekday is 2024-01-04.
    result = update_pack(pack, date(2024, 1, 4), fetch=fetch)
    assert result["prices_rows"] == 1
    db = sqlite3.connect(pack / "pack.sqlite")
    prior = db.execute("SELECT close_adj FROM prices WHERE symbol='SYN' AND d=20240102").fetchone()[0]
    # Earlier adjusted closes are scaled by 50/80 = 0.625, which is the ratio 5/8.
    assert prior == pytest.approx(25.0)
    today = db.execute("SELECT close_adj, close_raw FROM prices WHERE symbol='SYN' AND d=20240104").fetchone()
    assert today[1] == 50
    assert today[0] == pytest.approx(40 * (50 / 80))
    status = db.execute("SELECT status FROM corporate_actions WHERE ex_d=20240104").fetchone()
    assert status[0] == "auto"
    assert calls and all("BhavCopy" in url for url in calls)
    manifest = json.loads((pack / "manifest.json").read_text(encoding="utf-8"))
    assert manifest["coverage"]["prices"]["max_d"] == 20240104
    assert manifest["coverage"]["prices"]["rows"] == 3
    assert manifest["coverage"]["corporate_actions"]["rows"] == 2
    again = []
    update_pack(pack, date(2024, 1, 4), fetch=lambda url: again.append(url))
    assert again == []


def test_bhav_parser_keeps_only_equity_series():
    rows = parse_bhav(b"TckrSymb,SctySrs,ClsPric,PrvsClsgPric\nSYN,EQ,10,9\nZZ,XX,1,1\n")
    assert rows == [{"symbol": "SYN", "close": 10.0, "prev_close": 9.0}]


def test_screener_parses_tables_and_falls_back(tmp_path, monkeypatch):
    monkeypatch.setenv("MARKET_PACK_DIR", str(tmp_path / "market"))
    pages = {
        "consolidated": _page(balance=False),
        "standalone": _page(balance=True),
    }

    def fake(url, symbol=None):
        if url.endswith("/consolidated/"):
            return pages["consolidated"]
        if "/schedules/" in url:
            raise FetchError(url, 403, "refused")
        return pages["standalone"]

    monkeypatch.setattr("ppa.market.screener.fetch_raw", fake)
    page = company("syn")
    assert page.basis == "standalone"
    assert page.name == "Synthetic Co"
    assert page.market_cap == 1234
    assert page.tables["balance-sheet"]["Borrowings"]["Mar 2025"] == 12
    assert "Sales" in page.tables["profit-loss"]
    assert page.tables["profit-loss"]["Tax %"]["Mar 2025"] == 26
    assert "TTM" not in page.tables["profit-loss"]["Tax %"]  # blank cell is absent, not zero
    assert page.tables["profit-loss"]["Tax %"]["Mar 2024"] == 25
    assert any("no balance sheet" in note for note in page.parse_notes)
    assert borrowings_breakdown(page, "Mar 2025") is None
    assert parse_number("") is None
    assert parse_number("0") == 0


def test_screener_cache_skips_a_second_download(tmp_path, monkeypatch):
    monkeypatch.setenv("MARKET_PACK_DIR", str(tmp_path / "market"))
    calls = []

    def download(url):
        calls.append(url)
        return b"<html>ok</html>"

    monkeypatch.setattr("ppa.market.screener._download", download)
    url = "https://www.screener.in/company/SYN/consolidated/"
    assert fetch_raw(url) == fetch_raw(url)
    assert calls == [url]


def _source(root: Path) -> None:
    cash = root / "raw" / "nse" / "cash_eod"
    cash.mkdir(parents=True)
    db = sqlite3.connect(cash / "NSE_cash_eod_15yr.db")
    db.execute("CREATE TABLE eod_adjusted_v2 (symbol TEXT, timestamp TEXT, raw_close REAL, adj_factor REAL, adj_open REAL, adj_high REAL, adj_low REAL, adj_close REAL)")
    db.execute("CREATE TABLE return_mask (symbol TEXT, date TEXT, reason TEXT, source TEXT)")
    db.execute("CREATE TABLE corporate_action_events (symbol TEXT, ex_date TEXT, raw_ratio REAL, snapped_factor REAL, status TEXT)")
    db.executemany("INSERT INTO eod_adjusted_v2 VALUES (?,?,?,?,?,?,?,?)", [
        ("SYN", "2024-01-02T09:15:00", 80, 0.5, 0, 0, 0, 40),
        ("SYN", "2024-01-03T09:15:00", 80, 0.5, 0, 0, 0, 40),
    ])
    db.execute("INSERT INTO return_mask VALUES ('SYN', '2024-01-02', 'bar_gap', 'panel')")
    db.execute("INSERT INTO corporate_action_events VALUES ('SYN', '2020-01-02T09:15:00', 0.5, 0.5, 'auto')")
    db.commit()
    db.close()
    index = root / "raw" / "nse" / "index_eod"
    index.mkdir(parents=True)
    idb = sqlite3.connect(index / "NSE_index_eod.db")
    idb.execute("CREATE TABLE nse_index_eod (index_name TEXT, symbol TEXT, date TEXT, index_date_raw TEXT, open REAL, high REAL, low REAL, close REAL)")
    idb.executemany("INSERT INTO nse_index_eod VALUES (?,?,?,?,?,?,?,?)", [
        ("CNX Nifty", "CNXNIFTY", "2024-01-02 00:00:00", "02-01-2024", 1, 1, 1, 100),
        ("Nifty 50", "NIFTY", "2024-01-02 00:00:00", "02-01-2024", 1, 1, 1, 200),
        ("CNX DEFTY", "DEFTY", "2024-01-02 00:00:00", "02-01-2024", 1, 1, 1, 5),
        ("Nifty 50", "NIFTY", "2024-01-04 00:00:00", "04-01-2024", 1, 1, 1, 210),
    ])
    idb.commit()
    idb.close()
    shares = root / "data" / "fundamentals"
    shares.mkdir(parents=True)
    _write_csv(shares / "bvps_pit.csv", [
        "symbol,fiscal_period_end,consolidated,shares_outstanding,source_file",
        "SYN,2023-03-31,Consolidated,200,a.html",
        "SYN,2023-03-31,Non-Consolidated,100,b.html",
        "SYN,2024-03-31,Non-Consolidated,300,c.html",
    ])


def _write_csv(path: Path, lines: list[str]) -> None:
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def _page(balance: bool) -> bytes:
    balance_html = """
    <section id="balance-sheet"><table>
      <tr><th></th><th>Mar 2024</th><th>Mar 2025</th></tr>
      <tr><td>Borrowings +</td><td>10</td><td>12</td></tr>
    </table></section>
    """ if balance else ""
    html = f"""
    <div id="company-info" data-company-id="999">
      <h1>Synthetic Co</h1>
      <div class="company-links">
        <a href="/market/IN01/">Technology</a>
        <a href="/market/IN0101/">Software</a>
      </div>
    </div>
    <div class="company-profile">Writes software.</div>
    <ul id="top-ratios">
      <li><span class="name">Market Cap</span><span class="number">1,234 Cr.</span></li>
      <li><span class="name">Current Price</span><span class="number">100</span></li>
      <li><span class="name">Face Value</span><span class="number">10</span></li>
    </ul>
    {balance_html}
    <section id="profit-loss"><table>
      <tr><th></th><th>Mar 2024</th><th>Mar 2025</th><th>TTM</th></tr>
      <tr><td>Sales</td><td>100</td><td>110</td><td>120</td></tr>
      <tr><td>Tax %</td><td>25%</td><td>26%</td><td></td></tr>
    </table></section>
    """
    return html.encode()


def test_weo_csv_is_kept_raw_and_copied_as_tsv(tmp_path, monkeypatch):
    body = b"COUNTRY,INDICATOR,TIME_PERIOD,OBS_VALUE\nIND,PCPIPCH,2026,4.2\nUSA,PCPIPCH,2026,2.1\n"
    url = "https://api.imf.org/external/sdmx/3.0/data/dataflow/IMF.RES/WEO/~/*?c[INDICATOR]=PCPIPCH"

    class Dummy:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    seen = {}

    def grab(http, requested, throttle, headers=None):
        seen["url"] = requested
        return body

    monkeypatch.setattr("ppa.market.rates.client", lambda: Dummy())
    monkeypatch.setattr("ppa.market.rates.get_bytes", grab)
    from ppa.market.rates import fetch_rates
    report = fetch_rates(tmp_path, series="IMF_WEO", weo_url=url, weo_edition="2026oct")
    assert report.ok
    assert "%5BINDICATOR%5D=PCPIPCH" in seen["url"]
    saved = list((tmp_path / "rates").glob("imf_weo_2026oct_*.csv"))
    tsvs = [path for path in (tmp_path / "rates").glob("imf_weo_2026oct_*.tsv") if path.is_file()]
    assert len(saved) == 1 and len(tsvs) == 1
    assert saved[0].read_bytes() == body
    assert b"IND\tPCPIPCH\t2026\t4.2" in tsvs[0].read_bytes()
    meta = json.loads(Path(str(saved[0]) + ".meta.json").read_text(encoding="utf-8"))
    assert "PCPIPCH" in meta["url"]


def test_reference_header_not_on_first_line(tmp_path):
    from ppa.market.reference import read_reference_table
    path = tmp_path / "list.csv"
    path.write_text("Nifty 500\nCompany Name,Industry,Symbol,ISIN Code\nAaa,Information Technology,AAA,INE1\n", encoding="utf-8")
    rows = read_reference_table(path)
    assert rows == [{
        "symbol": "AAA", "name": "Aaa", "isin": "INE1",
        "industry": "Information Technology", "basic_industry": None,
    }]
