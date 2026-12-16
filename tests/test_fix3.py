"""Year-end from statement headings, plan-year balance gaps, the target in its own peer list, Damodaran's headline ERP."""
from datetime import date

from openpyxl import Workbook

from ppa.agents.comparables.compute import apply_filters, mark_target, settings_from
from ppa.agents.data_entry.agent import _is_plan_period
from ppa.market import rates
from ppa.orchestrator.fye import year_ends_in_text


def test_year_end_from_statement_headings():
    assert year_ends_in_text("Statement of Profit and Loss for the year ended 31st March, 2025") == ["03-31"]
    assert year_ends_in_text("Year Ended March 31, 2025   Year Ended March 31, 2024") == ["03-31"]
    assert year_ends_in_text("FOR THE YEAR ENDED 31.03.2024") == ["03-31"]
    assert year_ends_in_text("for the period ended 30 June 2024") == ["06-30"]


def test_opening_balance_dates_are_not_year_ends():
    assert year_ends_in_text("Balance as at April 01, 2024") == []
    assert year_ends_in_text("FY25 FY26E FY27E") == []


def test_plan_periods():
    assert all(_is_plan_period(p) for p in ("FY26E", "FY27B", "FY28P", "FY29F"))
    assert not any(_is_plan_period(p) for p in ("FY25A", "2025-03-31", None, ""))


def test_target_is_excluded_from_its_own_peers():
    settings = settings_from(None, [])
    peers = [
        {"symbol": "ACMECOMP", "name": "Acme Components Limited", "similarity": 5, "levered": 1.0, "de": 0.1, "unlevered": 0.9},
        {"symbol": "ACMEHOLD", "name": "Acme Holdings Ltd", "similarity": 4, "levered": 0.9, "de": 0.1, "unlevered": 0.8},
    ]
    mark_target(peers, ["", "Acme Components"])
    apply_filters(peers, settings)
    assert peers[0]["status"] == "excluded" and peers[0]["exclusion_reason"] == "the target itself"
    assert not peers[1].get("is_target")


def test_target_given_by_a_short_name():
    one = [{"symbol": "ZEDTECH", "name": "Zedar Technologies Limited"}, {"symbol": "OTHR", "name": "Other Limited"}]
    mark_target(one, ["Zedar", "Deal 1"])
    assert one[0].get("is_target") and not one[1].get("is_target")
    group = [{"symbol": "A", "name": "Zedar Steel Limited"}, {"symbol": "B", "name": "Zedar Power Limited"}]
    mark_target(group, ["Zedar"])
    assert not any(p.get("is_target") for p in group)      # two could match: neither is taken for the target


def test_implied_erp_prefers_fcfe_over_ddm(tmp_path):
    wb = Workbook()
    ws = wb.active
    ws.append(["Year", "Earnings Yield", "Implied Premium (DDM)", "Implied ERP (FCFE)",
               "Implied Premium (FCFE with sustainable Payout)"])
    ws.append([2023, 0.046, 0.0197, 0.046, 0.0457])
    ws.append([2024, 0.041, 0.0176, 0.0433, 0.04])
    path = tmp_path / "damodaran_histimpl_test.xlsx"
    wb.save(path)
    assert rates.parse_implied_erp(path, date(2025, 3, 31)) == ("2024", 4.33)
