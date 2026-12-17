"""Ke, Kd and WACC from the same links as the template's WACC_US sheet.

Blanks count as zero, which is how the sheet's arithmetic treats an empty input.
`average_next_5` is the mean of the five years after the valuation year (Y+1 through Y+5).
"""
from __future__ import annotations

from typing import Any
from openpyxl.utils import get_column_letter, range_boundaries

from ppa.excel import cells

YEAR_RULES = ("valuation_year", "valuation_year_plus_5", "average_next_5")

# Inputs_v2 rows the policy question fills, in sheet order.
POLICY_FIELDS = (
    ("nwc_debt_weight", None),
    ("fixed_assets_debt_weight", None),
    ("customer_contracts", "premium_over_wacc"),
    ("customer_relationships", "premium_over_wacc"),
    ("brand", "premium_over_wacc"),
    ("software", "premium_over_wacc"),
    ("non_compete", "premium_over_wacc"),
    ("assembled_workforce", "premium_over_wacc"),
    ("goodwill", "premium_over_wacc"),
)
POLICY_LABELS = (
    "net working capital debt weight",
    "fixed assets debt weight",
    "customer contracts premium over WACC",
    "customer relationships premium over WACC",
    "brand premium over WACC",
    "software premium over WACC",
    "non-compete premium over WACC",
    "assembled workforce premium over WACC",
    "goodwill premium over WACC",
)


def parse_rate(text: str) -> float | None:
    """'0.5%' -> 0.005. A number above 1 is percent points (1.5 -> 0.015). A number up to 1 is a decimal."""
    raw = (text or "").strip().replace(",", "")
    if not raw:
        return None
    percent = raw.endswith("%")
    try:
        number = float(raw[:-1] if percent else raw)
    except ValueError:
        return None
    if percent or abs(number) > 1:
        return number / 100.0
    return number


def pct_label(decimal: float) -> str:
    text = f"{decimal * 100:.4f}".rstrip("0").rstrip(".")
    return f"{text}%"


def inflation_year(series: dict[int, float], year: int) -> tuple[float | None, str]:
    """The valuation year's inflation, or the latest earlier year the file actually has."""
    if year in series:
        return series[year], str(year)
    earlier = [y for y in series if y < year]
    if not earlier:
        return None, str(year)
    chosen = max(earlier)
    return series[chosen], str(chosen)


def inflation_for_rule(series: dict[int, float], year: int, rule: str) -> tuple[float | None, str]:
    """`(percent, year label)`. `average_next_5` needs all five years; a gap returns None."""
    if rule == "valuation_year":
        return series.get(year), str(year)
    if rule == "valuation_year_plus_5":
        return series.get(year + 5), str(year + 5)
    if rule == "average_next_5":
        years = list(range(year + 1, year + 6))
        if any(y not in series for y in years):
            return None, f"{years[0]}-{years[-1]}"
        return sum(series[y] for y in years) / 5.0, f"{years[0]}-{years[-1]}"
    return None, ""


def shares_ok(share1: float, share2: float, tol: float = 0.001) -> bool:
    return abs((share1 + share2) - 1.0) <= tol


def chain(*, rf_pct: float, erp_pct: float, size: float, crp1: float, crp2: float,
          share1: float, share2: float, inf1_pct: float, inf2_pct: float, addon: float,
          csrp: float, beta_u: float, de: float, tax: float) -> dict[str, float]:
    """One row of WACC_US. Yields and inflation are in percent, as written to Rf_US, ERP and IRP.
    Size, CRP, shares, the Kd add-on, CSRP, beta, D/E and tax are decimals."""
    rf = rf_pct / 100.0
    erp = erp_pct / 100.0
    inf1 = inf1_pct / 100.0
    inf2 = inf2_pct / 100.0
    debt_w = de / (1.0 + de) if (1.0 + de) != 0 else 0.0
    equity_w = 1.0 - debt_w
    relevered = beta_u * (1.0 + (1.0 - tax) * de)
    base_ke = rf + relevered * erp
    crp = share1 * crp1 + share2 * crp2
    irp = share2 * (inf2 - inf1)
    ke = base_ke + csrp + crp + size + irp
    kd = crp + irp + addon
    kd_post = kd * (1.0 - tax)
    wacc = kd_post * debt_w + ke * equity_w
    growth = round(inf1 * share1 + inf2 * share2, 2)
    return {
        "relevered": relevered, "base_ke": base_ke, "crp": crp, "irp": irp,
        "ke": ke, "kd": kd, "kd_post": kd_post, "wacc": wacc, "growth": growth,
        "debt_w": debt_w, "equity_w": equity_w,
    }


def asset_rates(result: dict[str, float], nwc_w: float, fa_w: float, premiums: list[float]) -> dict[str, float]:
    """The asset rates block (Inputs_v2!C67:C75): NWC, fixed assets, then one row per premium in row order."""
    ke, kd_post, wacc = result["ke"], result["kd_post"], result["wacc"]
    rows = _asset_rate_cells()
    out = {
        rows[0]: kd_post * nwc_w + ke * (1.0 - nwc_w),
        rows[1]: kd_post * fa_w + ke * (1.0 - fa_w),
    }
    for cell, premium in zip(rows[2:], premiums):
        out[cell] = wacc + premium
    return out


def _asset_rate_cells() -> list[str]:
    _, block = cells.ref("wacc.asset_rates")
    col, first, _, last = range_boundaries(block)
    return [f"{get_column_letter(col)}{r}" for r in range(first, last + 1)]


def _num(node: Any) -> float:
    """A filled or overridden Val as a float. Anything else is the sheet's blank, which is 0."""
    if isinstance(node, dict) and node.get("status") in ("filled", "overridden") and node.get("value") is not None:
        return float(node["value"])
    return 0.0


def _at(tree: Any, path: str) -> Any:
    node = tree
    for part in path.split("."):
        if not isinstance(node, dict):
            return None
        node = node.get(part)
    return node


def inputs_from_state(state) -> dict[str, float]:
    """Numbers the sheet will actually see: filled and overridden only."""
    w = state.wacc or {}
    selected = (state.comparables or {}).get("selected") or {}
    premiums = []
    for key, group in POLICY_FIELDS:
        if group is None:
            continue
        premiums.append(_num(_at(w, f"policy.{group}.{key}")))
    return {
        "rf_pct": _num(_at(w, "rf")),
        "erp_pct": _num(_at(w, "erp")),
        "size": _num(_at(w, "size_premium")),
        "crp1": _num(_at(w, "crp.currency1")),
        "crp2": _num(_at(w, "crp.currency2")),
        "share1": _num(_at(w, "billing.shares.currency1")),
        "share2": _num(_at(w, "billing.shares.currency2")),
        "inf1_pct": _num(_at(w, "irp.currency1")),
        "inf2_pct": _num(_at(w, "irp.currency2")),
        "addon": _num(_at(w, "kd_addon")),
        "csrp": _num(_at(w, "csrp")),
        "beta_u": _num(_at(selected, "unlevered_beta")),
        "de": _num(_at(selected, "de")),
        "tax": _num(_at(state.dcf or {}, "tax_rate")),
        "nwc_w": _num(_at(w, "policy.nwc_debt_weight")),
        "fa_w": _num(_at(w, "policy.fixed_assets_debt_weight")),
        "premiums": premiums,
    }


READBACK_TO_CHAIN = {"!".join(cells.ref(name)): key for name, key in (
    ("wacc_us.relevered_beta", "relevered"), ("wacc_us.base_ke", "base_ke"), ("wacc_us.crp", "crp"),
    ("wacc_us.irp", "irp"), ("wacc_us.ke", "ke"), ("wacc_us.kd", "kd"), ("wacc_us.kd_post_tax", "kd_post"),
    ("wacc_us.wacc", "wacc"), ("wacc_us.long_term_growth", "growth"))}


def compare_readback(state, readback: dict) -> list[dict]:
    """Python chain against calc.py. A cell calc.py cannot evaluate is reported, not treated as zero."""
    raw = inputs_from_state(state)
    premiums = raw.pop("premiums")
    nwc_w, fa_w = raw.pop("nwc_w"), raw.pop("fa_w")
    result = chain(**raw)
    assets = asset_rates(result, nwc_w, fa_w, premiums)
    checks = []
    failed = []
    reported = []
    for cell, key in READBACK_TO_CHAIN.items():
        got = readback.get(cell)
        if isinstance(got, dict):
            reported.append(cell)
            continue
        if got is None:
            reported.append(cell)
            continue
        if abs(float(got) - result[key]) > 1e-9:
            failed.append(f"{cell} template {got} python {result[key]}")
    rates_sheet = cells.sheet("wacc.asset_rates")
    for cell in _asset_rate_cells():
        key = f"{rates_sheet}!{cell}"
        got = readback.get(key)
        if isinstance(got, dict) or got is None:
            reported.append(key)
            continue
        if abs(float(got) - assets[cell]) > 1e-9:
            failed.append(f"{key} template {got} python {assets[cell]}")
    checks.append({
        "id": "wacc:template_link",
        "name": "Python Ke and WACC match the template read-back",
        "status": "fail" if failed else "pass",
        "message": "; ".join(failed) if failed else "within 1e-9",
        "python": {"ke": result["ke"], "wacc": result["wacc"]},
    })
    if reported:
        checks.append({
            "id": "wacc:unevaluated",
            "name": "Read-back cells calc.py could not evaluate",
            "status": "warn",
            "message": ", ".join(reported),
        })
    return checks
