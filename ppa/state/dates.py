"""Valuation date resolution shared by agents and workbook writers."""
from __future__ import annotations
from datetime import date, datetime
import re


def effective_valuation_date(state) -> tuple[str | None, bool]:
    """Return (ISO date, provisional), preferring the explicit deal date."""
    deal = getattr(state, "deal", None)
    if deal is None:
        return None, False
    value = _real_date(getattr(deal, "valuation_date", None))
    if value:
        return value, False
    closing = getattr(getattr(state, "consideration", None), "closing_date", None)
    value = _real_date(getattr(closing, "value", None))
    if value:
        return value, True
    fye = getattr(deal, "fiscal_year_end", None) or "03-31"
    try:
        month, day = map(int, fye.split("-"))
        date(2000, month, day)
    except (AttributeError, TypeError, ValueError):
        month, day = 3, 31
    years = []
    financials = getattr(state, "financials", None)
    for period in getattr(financials, "periods_actual", None) or []:
        match = re.fullmatch(r"FY(\d{2}|\d{4})A", str(period).strip(), re.I)
        if match:
            year = int(match.group(1))
            year = year + 2000 if year < 100 else year
            if 1990 < year < 2100:
                try:
                    years.append(date(year, month, day))
                except ValueError:
                    pass
    return (max(years).isoformat(), True) if years else (None, False)


def _real_date(value) -> str | None:
    if not isinstance(value, str):
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00")).date().isoformat()
    except ValueError:
        try:
            return date.fromisoformat(value).isoformat()
        except ValueError:
            return None
