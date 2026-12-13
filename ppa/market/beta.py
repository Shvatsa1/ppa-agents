"""Weekly betas and Hamada unlevering.

`weekly_beta` is pure: it does not open the market pack. A date present in the stock
series with a missing value (NaN) is a masked day, and any masked day drops that
stock's week. Dates that are simply absent are non-trading days. The index series
is not dropped for masked days.

A week ends on Friday. The week's close is the last trading day on or before that
Friday, and not before the previous Friday. Returns are simple returns on adjacent
Fridays where both the stock and the index have a close.
"""
from __future__ import annotations

import math
from dataclasses import asdict, dataclass
from datetime import date, datetime, timedelta

import pandas as pd

WEEKS_PER_YEAR = 52
MIN_WEEK_FRACTION = 0.90
BLUME_WEIGHT = 0.67
BLUME_FLOOR = 0.33


@dataclass
class BetaResult:
    raw: float | None
    blume: float | None
    r2: float | None
    se: float | None
    weeks: int
    first_week: str | None
    last_week: str | None
    zero_share: float | None
    insufficient: bool

    def as_dict(self) -> dict:
        return asdict(self)


def blume(raw: float) -> float:
    """Blume adjustment: 0.67 × raw beta + 0.33."""
    return BLUME_WEIGHT * float(raw) + BLUME_FLOOR


def unlever(beta_l: float, de: float, tax: float) -> float | None:
    """Hamada: beta_u = beta_l / (1 + (1 − tax) × D/E). None when the divisor is 0."""
    divisor = 1.0 + (1.0 - float(tax)) * float(de)
    if divisor == 0:
        return None
    return float(beta_l) / divisor


def trading_as_of(series: pd.Series, valuation: date) -> date | None:
    """Last observation date on or before `valuation`."""
    valuation = _to_date(valuation)
    found = [d for d in _index_dates(series) if d <= valuation]
    return max(found) if found else None


def window_start(as_of: date, years: int) -> date:
    as_of = _to_date(as_of)
    try:
        return as_of.replace(year=as_of.year - years)
    except ValueError:
        return as_of.replace(year=as_of.year - years, day=28)


def mark_masked(series: pd.Series, masked: list[date] | set[date]) -> pd.Series:
    """Copy `series` with each masked date set to NaN, inserting the date if needed."""
    if series is None or len(series) == 0 or not masked:
        return series
    values = []
    for value in series.tolist():
        try:
            values.append(float(value))
        except (TypeError, ValueError):
            values.append(float("nan"))
    out = pd.Series(values, index=_index_dates(series), dtype="float64")
    for day in masked:
        out.loc[_to_date(day)] = float("nan")
    return out


def weekly_beta(stock: pd.Series, index: pd.Series, as_of: date, years: int) -> BetaResult:
    """OLS slope of weekly stock returns on weekly index returns, over `years` ending `as_of`."""
    as_of = _to_date(as_of)
    start = window_start(as_of, years)
    stock_w = _weekly_closes(stock, start, as_of, drop_masked=True)
    index_w = _weekly_closes(index, start, as_of, drop_masked=False)
    fridays = _fridays(start, as_of)
    pairs: list[tuple[date, date, float, float]] = []
    for prev, cur in zip(fridays, fridays[1:]):
        if (cur - prev).days != 7:
            continue
        s0, s1 = stock_w.get(prev), stock_w.get(cur)
        i0, i1 = index_w.get(prev), index_w.get(cur)
        if _bad_price(s0) or _bad_price(s1) or _bad_price(i0) or _bad_price(i1):
            continue
        pairs.append((prev, cur, s1 / s0 - 1.0, i1 / i0 - 1.0))

    weeks = len(pairs)
    need = MIN_WEEK_FRACTION * WEEKS_PER_YEAR * years
    empty = BetaResult(None, None, None, None, weeks, None, None, None, True)
    if weeks < 2:
        return empty
    fit = _ols([p[2] for p in pairs], [p[3] for p in pairs])
    if fit is None:
        return BetaResult(
            None, None, None, None, weeks,
            pairs[0][0].isoformat(), pairs[-1][1].isoformat(),
            _zero_share(pairs), weeks < need,
        )
    raw, r2, se = fit
    zeros = _zero_share(pairs)
    return BetaResult(
        raw=raw, blume=blume(raw), r2=r2, se=se, weeks=weeks,
        first_week=pairs[0][0].isoformat(), last_week=pairs[-1][1].isoformat(),
        zero_share=zeros, insufficient=weeks < need,
    )


def _zero_share(pairs: list[tuple[date, date, float, float]]) -> float:
    if not pairs:
        return 0.0
    zeros = sum(1 for _a, _b, stock_ret, _ir in pairs if abs(stock_ret) <= 1e-12)
    return zeros / len(pairs)


def _ols(y: list[float], x: list[float]) -> tuple[float, float, float | None] | None:
    n = len(y)
    if n < 2:
        return None
    xbar = sum(x) / n
    ybar = sum(y) / n
    sxx = sum((v - xbar) ** 2 for v in x)
    if sxx == 0:
        return None
    beta = sum((x[i] - xbar) * (y[i] - ybar) for i in range(n)) / sxx
    alpha = ybar - beta * xbar
    sse = sum((y[i] - alpha - beta * x[i]) ** 2 for i in range(n))
    sst = sum((v - ybar) ** 2 for v in y)
    r2 = 1.0 if sst == 0 else 1.0 - sse / sst
    se = math.sqrt(max(sse, 0.0) / (n - 2) / sxx) if n > 2 else None
    return beta, r2, se


def _weekly_closes(series: pd.Series, start: date, as_of: date, drop_masked: bool) -> dict[date, float]:
    if series is None or len(series) == 0:
        return {}
    by_day: dict[date, float] = {}
    for raw, value in zip(_index_dates(series), _values(series)):
        if raw < start or raw > as_of:
            continue
        by_day[raw] = value
    out: dict[date, float] = {}
    prev = start - timedelta(days=1)
    for friday in _fridays(start, as_of):
        window = [d for d in by_day if prev < d <= friday]
        prev = friday
        if not window:
            continue
        if drop_masked and any(_missing(by_day[d]) for d in window):
            continue
        finite = [d for d in window if not _missing(by_day[d])]
        if not finite:
            continue
        out[friday] = by_day[max(finite)]
    return out


def _fridays(start: date, end: date) -> list[date]:
    if start > end:
        return []
    day = start + timedelta(days=(4 - start.weekday()) % 7)
    out = []
    while day <= end:
        out.append(day)
        day += timedelta(days=7)
    return out


def _index_dates(series: pd.Series) -> list[date]:
    return [_to_date(raw) for raw in series.index]


def _values(series: pd.Series) -> list[float]:
    out = []
    for value in series.tolist():
        if _missing(value):
            out.append(float("nan"))
        else:
            out.append(float(value))
    return out


def _missing(value) -> bool:
    if value is None:
        return True
    try:
        return math.isnan(float(value))
    except (TypeError, ValueError):
        return True


def _bad_price(value) -> bool:
    return _missing(value) or float(value) <= 0


def _to_date(value) -> date:
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    if hasattr(value, "date") and not isinstance(value, str):
        converted = value.date()
        if isinstance(converted, date):
            return converted
    text = str(value)[:10]
    return datetime.strptime(text, "%Y-%m-%d").date()
