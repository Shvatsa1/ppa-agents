"""Corporate-action factor from an NSE bhavcopy, and the adjusted close for the new day.

NSE prints an adjusted previous close on the ex-date of a split, bonus or rights issue.
`factor = previous_close_today / prior_raw_close`. Inside [0.98, 1.02] it is noise.
Outside that band the factor is `auto` when it sits within 2% of a ratio p/q with
p and q at most 20, and `flagged` otherwise. History is scaled by the factor either way.
"""
from __future__ import annotations


def nearest_simple_ratio(factor: float) -> float | None:
    if factor <= 0:
        return None
    best: float | None = None
    best_err: float | None = None
    for denominator in range(1, 21):
        for numerator in range(1, 21):
            ratio = numerator / denominator
            err = abs(factor - ratio) / ratio
            if best_err is None or err < best_err:
                best, best_err = ratio, err
    if best_err is not None and best_err <= 0.02:
        return best
    return None


def classify_factor(previous_close_today: float | None, prior_close: float | None) -> tuple[float, str] | None:
    """(factor, status) when history must be scaled, else None."""
    if previous_close_today is None or prior_close is None:
        return None
    if prior_close <= 0 or previous_close_today <= 0:
        return None
    factor = previous_close_today / prior_close
    if 0.98 <= factor <= 1.02:
        return None
    snapped = nearest_simple_ratio(factor)
    return factor, "auto" if snapped is not None else "flagged"


def today_adjusted(prior_adj: float | None, prior_raw: float | None, today_raw: float) -> float:
    """Continue the adjusted series. Uses the unscaled prior adjusted close."""
    if prior_adj is None or prior_raw is None or prior_raw == 0:
        return today_raw
    return prior_adj * (today_raw / prior_raw)
