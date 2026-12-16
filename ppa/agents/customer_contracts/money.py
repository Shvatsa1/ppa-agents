"""Units and the order-book total in thousands of the deal currency.

B32 is thousands. 5.8 in the deal's millions is written as 5,800. A caption that states the
unit is used as written. With no caption, the printed figures are taken as the deal's base
unit when that stays within 150% of last year's revenue for the same fraction of the year.
A unit that would go past 150% is not used.
"""
from __future__ import annotations

import re

from ppa.agents.customer_contracts.periods import DateSpan, fiscal_year_span, span_days
from ppa.intake.units import FACTORS, convert

_CCY = {"INR": "INR", "RS": "INR", "RUPEE": "INR", "RUPEES": "INR", "USD": "USD", "US$": "USD", "$": "USD"}


def to_thousands(amount_base: float, base_unit: str) -> float:
    """Base-unit amount → thousands of the deal currency. INR 5.8 million → 5,800."""
    if base_unit not in FACTORS:
        raise ValueError(f"no factor for {base_unit}")
    return amount_base * FACTORS[base_unit] / 1000.0


def stub_benchmark(last_actual_base: float | None, stub: DateSpan, fye: str) -> float | None:
    """Last actual revenue × stub length / a full fiscal year. None when revenue is missing."""
    if not last_actual_base or last_actual_base <= 0:
        return None
    year = fiscal_year_span(stub.end.year, fye)
    if year is None or span_days(year) <= 0:
        return None
    return last_actual_base * span_days(stub) / span_days(year)


def sniff_currency(texts: list[str]) -> str | None:
    blob = " ".join(texts).lower()
    usd = bool(re.search(r"\busd\b|us\$|\$", blob))
    inr = bool(re.search(r"\binr\b|\brupees?\b|₹|\brs\.?", blob))
    if usd and not inr:
        return "USD"
    if inr and not usd:
        return "INR"
    return None


def currency_of(unit: str | None) -> str | None:
    if not unit:
        return None
    head = unit.split("_", 1)[0]
    return head if head in FACTORS else None


def within_revenue(stub_base: float, benchmark: float) -> bool:
    """True when the stub is at most 150% of revenue for the same fraction of the year."""
    return stub_base <= 1.5 * benchmark + 1e-9


def stated_rate(texts: list[str], source: str, deal: str) -> tuple[float, str] | None:
    """A rate written in the sheet, as deal-currency per 1 source currency, and the words it came from."""
    if source == deal:
        return 1.0, ""
    blob = "\n".join(texts)
    deal_word = r"(?:INR|Rs\.?|₹|USD|US\$|\$)"
    pattern = re.compile(
        rf"1\s*{re.escape(source)}\s*=\s*(?:{deal_word})?\s*([\d,]+(?:\.\d+)?)\s*(?:{deal_word})?",
        re.I)
    found = pattern.search(blob)
    if not found:
        return None
    rate = float(found.group(1).replace(",", ""))
    if rate <= 0:
        return None
    return rate, found.group(0)


def to_base(amount: float, unit: str, base_unit: str, fx: float) -> float:
    """Source-unit amount → deal base unit. `fx` is deal currency per 1 source currency."""
    src = currency_of(unit)
    dst = currency_of(base_unit)
    if src is None or dst is None:
        raise ValueError(f"cannot convert {unit} to {base_unit}")
    if src == dst:
        if fx != 1:
            raise ValueError("an exchange rate is only used when the currencies differ")
        return convert(amount, unit, base_unit)
    absolute = amount * FACTORS[unit]
    return absolute * fx / FACTORS[base_unit]


def parse_rate_answer(answer: str) -> float | None:
    text = (answer or "").strip().replace(",", "")
    found = re.search(r"\d+(?:\.\d+)?", text)
    if not found:
        return None
    rate = float(found.group(0))
    return rate if rate > 0 else None
