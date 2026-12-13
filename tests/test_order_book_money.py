"""Thousands conversion, the 150% revenue check, customer-name matching, and the stub split."""
from datetime import date

from ppa.agents.customer_contracts.allocate import apply_fraction, split_table
from ppa.agents.customer_contracts.match import canonical_names, match_customer
from ppa.agents.customer_contracts.money import (
    sniff_currency, stated_rate, stub_benchmark, to_base, to_thousands, within_revenue,
)
from ppa.agents.customer_contracts.periods import stub_window
from ppa.agents.customer_contracts.read_table import read_grid

FYE = "03-31"
STUB = stub_window(date(2025, 9, 30), FYE)


def test_millions_become_thousands():
    assert to_thousands(5.8, "INR_mn") == 5800
    assert to_base(58, "INR_lakh", "INR_mn", 1) == 5.8
    assert to_thousands(to_base(58, "INR_lakh", "INR_mn", 1), "INR_mn") == 5800


def test_a_stated_dollar_rate_and_the_revenue_ceiling():
    rate, quote = stated_rate(["Figures in USD. 1 USD = 83.50 INR."], "USD", "INR")
    assert rate == 83.5 and "83.50" in quote
    assert sniff_currency(["USD '000"]) == "USD"
    assert sniff_currency(["Rs. in lakhs"]) == "INR"
    bench = stub_benchmark(100.0, STUB, FYE)
    assert bench == 100.0 * 183 / 365
    assert within_revenue(bench, bench) is True
    assert within_revenue(bench * 1.5 + 1, bench) is False


def test_names_match_after_merges_and_a_close_spelling_does_too():
    names = canonical_names({"customers": [
        {"name": "Acme Components Pvt Ltd", "merge_into": None},
        {"name": "Acme Components Limited", "merge_into": "Acme Components Pvt Ltd"},
        {"name": "Northwind Systems", "merge_into": None},
    ]})
    assert names == ["Acme Components Pvt Ltd", "Northwind Systems"]
    assert match_customer("Acme Components Limited", names)[0] == "Acme Components Pvt Ltd"
    matched, score = match_customer("Northwind Systms", names)
    assert matched == "Northwind Systems" and score >= 90
    assert match_customer("Zenith Holdings", names)[0] is None


def test_a_straddling_year_and_a_later_year():
    grid = [
        ["Customer", "FY26", "FY27"],
        ["Acme Components", 365, 50],
    ]
    split = split_table(read_grid(grid, "book.xlsx", "Book", FYE), STUB)
    assert split.undated_source == 0
    assert split.source_sum("stub") == 183
    assert split.source_sum("beyond") == 50
    assert split.source_sum("before") == 182
    assert split.assumptions


def test_undated_amount_waits_and_then_takes_the_consultants_share():
    grid = [
        ["Customer", "Start", "End", "Unexecuted"],
        ["Acme Components", date(2025, 10, 1), date(2026, 3, 31), 40],
        ["Northwind", None, None, 10],
    ]
    table = read_grid(grid, "book.xlsx", "Book", FYE)
    split = split_table(table, STUB)
    assert split.source_sum("stub") == 40
    assert split.undated_source == 10
    taken = apply_fraction(split, 0.4)
    assert taken.undated_source == 0
    assert taken.source_sum("stub") == 44
    assert taken.source_sum("beyond") == 6


def test_a_contract_that_ends_before_the_valuation_date_is_flagged():
    grid = [
        ["Customer", "End", "FY26"],
        ["Acme Components", date(2025, 1, 31), 10],
    ]
    split = split_table(read_grid(grid, "book.xlsx", "Book", FYE), STUB)
    assert split.pieces[0].flags == ["ends before the valuation date"]
    assert split.source_sum("stub") == 10 * 183 / 365
