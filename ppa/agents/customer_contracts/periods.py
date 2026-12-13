"""Stub window and how an order-book amount falls inside it.

The stub runs from the valuation date through the next fiscal year-end. Both days count.
A column that sits only partly in that window is split by the share of its days inside it.
The template's own day count (next year-end minus the start date) is used for discounting
on the customer-contracts sheet; this split does not write that cell.
"""
from __future__ import annotations

import calendar
import re
from dataclasses import dataclass
from datetime import date, datetime, timedelta

_MONTHS = {m: i for i, m in enumerate(
    ["jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"], 1)}
_MONTH = r"(jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)[a-z]*"
_STUB_WORD = re.compile(r"\b(stub|balance\s+stub|till\s+fye|to\s+fye|balance\s+period)\b", re.I)


@dataclass(frozen=True)
class DateSpan:
    start: date
    end: date


@dataclass(frozen=True)
class Allocation:
    stub: float
    beyond: float
    before: float
    kind: str                       # inside | straddle | beyond | before | undated
    assumption: str | None = None


def span_days(span: DateSpan) -> int:
    """Days in the span, counting the first day and the last."""
    return (span.end - span.start).days + 1


def next_fiscal_year_end(valuation: date, mmdd: str) -> date | None:
    """First fiscal year-end strictly after the valuation date. `mmdd` is MM-DD. No default.

    Same rule as `ppa.excel.model.next_fiscal_year_end`. Kept here so period tests do not
    load the model template.
    """
    try:
        month, day = (int(p) for p in mmdd.split("-"))
        candidate = date(valuation.year, month, day)
    except (ValueError, AttributeError):
        return None
    if candidate <= valuation:
        try:
            candidate = date(valuation.year + 1, month, day)
        except ValueError:
            return None
    return candidate


def stub_window(valuation: date, mmdd: str) -> DateSpan | None:
    end = next_fiscal_year_end(valuation, mmdd)
    if end is None or end < valuation:
        return None
    return DateSpan(valuation, end)


def fiscal_year_span(end_year: int, mmdd: str) -> DateSpan | None:
    """The fiscal year that ends on `mmdd` of `end_year`."""
    try:
        month, day = (int(p) for p in mmdd.split("-"))
        end = date(end_year, month, day)
        prev = date(end_year - 1, month, day)
    except (ValueError, AttributeError):
        return None
    return DateSpan(prev + timedelta(days=1), end)


def _year(y: int) -> int:
    if y >= 100:
        return y
    return 2000 + y if y < 70 else 1900 + y


def _fye_parts(mmdd: str) -> tuple[int, int] | None:
    try:
        month, day = (int(p) for p in mmdd.split("-"))
        date(2024, month, day) if not (month == 2 and day == 29) else date(2024, 2, 29)
    except (ValueError, AttributeError):
        return None
    return month, day


def _add_months(d: date, months: int) -> date:
    m0 = d.month - 1 + months
    year = d.year + m0 // 12
    month = m0 % 12 + 1
    day = min(d.day, calendar.monthrange(year, month)[1])
    return date(year, month, day)


def _slice_fiscal(end_year: int, mmdd: str, index: int, width: int) -> DateSpan | None:
    """`index` is 1-based. `width` is 3 for a quarter and 6 for a half."""
    fy = fiscal_year_span(end_year, mmdd)
    if fy is None or index < 1:
        return None
    start = _add_months(fy.start, (index - 1) * width)
    end = _add_months(start, width) - timedelta(days=1)
    if start > fy.end:
        return None
    if end > fy.end:
        end = fy.end
    return DateSpan(start, end)


def _month_span(year: int, month: int) -> DateSpan:
    last = calendar.monthrange(year, month)[1]
    return DateSpan(date(year, month, 1), date(year, month, last))


def parse_header_period(value, mmdd: str) -> tuple[DateSpan | None, str]:
    """A column header → (span, kind). kind is `span`, `stub` or `none`.

    Month, quarter and year labels use the deal's fiscal year-end. A bare year, or FY26,
    is the fiscal year that ends in that year. A month name is that month, not the year.
    """
    if isinstance(value, datetime):
        value = value.date()
    if isinstance(value, date):
        parts = _fye_parts(mmdd)
        if parts and value.month == parts[0] and value.day == parts[1]:
            return fiscal_year_span(value.year, mmdd), "span"
        return _month_span(value.year, value.month), "span"
    if not isinstance(value, str):
        return None, "none"
    text = value.strip()
    if not text or len(text) > 80:
        return None, "none"
    if _STUB_WORD.search(text):
        return None, "stub"
    low = text.lower().replace("’", "'")

    range_m = re.search(
        rf"{_MONTH}\s*[-/' ]*\s*(\d{{2,4}})\s*(?:to|-|–|—)\s*{_MONTH}\s*[-/' ]*\s*(\d{{2,4}})", low)
    if range_m:
        y1, y2 = _year(int(range_m.group(2))), _year(int(range_m.group(4)))
        start = _month_span(y1, _MONTHS[range_m.group(1)[:3]]).start
        end = _month_span(y2, _MONTHS[range_m.group(3)[:3]]).end
        if end >= start:
            return DateSpan(start, end), "span"

    q_fy = re.search(r"\bfy\s*'?(\d{2,4})\s*[- ]*q([1-4])\b", low)
    if q_fy:
        span = _slice_fiscal(_year(int(q_fy.group(1))), mmdd, int(q_fy.group(2)), 3)
        return (span, "span") if span else (None, "none")
    q_first = re.search(r"\b(?:q([1-4])|([1-4])\s*q)\s*[- ]*(?:fy\s*'?)?(\d{2,4})\b", low)
    if q_first and q_first.group(3):
        quarter = int(q_first.group(1) or q_first.group(2))
        span = _slice_fiscal(_year(int(q_first.group(3))), mmdd, quarter, 3)
        return (span, "span") if span else (None, "none")

    h = re.search(r"\bh([12])\s*[- ]*(?:fy\s*'?)?(\d{2,4})\b", low)
    if h:
        span = _slice_fiscal(_year(int(h.group(2))), mmdd, int(h.group(1)), 6)
        return (span, "span") if span else (None, "none")

    dated = re.search(rf"\b(\d{{1,2}})\s+{_MONTH}\s+(\d{{4}})\b", low)
    if dated:
        year, month, day = int(dated.group(3)), _MONTHS[dated.group(2)[:3]], int(dated.group(1))
        parts = _fye_parts(mmdd)
        if parts and month == parts[0] and day == parts[1]:
            span = fiscal_year_span(year, mmdd)
            return (span, "span") if span else (None, "none")
        if 1 <= day <= calendar.monthrange(year, month)[1]:
            return _month_span(year, month), "span"

    mon = re.search(rf"\b{_MONTH}\s*[-/' ]*\s*(\d{{2,4}})\b", low)
    if mon:
        return _month_span(_year(int(mon.group(2))), _MONTHS[mon.group(1)[:3]]), "span"

    fy = re.search(r"\bfy\s*'?(\d{4}|\d{2})\b", low)
    if fy:
        span = fiscal_year_span(_year(int(fy.group(1))), mmdd)
        return (span, "span") if span else (None, "none")
    pair = re.search(r"\b(\d{4})\s*[-/]\s*(\d{2,4})\b", low)
    if pair:
        end_year = _year(int(pair.group(2)))
        if end_year < 100:
            end_year = (int(pair.group(1)) // 100) * 100 + end_year
        if end_year == int(pair.group(1)) + 1 or end_year == int(pair.group(1)) % 100 + (int(pair.group(1)) // 100) * 100:
            span = fiscal_year_span(end_year if end_year > 1900 else _year(end_year), mmdd)
            return (span, "span") if span else (None, "none")
    bare = re.fullmatch(r"(?:cy\s*)?(\d{4})", low.strip())
    if bare:
        span = fiscal_year_span(int(bare.group(1)), mmdd)
        return (span, "span") if span else (None, "none")
    return None, "none"


def allocate(amount: float, span: DateSpan | None, stub: DateSpan, *, header_is_stub: bool = False) -> Allocation:
    """Split `amount` into the part inside the stub, the part after it, and the part before it."""
    if header_is_stub:
        return Allocation(amount, 0.0, 0.0, "inside", "The column header names the stub period.")
    if span is None:
        return Allocation(0.0, 0.0, 0.0, "undated", None)
    if span.end < span.start:
        return Allocation(0.0, 0.0, 0.0, "undated", None)
    total = span_days(span)
    if total <= 0:
        return Allocation(0.0, 0.0, 0.0, "undated", None)

    def _overlap(a: DateSpan, b: DateSpan) -> int:
        start, end = max(a.start, b.start), min(a.end, b.end)
        return (end - start).days + 1 if end >= start else 0

    inside = _overlap(span, stub)
    before = _overlap(span, DateSpan(span.start, stub.start - timedelta(days=1))) if span.start < stub.start else 0
    beyond = _overlap(span, DateSpan(stub.end + timedelta(days=1), span.end)) if span.end > stub.end else 0
    # Days that match none of the three (should not happen) stay out of the stub.
    if inside == total:
        kind = "inside"
        assumption = None
    elif inside == 0 and beyond == total:
        kind = "beyond"
        assumption = None
    elif inside == 0 and before == total:
        kind = "before"
        assumption = None
    else:
        kind = "straddle"
        assumption = (f"{span.start.isoformat()} to {span.end.isoformat()} straddles the stub "
                      f"({stub.start.isoformat()} to {stub.end.isoformat()}): "
                      f"{inside} of {total} days fall in the stub.")
    return Allocation(amount * inside / total, amount * beyond / total, amount * before / total,
                      kind, assumption)
