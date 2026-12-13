"""Weekly beta, Blume adjustment and Hamada unlevering."""
from datetime import date, timedelta

import pandas as pd
import pytest

from ppa.market.beta import blume, mark_masked, trading_as_of, unlever, weekly_beta


def _fridays(start: date, count: int) -> list[date]:
    day = start + timedelta(days=(4 - start.weekday()) % 7)
    return [day + timedelta(days=7 * i) for i in range(count)]


def _prices(dates, returns, start=100.0):
    level = start
    values = []
    for i, _day in enumerate(dates):
        values.append(level)
        if i < len(returns):
            level *= 1.0 + returns[i]
    return pd.Series(values, index=dates)


def test_unlever_and_blume():
    assert blume(1.0) == 1.0
    assert blume(1.2) == 0.67 * 1.2 + 0.33
    assert unlever(1.2, 0.5, 0.25) == 1.2 / (1 + 0.75 * 0.5)
    assert unlever(1.0, -1.0, 0.0) is None


def test_weekly_beta_recovers_an_exact_slope():
    dates = _fridays(date(2022, 1, 7), 4)
    index_ret = [0.10, -0.10, 0.10]
    stock_ret = [0.20, -0.20, 0.20]
    result = weekly_beta(
        _prices(dates, stock_ret), _prices(dates, index_ret), dates[-1], years=1)
    assert result.raw == pytest.approx(2.0)
    assert result.r2 == pytest.approx(1.0)
    assert result.se == pytest.approx(0.0)
    assert result.weeks == 3
    assert result.blume == pytest.approx(blume(2.0))
    assert result.first_week == dates[0].isoformat()
    assert result.last_week == dates[-1].isoformat()
    assert result.insufficient is True
    assert result.zero_share == 0.0


def test_a_full_window_is_sufficient_and_the_as_of_date_is_the_last_session():
    dates = _fridays(date(2021, 1, 8), 160)
    index_ret = [0.01 * ((i % 9) - 4) / 4 for i in range(159)]
    stock_ret = [1.2 * r for r in index_ret]
    as_of = dates[-1]
    result = weekly_beta(_prices(dates, stock_ret), _prices(dates, index_ret), as_of, years=3)
    assert result.raw == pytest.approx(1.2)
    assert result.insufficient is False
    assert result.weeks >= 141
    series = pd.Series([1.0, 1.0], index=[date(2024, 3, 28), date(2024, 4, 2)])
    assert trading_as_of(series, date(2024, 3, 31)) == date(2024, 3, 28)


def test_masked_day_drops_the_stock_week_and_the_return_across_it():
    dates = _fridays(date(2022, 1, 7), 4)
    index_ret = [0.10, -0.10, 0.10]
    stock_ret = [0.20, -0.20, 0.20]
    stock = _prices(dates, stock_ret)
    wednesday = dates[1] - timedelta(days=2)
    stock = mark_masked(stock, [wednesday])
    result = weekly_beta(stock, _prices(dates, index_ret), dates[-1], years=1)
    assert result.weeks == 1
    assert result.raw is None


def test_holiday_friday_uses_the_previous_session():
    dates = _fridays(date(2023, 6, 9), 6)
    index_ret = [0.02, -0.01, 0.03, 0.01, -0.02]
    stock_ret = [2 * r for r in index_ret]
    holiday = dates[2]
    session_dates = [dates[0], dates[1], holiday - timedelta(days=1), dates[3], dates[4], dates[5]]
    result = weekly_beta(
        _prices(session_dates, stock_ret), _prices(session_dates, index_ret), dates[-1], years=1)
    assert result.raw == pytest.approx(2.0)
    assert result.weeks == 5
