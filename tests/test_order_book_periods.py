"""Stub window and day-count split for the order book. No workbook and no client files."""
from datetime import date

import pytest

from ppa.agents.customer_contracts.periods import (
    allocate, fiscal_year_span, parse_header_period, span_days, stub_window,
)


FYE = "03-31"
VALUATION = date(2025, 9, 30)


def _stub():
    return stub_window(VALUATION, FYE)


def test_stub_runs_from_the_valuation_date_through_the_next_year_end():
    stub = _stub()
    assert stub.start == date(2025, 9, 30)
    assert stub.end == date(2026, 3, 31)
    assert span_days(stub) == 183


def test_a_year_end_that_is_the_valuation_date_moves_forward_a_year():
    stub = stub_window(date(2026, 3, 31), FYE)
    assert stub.end == date(2027, 3, 31)


def test_an_impossible_year_end_has_no_stub():
    assert stub_window(date(2025, 9, 30), "02-31") is None
    assert stub_window(date(2025, 9, 30), "") is None


def test_month_inside_the_stub_is_taken_in_full():
    span, kind = parse_header_period("Oct-25", FYE)
    assert kind == "span"
    assert span.start == date(2025, 10, 1) and span.end == date(2025, 10, 31)
    alloc = allocate(1000, span, _stub())
    assert alloc.kind == "inside"
    assert alloc.stub == 1000 and alloc.beyond == 0 and alloc.before == 0
    assert alloc.assumption is None


def test_a_month_name_is_that_month_not_the_fiscal_year():
    span, kind = parse_header_period("Mar-26", FYE)
    assert kind == "span"
    assert span.start == date(2026, 3, 1) and span.end == date(2026, 3, 31)


def test_fiscal_year_that_straddles_the_stub_is_split_by_days():
    span, kind = parse_header_period("FY26", FYE)
    assert kind == "span"
    assert span == fiscal_year_span(2026, FYE)
    assert span_days(span) == 365
    alloc = allocate(365, span, _stub())
    assert alloc.kind == "straddle"
    assert alloc.stub == pytest.approx(183)
    assert alloc.beyond == pytest.approx(0)
    assert alloc.before == pytest.approx(182)
    assert "183 of 365 days" in alloc.assumption


def test_quarter_follows_the_fiscal_year_end():
    q1, _ = parse_header_period("Q1 FY26", FYE)
    assert q1.start == date(2025, 4, 1) and q1.end == date(2025, 6, 30)
    q1_dec, _ = parse_header_period("Q1 FY26", "12-31")
    assert q1_dec.start == date(2026, 1, 1) and q1_dec.end == date(2026, 3, 31)
    q4, _ = parse_header_period("FY26 Q4", FYE)
    assert q4.start == date(2026, 1, 1) and q4.end == date(2026, 3, 31)


def test_column_after_the_stub_is_reported_and_not_in_the_stub():
    span, _ = parse_header_period("FY27", FYE)
    assert span.start == date(2026, 4, 1)
    alloc = allocate(50, span, _stub())
    assert alloc.kind == "beyond"
    assert alloc.stub == 0 and alloc.beyond == 50


def test_column_before_the_valuation_date_is_not_in_the_stub():
    span, _ = parse_header_period("FY25", FYE)
    alloc = allocate(20, span, _stub())
    assert alloc.kind == "before"
    assert alloc.stub == 0 and alloc.before == 20


def test_a_header_that_names_the_stub_is_all_inside():
    span, kind = parse_header_period("Stub", FYE)
    assert span is None and kind == "stub"
    alloc = allocate(80, None, _stub(), header_is_stub=True)
    assert alloc.kind == "inside" and alloc.stub == 80


def test_a_header_with_no_period_is_undated():
    span, kind = parse_header_period("Unexecuted", FYE)
    assert span is None and kind == "none"
    alloc = allocate(10, None, _stub())
    assert alloc.kind == "undated" and alloc.stub == 0


def test_a_written_range_and_a_year_pair():
    span, kind = parse_header_period("Apr 2025 - Sep 2025", FYE)
    assert kind == "span"
    assert span.start == date(2025, 4, 1) and span.end == date(2025, 9, 30)
    pair, _ = parse_header_period("2025-26", FYE)
    assert pair == fiscal_year_span(2026, FYE)


def test_half_year_and_a_date_on_the_year_end():
    half, _ = parse_header_period("H2 FY26", FYE)
    assert half.start == date(2025, 10, 1) and half.end == date(2026, 3, 31)
    year, _ = parse_header_period("31 Mar 2026", FYE)
    assert year == fiscal_year_span(2026, FYE)
    month, _ = parse_header_period(date(2025, 10, 15), FYE)
    assert month.start == date(2025, 10, 1) and month.end == date(2025, 10, 31)
