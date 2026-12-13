"""Indications shown with the volatility and fixed-cost questions. Never written as the answer."""
from __future__ import annotations

import math
from datetime import date


def growth_volatility(revenues: list[float]) -> float | None:
    """Standard deviation of log growth. Needs at least five annual revenues (four changes)."""
    vals = [float(v) for v in revenues if v is not None and float(v) > 0]
    vals = vals[-10:]
    if len(vals) < 5:
        return None
    growth = [math.log(vals[i] / vals[i - 1]) for i in range(1, len(vals))]
    if len(growth) < 2:
        return None
    mean = sum(growth) / len(growth)
    var = sum((g - mean) ** 2 for g in growth) / (len(growth) - 1)
    return math.sqrt(var)


def median(values: list[float]) -> float | None:
    vals = sorted(v for v in values if v is not None and math.isfinite(v))
    if not vals:
        return None
    mid = len(vals) // 2
    if len(vals) % 2:
        return vals[mid]
    return 0.5 * (vals[mid - 1] + vals[mid])


def asset_volatility(weekly_equity_sigma: float, debt_to_equity: float) -> float | None:
    """Annualised equity volatility times E/(D+E). The simulation's sigma is annual, so the
    weekly standard deviation is scaled by sqrt(52)."""
    if weekly_equity_sigma is None or debt_to_equity is None or debt_to_equity < 0:
        return None
    weight = 1.0 / (1.0 + float(debt_to_equity))
    return float(weekly_equity_sigma) * math.sqrt(52.0) * weight


def fixed_cost_share(financials) -> tuple[float | None, str | None]:
    """Employee plus rent, over revenue, in the last actual year. An indication only."""
    periods = list(getattr(financials, "periods_actual", None) or [])
    if not periods:
        return None, None
    period = periods[-1]
    hist = getattr(financials, "historicals", None) or {}

    def num(line: str) -> float | None:
        cell = (hist.get(line) or {}).get(period)
        if cell is None:
            return None
        value = cell.value if hasattr(cell, "value") else cell.get("value")
        return float(value) if isinstance(value, (int, float)) and not isinstance(value, bool) else None

    revenue = num("total_operating_revenue")
    if not revenue:
        revenue = num("revenue_from_operations")
    if not revenue:
        return None, None
    return ((num("employee_costs") or 0.0) + (num("rental_expenses") or 0.0)) / revenue, str(period)


def peer_indications(state, valuation: date | None) -> dict:
    """Median revenue-growth volatility and median asset volatility of included peers.

    Screener and the price pack are optional on this branch. A missing pack leaves the
    indication empty; it is not replaced with a guess.
    """
    comp = state.comparables or {}
    history = comp.get("revenue_history") or {}
    if not history:
        history = _screener_revenue(comp)
    growth = [growth_volatility(series) for series in history.values()]
    assets = _asset_vols(comp, valuation)
    notes = []
    if not any(v is not None for v in growth):
        notes.append("peer revenue history was not available")
    if not assets:
        notes.append("peer equity volatility was not available")
    return {
        "revenue_growth": median([v for v in growth if v is not None]),
        "asset": median(assets),
        "note": "; ".join(notes),
    }


def _screener_revenue(comp: dict) -> dict[str, list[float]]:
    try:
        from ppa.market.screener import company
    except ImportError:
        return {}
    symbols = [c.get("symbol") for c in (comp.get("candidates") or [])
               if isinstance(c, dict) and c.get("status") == "included" and c.get("symbol")]
    out = {}
    for symbol in symbols[:15]:
        try:
            page = company(symbol)
        except Exception:
            continue
        tables = getattr(page, "tables", None) or {}
        pl = tables.get("profit-loss") or {}
        series = _sales_row(pl)
        if series:
            out[symbol] = series
    return out


def _sales_row(pl: dict) -> list[float]:
    for label, by_period in pl.items():
        if not isinstance(by_period, dict):
            continue
        if not any(w in str(label).lower() for w in ("sales", "revenue")):
            continue
        vals = []
        for key in sorted(by_period):
            try:
                vals.append(float(by_period[key]))
            except (TypeError, ValueError):
                continue
        return vals
    return []


def _asset_vols(comp: dict, valuation: date | None) -> list[float]:
    leverage = comp.get("leverage") or {}
    symbols = [c.get("symbol") for c in (comp.get("candidates") or [])
               if isinstance(c, dict) and c.get("status") == "included" and c.get("symbol")]
    if not symbols or valuation is None:
        return []
    try:
        from ppa.market.pack import PackMissing, closes
    except ImportError:
        return []
    try:
        start = valuation.replace(year=valuation.year - 2)
    except ValueError:
        start = date(valuation.year - 2, 2, 28)
    out = []
    for symbol in symbols[:15]:
        row = leverage.get(symbol) or {}
        de = row.get("de")
        if isinstance(de, dict):
            de = de.get("value")
        try:
            series = closes(symbol, start, valuation)
        except (PackMissing, NotImplementedError, Exception):
            return []
        sigma = _weekly_sigma(series)
        vol = asset_volatility(sigma, de if isinstance(de, (int, float)) else None)
        if vol is not None:
            out.append(vol)
    return out


def _weekly_sigma(series) -> float | None:
    try:
        values = [float(v) for v in series.dropna().tolist()]
    except Exception:
        return None
    if len(values) < 8:
        return None
    rets = [math.log(values[i] / values[i - 1]) for i in range(1, len(values)) if values[i - 1] > 0 and values[i] > 0]
    if len(rets) < 8:
        return None
    mean = sum(rets) / len(rets)
    var = sum((r - mean) ** 2 for r in rets) / (len(rets) - 1)
    return math.sqrt(var)
