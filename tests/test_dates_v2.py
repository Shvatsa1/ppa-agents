from datetime import date
from types import SimpleNamespace

from ppa.agents.registry import all_agents
from ppa.excel.model import header_writes
from ppa.intake.periods import parse_period
from ppa.intake.tables import extract_grid
from ppa.orchestrator.graph import stages
from ppa.state.dates import effective_valuation_date
from ppa.state.models import DealMeta, DealState, Financials, Val


def _state(**deal):
    return DealState(deal=DealMeta(id="date-test", name="Test", **deal), files=[], financials=Financials())


def test_effective_date_order_and_fiscal_year_end():
    state = _state(valuation_date="2024-12-20", fiscal_year_end="06-30")
    state.consideration.closing_date = Val(value="2025-01-01", set_by="spa_reader")
    state.financials.periods_actual = ["FY24A", "FY25A"]
    assert effective_valuation_date(state) == ("2024-12-20", False)
    state.deal.valuation_date = None
    assert effective_valuation_date(state) == ("2025-01-01", True)
    state.consideration.closing_date = None
    assert effective_valuation_date(state) == ("2025-06-30", True)


def test_missing_date_and_year_end_default():
    state = _state()
    assert effective_valuation_date(state) == (None, False)
    state.financials.periods_actual = ["FY2024A", "FY25A"]
    assert effective_valuation_date(state) == ("2025-03-31", True)


def test_provisional_date_is_workbook_date_without_changing_deal():
    state = _state(fiscal_year_end="03-31")
    state.financials.periods_actual = ["FY25A"]
    writes = {w.cell: w for w in header_writes(state)}
    assert writes["C23"].value == 45747
    assert writes["C23"].number_format == '"Not given: using "dd-mmm-yyyy'
    assert writes["C24"].value > writes["C23"].value
    assert state.deal.valuation_date is None


def test_interim_dates_stay_separate_and_only_fiscal_year_end_is_promoted():
    table = extract_grid(
        [["Particulars", date(2025, 9, 30), date(2025, 3, 31)],
         ["Revenue", 90, 120], ["Costs", 40, 50], ["Profit", 50, 70]],
        "sample.xlsx", "P&L", None, lambda row, col: f"{chr(65 + col)}{row + 1}")
    assert table is not None
    assert table.interim == {"I:2025-09-30": "2025-09-30"}
    state = _state(fiscal_year_end="03-31")
    notes = []
    from ppa.agents.data_entry.agent import DataEntryAgent
    DataEntryAgent._at_year_end([table], state.deal, notes)
    assert "FY25A" in table.periods and "I:2025-09-30" in table.periods
    assert table.rows[0].values == {"I:2025-09-30": 90.0, "FY25A": 120.0}
    assert parse_period("I:2025-09-30") is None


def test_other_fiscal_year_ends_promote_only_matching_dates():
    table = extract_grid(
        [["Particulars", date(2025, 6, 30), date(2025, 3, 31)],
         ["Revenue", 90, 120], ["Costs", 40, 50], ["Profit", 50, 70]],
        "sample.xlsx", "P&L", None, lambda row, col: f"{chr(65 + col)}{row + 1}")
    assert table is not None
    state = _state(fiscal_year_end="06-30")
    from ppa.agents.data_entry.agent import DataEntryAgent
    DataEntryAgent._at_year_end([table], state.deal, [])
    assert table.rows[0].values == {"FY25A": 90.0, "I:2025-03-31": 120.0}
    assert table.interim == {"I:2025-03-31": "2025-03-31"}


def test_partial_period_headers_are_kept_as_interim_even_on_year_end():
    table = extract_grid(
        [["Particulars", "Six months ended 31 March 2025", "Six months ended 30 September 2025"],
         ["Revenue", 90, 120], ["Costs", 40, 50], ["Profit", 50, 70]],
        "sample.xlsx", "P&L", None, lambda row, col: f"{chr(65 + col)}{row + 1}")
    assert table is not None
    assert table.interim == {"I:2025-03-31": "2025-03-31", "I:2025-09-30": "2025-09-30"}
    state = _state(fiscal_year_end="03-31")
    from ppa.agents.data_entry.agent import DataEntryAgent
    DataEntryAgent._at_year_end([table], state.deal, [])
    assert table.rows[0].values == {"I:2025-03-31": 90.0, "I:2025-09-30": 120.0}
    assert table.interim_partial == ["I:2025-03-31", "I:2025-09-30"]


def test_explicit_year_ended_heading_remains_annual():
    table = extract_grid(
        [["", "Year ended", "Year ended"],
         ["Particulars", date(2025, 9, 30), date(2024, 9, 30)],
         ["Revenue", 90, 120], ["Costs", 40, 50], ["Profit", 50, 70]],
        "sample.xlsx", "P&L", None, lambda row, col: f"{chr(65 + col)}{row + 1}")
    assert table is not None
    assert set(table.periods) == {"FY25A", "FY24A"}
    state = _state(fiscal_year_end="03-31")
    from ppa.agents.data_entry.agent import DataEntryAgent
    DataEntryAgent._at_year_end([table], state.deal, [])
    assert not table.interim
    assert {p for p in table.rows[0].values if p.startswith("FY")} == {"FY25A", "FY24A"}


def test_date_dependent_agents_wait_for_data_entry_without_cycle():
    agents = all_agents()
    assert all("deal.valuation_date" not in a.required for a in agents)
    st = stages(agents)
    assert st["data_entry"] == st["spa_reader"] == 1
    for name in ("comparables", "wacc", "dcf", "customer_contracts", "contributory_assets", "customer_relationships"):
        assert st[name] > st["data_entry"]
