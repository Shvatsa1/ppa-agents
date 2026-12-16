"""Cost of capital: rate files, the WACC_US arithmetic, and what is allowed into the model."""
from datetime import date
from types import SimpleNamespace

import pytest
from openpyxl import Workbook

from ppa.agents.base import RunContext
from ppa.agents.wacc import billing, compute
from ppa.agents.wacc.agent import WaccAgent
from ppa.agents.wacc.workbook import model_writes
from ppa.market import rates
from ppa.state.models import DealMeta, DealState, Question, Val


def test_fred_skips_holidays_and_takes_the_last_observation_on_or_before():
    series = rates.parse_fred_csv(
        "observation_date,DGS20\n2024-06-27,4.50\n2024-06-28,.\n2024-06-30,4.63\n2024-07-01,4.70\n")
    observed, value = rates.last_on_or_before(series, date(2024, 6, 29))
    assert observed == date(2024, 6, 27) and value == 4.50
    assert (date(2024, 6, 29) - observed).days == 2


def test_edition_dates_and_the_one_in_force():
    assert rates.parse_edition("damodaran_ctryprem_2024-07") == date(2024, 7, 1)
    assert rates.parse_edition("imf_weo_April_2024") == date(2024, 4, 1)
    assert rates.parse_edition("damodaran_ctryprem_24") == date(2024, 1, 1)
    assert rates.parse_edition("damodaran_ctryprem_25_20261214") == date(2025, 1, 1)
    assert rates.parse_edition("damodaran_ctryprem_19_20261214_2") == date(2019, 1, 1)
    jan = SimpleNamespace(stem="damodaran_ctryprem_2024-01")
    jul = SimpleNamespace(stem="damodaran_ctryprem_2024-07")
    # edition_on_or_before wants Path-like stems only through parse_edition(path.stem)
    from pathlib import Path
    root = Path(".")
    assert rates.parse_edition(jan.stem) <= date(2024, 6, 30) < rates.parse_edition(jul.stem)


def test_damodaran_percent_points_and_country_lookup(tmp_path):
    book = Workbook()
    ws = book.active
    ws["A1"] = "Country"
    ws["B1"] = "Country Risk Premium"
    ws["A2"] = "United States"
    ws["B2"] = 0
    ws["A3"] = "India"
    ws["B3"] = 2.22
    ws["A4"] = "United Kingdom"
    ws["B4"] = 0.48
    path = tmp_path / "damodaran_ctryprem_2024-01.xlsx"
    book.save(path)
    table = rates.parse_damodaran_crp(path, "country risk premium")
    assert rates.lookup_country(table, "United States") == 0
    assert rates.lookup_country(table, "India") == pytest.approx(0.0222)
    assert rates.lookup_country(table, "UK") == pytest.approx(0.0048)


def test_a_narrative_sheet_does_not_hide_the_country_table(tmp_path):
    book = Workbook()
    story = book.active
    story.title = "Explanation and FAQ"
    story["A1"] = "Country Risk Premiums"
    story["A2"] = "This note explains the country risk premium and is not the table."
    table = book.create_sheet("ERPs by country")
    table["A1"] = "Country"
    table["F1"] = "Country Risk Premium"
    table["A2"] = "United States"
    table["F2"] = 0
    table["A3"] = "India"
    table["F3"] = 2.18
    path = tmp_path / "damodaran_ctryprem_25.xlsx"
    book.save(path)
    parsed = rates.parse_damodaran_crp(path, "country risk premium")
    assert rates.lookup_country(parsed, "India") == pytest.approx(0.0218)
    assert rates.lookup_country(parsed, "United States") == 0


def test_inflation_year_uses_the_valuation_year_or_the_latest_earlier_one():
    series = {2023: 4.5, 2024: 4.2, 2026: 3.8}
    assert compute.inflation_year(series, 2024) == (pytest.approx(4.2), "2024")
    assert compute.inflation_year(series, 2025) == (pytest.approx(4.2), "2024")
    assert compute.inflation_year(series, 2022) == (None, "2022")


def test_imf_pcpipch_and_the_three_year_rules(tmp_path):
    path = tmp_path / "imf_weo_2024-04.tsv"
    years = list(range(2020, 2031))
    header = ["ISO", "WEO Subject Code", *[str(y) for y in years]]
    usa = ["USA", "PCPIPCH", *[str(2.0 + (y - 2020) * 0.1) for y in years]]
    ind = ["IND", "NGDP", *[str(y) for y in years]]
    path.write_text("\t".join(header) + "\n" + "\t".join(usa) + "\n" + "\t".join(ind) + "\n", encoding="utf-8")
    table = rates.parse_imf_weo(path)
    series = table["USA"]
    assert compute.inflation_for_rule(series, 2024, "valuation_year")[0] == pytest.approx(2.4)
    assert compute.inflation_for_rule(series, 2024, "valuation_year_plus_5")[0] == pytest.approx(2.9)
    avg, label = compute.inflation_for_rule(series, 2024, "average_next_5")
    assert label == "2025-2029"
    assert avg == pytest.approx(sum(series[y] for y in range(2025, 2030)) / 5)
    assert "IND" not in table


def test_entity_names_do_not_confuse_aus_with_us_or_pvt_ltd_with_ltd():
    patterns = billing.patterns_from({
        "entity_currency": [
            {"pattern": "pvt ltd", "currency": "INR"},
            {"pattern": "aus", "currency": "AUD"},
            {"pattern": "pty", "currency": "AUD"},
            {"pattern": "india", "currency": "INR"},
            {"pattern": "uk", "currency": "GBP"},
            {"pattern": "us", "currency": "USD"},
            {"pattern": "ltd", "currency": "GBP"},
        ]})
    assert billing.currency_from_label("AUS Books", patterns) == "AUD"
    assert billing.currency_from_label("US Books", patterns) == "USD"
    assert billing.currency_from_label("Acme Pvt Ltd", patterns) == "INR"
    assert billing.currency_from_label("Acme Ltd", patterns) == "GBP"
    assert billing.currency_from_label("Northwind", patterns) is None


def test_two_currencies_split_and_a_third_does_not():
    slots = billing.two_slots({"USD": 30.0, "INR": 70.0}, "USD")
    assert slots["share1"] == pytest.approx(0.3) and slots["share2"] == pytest.approx(0.7)
    assert billing.two_slots({"USD": 40.0, "INR": 35.0, "AUD": 25.0}, "USD") is None
    assert billing.last_full_year(date(2024, 9, 30), "03-31", [2023, 2024, 2025]) == 2024


def test_ke_and_wacc_follow_the_sheet():
    # Rf 4.63%, ERP 5%, beta 0.8, D/E 0.2, tax 25%, CSRP 1%, size 0.5%,
    # shares 60/40, CRP 0 and 3%, inflation 2% and 4%, Kd add-on 1%.
    result = compute.chain(
        rf_pct=4.63, erp_pct=5, size=0.005, crp1=0.0, crp2=0.03,
        share1=0.6, share2=0.4, inf1_pct=2.0, inf2_pct=4.0, addon=0.01,
        csrp=0.01, beta_u=0.8, de=0.2, tax=0.25)
    assert result["relevered"] == pytest.approx(0.92)
    assert result["crp"] == pytest.approx(0.012)
    assert result["irp"] == pytest.approx(0.008)
    assert result["ke"] == pytest.approx(0.1273)
    assert result["kd"] == pytest.approx(0.03)
    assert result["kd_post"] == pytest.approx(0.0225)
    assert result["wacc"] == pytest.approx(0.0225 * (0.2 / 1.2) + 0.1273 * (1 / 1.2))


def test_suggested_csrp_is_not_written_and_a_filled_yield_is():
    state = DealState(deal=DealMeta(id="t", name="Northwind", valuation_date="2024-06-30"))
    state.wacc = {
        "rf": Val(value=4.63, unit="%", status="filled", set_by="wacc", reasoning="observed").model_dump(),
        "csrp": Val(value=0.01, unit="decimal", status="suggested", set_by="wacc", reasoning="suggestion").model_dump(),
    }
    writes = {(w.sheet, w.cell): w for w in model_writes(state)}
    assert writes[("Rf_US", "K16680")].value == 4.63
    assert ("Inputs_v2", "C113") not in writes


def test_shares_that_do_not_sum_are_refused():
    assert billing.shares_from_text("About 60% of billing is in the United States and 40% in India.") == {
        "USD": pytest.approx(0.6), "INR": pytest.approx(0.4)}
    assert not compute.shares_ok(0.6, 0.3)


def _deal():
    return DealState(deal=DealMeta(
        id="t", name="Northwind", target="Northwind Components", acquirer="Zenith Holdings",
        valuation_date="2024-06-30", currency="INR", base_unit="INR_mn", fiscal_year_end="03-31"))


def test_agent_reads_synthetic_yields_and_asks_for_the_open_inputs(tmp_path, monkeypatch):
    root = tmp_path / "market"
    rates_dir = root / "rates"
    rates_dir.mkdir(parents=True)
    (root / "manifest.json").write_text("{}", encoding="utf-8")
    (rates_dir / "DGS20_2024-06-30.csv").write_text(
        "observation_date,DGS20\n2024-06-28,4.63\n", encoding="utf-8")
    (rates_dir / "DGS1_2024-06-30.csv").write_text(
        "observation_date,DGS1\n2024-06-28,5.10\n", encoding="utf-8")
    monkeypatch.setenv("MARKET_PACK_DIR", str(root))
    monkeypatch.setattr("ppa.agents.wacc.agent.evaluate", lambda state, upload_dir=None: {})
    monkeypatch.setattr("ppa.agents.wacc.agent._erp_rows", lambda: [
        {"effective_from": "2024-01-01", "erp_pct": 5.0, "basis": "test row", "source": "config/market/erp.yaml"}])
    ctx = RunContext(deal_id="t", run_ts="t", run_dir=tmp_path, upload_dir=tmp_path, llm=None)
    result = WaccAgent().run(_deal(), ctx)
    assert result.updates["wacc"]["rf"]["value"] == 4.63
    assert result.updates["wacc"]["rf"]["status"] == "filled"
    assert result.updates["wacc"]["erp"]["value"] == 5.0
    assert result.updates["wacc"]["irp"].get("currency1") is None
    ids = {q.id for q in result.questions}
    assert "wacc:irp_file" in ids
    assert "wacc:irp_year" not in ids
    assert "wacc:size_premium" in ids
    assert "wacc:csrp" in ids
    csrp_q = next(q for q in result.questions if q.id == "wacc:csrp")
    assert csrp_q.options == ["0%", "0.25%", "0.5%", "0.75%", "1%"]
    assert not csrp_q.blocking
    csrp = result.updates["wacc"]["csrp"]
    assert csrp["value"] == 0.0 and csrp["status"] == "filled"
    assert csrp["sources"][0]["file"] == "default"
    assert result.updates["wacc"]["size_premium"]["value"] == 0.0
    assert result.updates["wacc"]["kd_addon"]["value"] == 0.0
    assert result.updates["wacc"]["policy"]["nwc_debt_weight"]["value"] == 0.0
    assert result.updates["wacc"]["policy"]["nwc_debt_weight"]["sources"][0]["quote"] == "India method"
    assert "wacc:kd_addon" in ids
    assert "wacc:policy" in ids
    assert all(not q.blocking for q in result.questions)
    state = _deal()
    state.wacc = result.updates["wacc"]
    cells = {(w.sheet, w.cell): w.value for w in model_writes(state)}
    assert cells[("Rf_US", "K16680")] == 4.63 and cells[("ERP", "D9")] == 5.0
    assert ("IRP", "DL189") not in cells
    assert cells[("Inputs_v2", "C113")] == 0.0
    assert cells[("Size Premium", "T11")] == 0.0
    assert cells[("WACC_US", "K5")] == 0.0
    assert cells[("Inputs_v2", "D67")] == 0.0


def test_csrp_suggestion_stays_on_the_grid_and_free_entry_is_kept(tmp_path, monkeypatch):
    from ppa.agents.wacc.schema import CsrpSuggestion
    from ppa.llm.provider import LLMResult, RawResult
    from ppa.market.pack import PackMissing

    monkeypatch.setattr("ppa.agents.wacc.agent.evaluate", lambda state, upload_dir=None: {})

    def _missing():
        raise PackMissing(tmp_path)

    monkeypatch.setattr("ppa.market.rates.open_pack", _missing)

    class _LLM:
        def __init__(self, suggested):
            self._data = CsrpSuggestion(suggested=suggested, factors=["history is short"], quotes=[])

        def complete(self, req):
            return LLMResult(data=self._data, raw=RawResult(text="{}"), attempts=1, total_cost_usd=0.0)

    ctx = RunContext(deal_id="t", run_ts="t", run_dir=tmp_path, upload_dir=tmp_path, llm=_LLM("0.02"))
    off = WaccAgent().run(_deal(), ctx)
    assert off.updates["wacc"]["csrp"]["value"] == 0.0
    assert off.updates["wacc"]["csrp"]["status"] == "filled"
    assert not any("suggestion" in note.lower() for note in off.notes)

    ctx.llm = _LLM("0.005")
    on = WaccAgent().run(_deal(), ctx)
    assert on.updates["wacc"]["csrp"]["value"] == 0.0
    assert on.updates["wacc"]["csrp"]["status"] == "filled"

    state = _deal()
    state.questions = [Question(
        id="wacc:csrp", agent="wacc", field_path="wacc.csrp",
        text="csrp", answer="1.5%", answered_by="user:analyst")]
    typed = WaccAgent().run(state, ctx)
    premium = typed.updates["wacc"]["csrp"]
    assert premium["value"] == pytest.approx(0.015)
    assert premium["status"] == "overridden"


def test_a_size_premium_answer_is_written_as_an_override(tmp_path, monkeypatch):
    from ppa.market.pack import PackMissing
    monkeypatch.setattr("ppa.agents.wacc.agent.evaluate", lambda state, upload_dir=None: {})

    def _missing():
        raise PackMissing(tmp_path)

    monkeypatch.setattr("ppa.market.rates.open_pack", _missing)
    state = _deal()
    state.questions = [Question(
        id="wacc:size_premium", agent="wacc", field_path="wacc.size_premium",
        text="size", answer="0.75%", answered_by="user:analyst")]
    ctx = RunContext(deal_id="t", run_ts="t", run_dir=tmp_path, upload_dir=tmp_path, llm=None)
    result = WaccAgent().run(state, ctx)
    premium = result.updates["wacc"]["size_premium"]
    assert premium["value"] == pytest.approx(0.0075)
    assert premium["status"] == "overridden"
    state.wacc = result.updates["wacc"]
    written = {(w.sheet, w.cell): w.value for w in model_writes(state)}
    assert written[("Size Premium", "T11")] == pytest.approx(0.0075)


def test_readback_matches_python_on_the_template(tmp_path):
    from ppa.agents.wacc.readback import evaluate
    state = _deal()
    def filled(value, unit):
        return Val(value=value, unit=unit, status="filled", set_by="wacc", reasoning="test").model_dump()
    state.wacc = {
        "rf": filled(4, "%"),
        "erp": filled(5, "%"),
        "size_premium": filled(0.01, "decimal"),
        "crp": {"currency1": filled(0, "decimal"), "currency2": filled(0, "decimal")},
        "irp": {"currency1": filled(2, "%"), "currency2": filled(2, "%")},
        "billing": {"shares": {"currency1": filled(1, "decimal"), "currency2": filled(0, "decimal")}},
        "kd_addon": filled(0, "decimal"),
    }
    readback = evaluate(state, tmp_path)
    result = compute.chain(
        rf_pct=4, erp_pct=5, size=0.01, crp1=0, crp2=0, share1=1, share2=0,
        inf1_pct=2, inf2_pct=2, addon=0, csrp=0, beta_u=0, de=0, tax=0)
    assert readback["WACC_US!C29"] == pytest.approx(result["wacc"], abs=1e-9)
    assert readback["WACC_US!C22"] == pytest.approx(result["ke"], abs=1e-9)
    assert readback["WACC_US!L28"] == pytest.approx(result["growth"], abs=1e-9)
    checks = compute.compare_readback(state, readback)
    link = next(c for c in checks if c["id"] == "wacc:template_link")
    assert link["status"] == "pass"


def test_damodaran_implied_premium_is_written_when_kroll_is_empty(tmp_path, monkeypatch):
    monkeypatch.setattr("ppa.agents.wacc.agent.evaluate", lambda state, upload_dir=None: {})
    monkeypatch.setattr("ppa.agents.wacc.agent._erp_rows", lambda: [])
    rates_dir = tmp_path / "rates"
    rates_dir.mkdir()
    book = Workbook()
    ws = book.active
    ws["A1"] = "Year"
    ws["B1"] = "Implied Premium"
    ws["A2"] = 2023
    ws["B2"] = "4.50%"
    book.save(rates_dir / "damodaran_histimpl_20240101.xlsx")
    monkeypatch.setattr("ppa.market.rates.open_pack", lambda: tmp_path)
    result = WaccAgent().run(
        _deal(), RunContext(deal_id="t", run_ts="t", run_dir=tmp_path, upload_dir=tmp_path, llm=None))
    erp = result.updates["wacc"]["erp"]
    assert erp["value"] == pytest.approx(4.5)
    assert erp["status"] == "filled"
    assert erp["sources"][0]["file"].startswith("damodaran_histimpl_")
    assert "wacc:erp" in {q.id for q in result.questions}
    assert not next(q for q in result.questions if q.id == "wacc:erp").blocking


def test_a_typed_billing_split_and_a_split_by_product():
    from types import SimpleNamespace as Row

    from ppa.agents.wacc import billing
    assert billing.shares_from_answer("INR 80%, USD 20%") == {"INR": 0.8, "USD": 0.2}
    assert billing.shares_from_answer("all INR") == billing.shares_from_answer("INR 100") == {"INR": 1.0}
    assert billing.shares_from_answer("INR 80%") is None
    rows = [Row(name="Alpha Ltd", sheet="Widgets", attrs={}, values={2026: 10.0}),
            Row(name="Beta", sheet="Gears", attrs={}, values={2026: 90.0})]
    totals = billing.totals_from_rows(rows, 2026, [("ltd", "GBP")])
    assert totals["unmapped_amount"] > sum(totals["by_currency"].values())       # products are not currencies


def test_the_imf_layout_of_one_row_per_year_and_the_edition_for_a_date(tmp_path):
    from datetime import date

    from ppa.market import rates
    path = tmp_path / "imf_weo_2025oct.csv"
    path.write_text("COUNTRY,INDICATOR,TIME_PERIOD,OBS_VALUE\nIND,PCPIPCH,2026,4.0\nIND,NGDP,2026,9\nUSA,PCPIPCH,2026,2.4\n")
    assert rates.parse_imf_weo(path) == {"IND": {2026: 4.0}, "USA": {2026: 2.4}}
    assert [rates.weo_edition(date(*d)) for d in ((2026, 3, 31), (2026, 5, 1), (2026, 11, 1))] == [
        (2025, "oct"), (2026, "apr"), (2026, "oct")]
