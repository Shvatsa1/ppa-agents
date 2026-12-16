"""Earn-out Monte Carlo (spec 08 B4).

For each metric and year the risk-neutral level is

    E*[X_t] = F_t * exp(-(k_t - rf_t) * t_mid)

and a path is

    X_t = E*[X_t] * exp(-σ² t_mid / 2 + σ W_t)

W_t is a Brownian motion at t_mid: yearly standard-normal increments are scaled by the
increase in t_mid and summed, so a later year keeps the earlier year's shock. Revenue and
EBITDA increments are correlated with `rho`.

The present value of a tranche is the mean payoff discounted at the acquirer's cost of debt
for the payment date. Fair value must sit between 0 and the tranche maximum discounted at
the risk-free rate.
"""
from __future__ import annotations

import math
from typing import Any

import numpy as np

RULES = (
    "linear_between_threshold_and_target",
    "all_or_nothing",
    "proportional_to_achievement",
    "fixed",
)


def accumulated_W(z: np.ndarray, t_mid: np.ndarray) -> np.ndarray:
    """z is (paths, years) of N(0, 1) increments. Returns W with Var(W_t) = t_mid_t."""
    t = np.asarray(t_mid, dtype=float)
    dt = np.empty_like(t)
    dt[0] = max(float(t[0]), 0.0)
    if len(t) > 1:
        dt[1:] = np.maximum(np.diff(t), 0.0)
    return np.cumsum(np.asarray(z, dtype=float) * np.sqrt(dt), axis=1)


def risk_neutral_mean(forecast: float, k: float, rf: float, t_mid: float) -> float:
    return float(forecast) * math.exp(-(float(k) - float(rf)) * float(t_mid))


def levels(forecast, k, rf, t_mid, sigma: float, W: np.ndarray) -> np.ndarray:
    """(paths, years) simulated levels. A non-positive forecast, or a missing rate, is nan."""
    f = np.asarray(forecast, dtype=float)
    kk = np.asarray(k, dtype=float)
    rr = np.asarray(rf, dtype=float)
    tt = np.asarray(t_mid, dtype=float)
    mean = f * np.exp(-(kk - rr) * tt)
    shock = np.exp(-0.5 * sigma ** 2 * tt + sigma * W)
    out = mean * shock
    bad = (f <= 0) | ~np.isfinite(f) | ~np.isfinite(kk) | ~np.isfinite(rr)
    out[:, bad] = np.nan
    return out


def payoff_paths(x: np.ndarray, rule: str, threshold: float | None, target: float | None,
                 maximum: float) -> np.ndarray:
    """Payoff for one metric observation. `x` is a 1-d array of simulated levels."""
    x = np.asarray(x, dtype=float)
    cap = float(maximum)
    if rule == "fixed" or rule == "none":
        return np.full(x.shape, cap)
    if rule not in RULES:
        return np.full(x.shape, np.nan)
    if rule == "all_or_nothing":
        bar = target if target is not None else threshold
        if bar is None:
            return np.full(x.shape, np.nan)
        return np.where(x >= bar, cap, 0.0)
    if rule == "proportional_to_achievement":
        if not target:
            return np.full(x.shape, np.nan)
        paid = np.minimum(cap, cap * x / float(target))
        if threshold is not None:
            paid = np.where(x < threshold, 0.0, paid)
        return np.maximum(paid, 0.0)
    # linear between threshold and target
    lo = 0.0 if threshold is None else float(threshold)
    if target is None or float(target) <= lo:
        return np.full(x.shape, np.nan)
    frac = np.clip((x - lo) / (float(target) - lo), 0.0, 1.0)
    return frac * cap


def discount_factor(rate: float | None, years: float) -> float | None:
    if rate is None or not math.isfinite(rate):
        return None
    if years <= 0:
        return 1.0
    return 1.0 / (1.0 + rate) ** years


def within_bounds(fv: float, maximum: float, rf: float | None, years: float) -> tuple[bool, float | None]:
    """0 ≤ fv ≤ maximum discounted at the risk-free rate. No risk-free rate → the check cannot pass."""
    if fv is None or not math.isfinite(fv) or fv < -1e-9:
        return False, None
    df = discount_factor(rf, years)
    if df is None:
        return False, None
    bound = float(maximum) * df
    return fv <= bound + 1e-6, bound


def _correlate(rng: np.random.Generator, n_paths: int, n_years: int, rho: float) -> tuple[np.ndarray, np.ndarray]:
    rho = float(np.clip(rho, -1.0, 1.0))
    z_r = rng.standard_normal((n_paths, n_years))
    z_i = rng.standard_normal((n_paths, n_years))
    z_e = rho * z_r + math.sqrt(max(0.0, 1.0 - rho * rho)) * z_i
    return z_r, z_e


def _one_run(legs: list[dict], forecast: dict, t_mid: list[float], sigma: dict, rho: float,
             n_paths: int, seed: int) -> dict[str, dict]:
    rng = np.random.default_rng(seed)
    n_years = len(t_mid)
    z_r, z_e = _correlate(rng, n_paths, n_years, rho)
    W = {"revenue": accumulated_W(z_r, np.asarray(t_mid)),
         "ebitda": accumulated_W(z_e, np.asarray(t_mid))}
    sim = {}
    for metric in ("revenue", "ebitda"):
        block = forecast.get(metric) or {}
        if not block.get("f"):
            continue
        sim[metric] = levels(block["f"], block["k"], block["rf"], t_mid, float(sigma.get(metric) or 0.0), W[metric])

    annual: dict[tuple, np.ndarray] = {}
    results: dict[str, dict] = {}
    # Annual and deferred legs first, so a catch-up can see the path's shortfall.
    ordered = [lg for lg in legs if lg.get("kind") != "catch_up"] + [lg for lg in legs if lg.get("kind") == "catch_up"]
    for leg in ordered:
        paid = _leg_payoff(leg, sim, annual, n_paths)
        results[leg["tranche_id"]] = _summarise(leg, paid, n_paths)
        if leg.get("kind") != "catch_up" and leg.get("year"):
            annual[(leg["seller_group"], leg["year"], leg.get("metric"))] = paid
    return results


def _leg_payoff(leg: dict, sim: dict, annual: dict, n_paths: int) -> np.ndarray:
    rule = leg.get("rule")
    if leg.get("kind") == "catch_up":
        return _catch_up(leg, sim, annual, n_paths)
    if rule == "fixed" or leg.get("metric") in (None, "none"):
        return np.full(n_paths, float(leg["maximum"]))
    year = leg.get("year")
    metric = leg.get("metric")
    if not year or metric not in sim:
        return np.full(n_paths, np.nan)
    col = year - 1
    if col < 0 or col >= sim[metric].shape[1]:
        return np.full(n_paths, np.nan)
    return payoff_paths(sim[metric][:, col], rule, leg.get("threshold"), leg.get("target"), leg["maximum"])


def _catch_up(leg: dict, sim: dict, annual: dict, n_paths: int) -> np.ndarray:
    """Make-whole on the path's cumulative shortfall.

    When earlier years of the same seller group and metric paid less than their caps, and the
    cumulative metric meets the cumulative target, the catch-up pays that gap, capped at this
    tranche's maximum. A linear rule scales the gap by where the cumulative metric sits between
    the cumulative threshold and the cumulative target. With no earlier years, the tranche's own
    rule is applied to the cumulative metric.
    """
    group = leg["seller_group"]
    metric = leg.get("metric")
    cap = float(leg["maximum"])
    keys = [k for k in annual if k[0] == group and (metric in (None, "none", "") or k[2] == metric)]
    if not keys:
        if leg.get("rule") == "fixed" or metric in (None, "none", ""):
            return np.full(n_paths, cap)
        if metric not in sim:
            return np.full(n_paths, np.nan)
        total = np.nansum(sim[metric], axis=1)
        return payoff_paths(total, leg.get("rule"), leg.get("threshold"), leg.get("target"), cap)
    if metric not in sim or leg.get("annual_caps") is None:
        return np.full(n_paths, np.nan)
    cols = [year - 1 for _, year, _ in keys if year and 0 <= year - 1 < sim[metric].shape[1]]
    if not cols:
        return np.full(n_paths, np.nan)
    earned = np.zeros(n_paths)
    for key in keys:
        earned = earned + np.nan_to_num(annual[key], nan=0.0)
    shortfall = np.maximum(float(leg["annual_caps"]) - earned, 0.0)
    cum = np.nansum(sim[metric][:, cols], axis=1)
    return np.minimum(cap, np.maximum(shortfall * _catch_up_scale(leg, cum), 0.0))


def _catch_up_scale(leg: dict, cum: np.ndarray) -> np.ndarray:
    target = leg.get("cum_target")
    threshold = leg.get("cum_threshold")
    if target is None:
        return np.ones(cum.shape)
    rule = leg.get("rule") or "all_or_nothing"
    if rule == "linear_between_threshold_and_target" and threshold is not None and target > threshold:
        return np.clip((cum - float(threshold)) / (float(target) - float(threshold)), 0.0, 1.0)
    if rule == "proportional_to_achievement" and target:
        scale = np.clip(cum / float(target), 0.0, 1.0)
        if threshold is not None:
            scale = np.where(cum < threshold, 0.0, scale)
        return scale
    return np.where(cum >= float(target), 1.0, 0.0)


def _summarise(leg: dict, paid: np.ndarray, n_paths: int) -> dict:
    paid = np.asarray(paid, dtype=float)
    if not np.any(np.isfinite(paid)):
        return {"fv": None, "se": None, "mean_payoff": None, "valued": False,
                "reason": "payoff could not be computed"}
    finite = paid[np.isfinite(paid)]
    mean = float(finite.mean())
    se_pay = float(finite.std(ddof=1) / math.sqrt(finite.size)) if finite.size > 1 else 0.0
    years = float(leg.get("years_to_payment") or 0.0)
    df = discount_factor(leg.get("kd"), years)
    if df is None:
        return {"fv": None, "se": None, "mean_payoff": mean, "valued": False,
                "reason": "no cost of debt for the payment date"}
    fv = mean * df
    se = se_pay * df
    ok, bound = within_bounds(fv, float(leg["maximum"]), leg.get("rf_bound"), years)
    return {
        "fv": fv, "se": se, "mean_payoff": mean, "discount": df, "bound": bound,
        "valued": ok, "within_bounds": ok,
        "reason": None if ok else "fair value is outside 0 and the maximum discounted at the risk-free rate",
    }


def se_too_wide(results: dict, limit: float) -> bool:
    for row in results.values():
        fv, se = row.get("fv"), row.get("se")
        if fv is None or se is None or not row.get("valued", True):
            continue
        bar = limit * abs(fv)
        if se > bar + 1e-15:
            return True
    return False


def simulate(legs: list[dict], forecast: dict, t_mid: list[float], sigma: dict, rho: float,
             n_paths: int, seed: int, n_paths_retry: int, se_limit: float) -> dict[str, Any]:
    """Run `n_paths` paths. If any valued tranche has a standard error above `se_limit` of its
    fair value, run again with `n_paths_retry` and the same seed. One retry only."""
    if not t_mid:
        t_mid = [0.5]
    results = _one_run(legs, forecast, t_mid, sigma, rho, n_paths, seed)
    used = n_paths
    retried = False
    note = None
    if se_too_wide(results, se_limit) and n_paths_retry > n_paths:
        results = _one_run(legs, forecast, t_mid, sigma, rho, n_paths_retry, seed)
        used = n_paths_retry
        retried = True
        if se_too_wide(results, se_limit):
            wide = [i for i, row in results.items() if row.get("fv") and row.get("se")
                    and row["se"] > se_limit * abs(row["fv"])]
            note = "Standard error still above 1% of fair value after the longer run: " + ", ".join(wide)
    return {"paths": used, "seed": seed, "retried": retried, "results": results, "note": note,
            "sigma": dict(sigma), "rho": rho}
