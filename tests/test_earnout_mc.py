"""Earn-out simulation. Paths are seeded; with zero volatility the payoff is the formula."""
import math

import numpy as np
import pytest

from ppa.valuation.earnout_mc import (
    accumulated_W, payoff_paths, risk_neutral_mean, simulate, within_bounds,
)


def _forecast(revenue, ebitda=None, k=0.04, rf=0.04):
    n = len(revenue)
    block = {"f": revenue, "k": [k] * n, "rf": [rf] * n}
    out = {"revenue": block}
    if ebitda is not None:
        out["ebitda"] = {"f": ebitda, "k": [k] * n, "rf": [rf] * n}
    return out


def _leg(**kw):
    base = dict(seller_group=1, kind="annual", metric="revenue", year=1, rule="fixed",
                threshold=None, target=None, maximum=10.0, years_to_payment=1.0,
                kd=0.08, rf_bound=0.04)
    base.update(kw)
    return base


def test_zero_volatility_pays_the_linear_rule_and_discounts_at_kd():
    # Forecast equals the target, so the linear rule pays the maximum. k = rf, so E*[X] = F.
    legs = [_leg(tranche_id="y1", rule="linear_between_threshold_and_target",
                 threshold=80.0, target=100.0, maximum=10.0)]
    out = simulate(legs, _forecast([100.0]), [0.5], {"revenue": 0.0, "ebitda": 0.0}, 1.0,
                   n_paths=400, seed=7, n_paths_retry=800, se_limit=0.01)
    row = out["results"]["y1"]
    assert row["mean_payoff"] == pytest.approx(10.0)
    assert row["fv"] == pytest.approx(10.0 / 1.08)
    assert row["se"] == pytest.approx(0.0)
    assert row["valued"]
    assert out["paths"] == 400 and not out["retried"]


def test_shocks_accumulate_and_the_same_seed_repeats():
    z = np.array([[1.0, 0.0]])
    w = accumulated_W(z, np.array([0.5, 1.5]))
    assert w[0, 0] == np.sqrt(0.5)
    assert w[0, 1] == np.sqrt(0.5)
    legs = [_leg(tranche_id="y1", rule="linear_between_threshold_and_target",
                 threshold=0.0, target=100.0, maximum=10.0)]
    a = simulate(legs, _forecast([100.0]), [0.5], {"revenue": 0.25}, 1.0,
                 n_paths=2000, seed=20261213, n_paths_retry=2000, se_limit=1.0)
    b = simulate(legs, _forecast([100.0]), [0.5], {"revenue": 0.25}, 1.0,
                 n_paths=2000, seed=20261213, n_paths_retry=2000, se_limit=1.0)
    assert a["results"]["y1"]["fv"] == b["results"]["y1"]["fv"]


def test_a_wide_standard_error_reruns_once():
    legs = [_leg(tranche_id="y1", rule="linear_between_threshold_and_target",
                 threshold=0.0, target=100.0, maximum=10.0)]
    out = simulate(legs, _forecast([100.0]), [0.5], {"revenue": 0.4}, 1.0,
                   n_paths=300, seed=1, n_paths_retry=600, se_limit=1e-12)
    assert out["retried"] and out["paths"] == 600
    assert out["note"]


def test_fair_value_above_the_risk_free_bound_is_not_valued():
    # Discounting at 1% when the bound uses 20% puts the fixed payoff above the bound.
    legs = [_leg(tranche_id="fixed", rule="fixed", maximum=10.0, kd=0.01, rf_bound=0.20)]
    out = simulate(legs, _forecast([100.0]), [0.5], {"revenue": 0.0}, 1.0,
                   n_paths=50, seed=1, n_paths_retry=50, se_limit=0.01)
    row = out["results"]["fixed"]
    assert row["fv"] == 10.0 / 1.01
    assert not row["valued"]
    ok, bound = within_bounds(row["fv"], 10.0, 0.20, 1.0)
    assert not ok and bound == 10.0 / 1.20


def test_catch_up_pays_the_cumulative_shortfall_and_nothing_when_the_target_is_missed():
    annual = [
        _leg(tranche_id="a1", year=1, rule="linear_between_threshold_and_target",
             threshold=0.0, target=100.0, maximum=10.0, years_to_payment=1.0, kd=0.0, rf_bound=0.0),
        _leg(tranche_id="a2", year=2, rule="linear_between_threshold_and_target",
             threshold=0.0, target=100.0, maximum=10.0, years_to_payment=2.0, kd=0.0, rf_bound=0.0),
    ]
    catch = _leg(tranche_id="cu", kind="catch_up", year=None, rule="all_or_nothing",
                 maximum=8.0, years_to_payment=2.0, kd=0.0, rf_bound=0.0,
                 annual_caps=20.0, cum_target=200.0)
    # 50 and 150: year 1 pays 5, year 2 pays 10, cumulative 200 meets the target, gap is 5.
    hit = simulate(annual + [catch], _forecast([50.0, 150.0]), [0.5, 1.5],
                   {"revenue": 0.0}, 1.0, n_paths=40, seed=1, n_paths_retry=40, se_limit=0.01)
    assert hit["results"]["a1"]["mean_payoff"] == 5
    assert hit["results"]["a2"]["mean_payoff"] == 10
    assert hit["results"]["cu"]["mean_payoff"] == 5
    assert hit["results"]["cu"]["valued"]
    # 40 and 40: cumulative 80 misses 200, so the catch-up pays nothing.
    miss = simulate(annual + [catch], _forecast([40.0, 40.0]), [0.5, 1.5],
                    {"revenue": 0.0}, 1.0, n_paths=40, seed=1, n_paths_retry=40, se_limit=0.01)
    assert miss["results"]["cu"]["mean_payoff"] == 0


def test_revenue_and_ebitda_match_when_correlation_is_one():
    legs = [
        _leg(tranche_id="rev", metric="revenue", rule="proportional_to_achievement",
             target=100.0, maximum=10.0),
        _leg(tranche_id="ebit", metric="ebitda", rule="proportional_to_achievement",
             target=100.0, maximum=10.0),
    ]
    out = simulate(legs, _forecast([100.0], [100.0]), [0.5],
                   {"revenue": 0.3, "ebitda": 0.3}, 1.0,
                   n_paths=1500, seed=3, n_paths_retry=1500, se_limit=1.0)
    assert out["results"]["rev"]["fv"] == out["results"]["ebit"]["fv"]


def test_risk_neutral_mean_and_linear_payoff():
    assert risk_neutral_mean(100, 0.10, 0.04, 0.5) == 100 * math.exp(-0.06 * 0.5)
    x = np.array([50.0, 80.0, 90.0, 100.0, 120.0])
    paid = payoff_paths(x, "linear_between_threshold_and_target", 80.0, 100.0, 10.0)
    assert list(paid) == [0.0, 0.0, 5.0, 10.0, 10.0]
