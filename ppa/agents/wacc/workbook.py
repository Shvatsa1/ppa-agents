"""Deal state to the input cells spec 04 owns. Suggested and pending values are not written."""
from __future__ import annotations

from ppa.excel.contributions import CellWrite

_RATE_DECIMAL = "0.00%"
_PERCENT_POINTS = "0.00"
_AMOUNT = "#,##0.00"


def _filled(node) -> tuple[object, str] | None:
    if not isinstance(node, dict):
        return None
    if node.get("status") not in ("filled", "overridden"):
        return None
    if node.get("value") is None:
        return None
    return node["value"], node["status"]


def _one(writes, sheet, cell, node, path, number_format=None):
    got = _filled(node)
    if got is None:
        return
    value, status = got
    writes.append(CellWrite(
        sheet, cell, value, number_format=number_format, agent="wacc",
        state_path=path, status=status))


def model_writes(state) -> list:
    w = state.wacc if isinstance(getattr(state, "wacc", None), dict) else {}
    if not w:
        return []
    writes: list[CellWrite] = []
    _one(writes, "Rf_US", "K16680", w.get("rf"), "wacc.rf", _PERCENT_POINTS)
    tenors = w.get("rf_tenors") or {}
    for series, cell in (("DGS1", "G16693"), ("DGS2", "G16694"), ("DGS3", "G16695")):
        _one(writes, "Rf_US", cell, tenors.get(series), f"wacc.rf_tenors.{series}", _PERCENT_POINTS)
    _one(writes, "ERP", "D9", w.get("erp"), "wacc.erp", _PERCENT_POINTS)
    _one(writes, "Size Premium", "T11", w.get("size_premium"), "wacc.size_premium", _RATE_DECIMAL)
    crp = w.get("crp") or {}
    _one(writes, "CRP", "F159", crp.get("currency1"), "wacc.crp.currency1", _RATE_DECIMAL)
    _one(writes, "CRP", "F72", crp.get("currency2"), "wacc.crp.currency2", _RATE_DECIMAL)
    irp = w.get("irp") or {}
    _one(writes, "IRP", "DL189", irp.get("currency1"), "wacc.irp.currency1", _PERCENT_POINTS)
    _one(writes, "IRP", "DK3996", irp.get("currency2"), "wacc.irp.currency2", _PERCENT_POINTS)
    _one(writes, "WACC_US", "K5", w.get("kd_addon"), "wacc.kd_addon", _RATE_DECIMAL)
    _one(writes, "Inputs_v2", "C113", w.get("csrp"), "wacc.csrp", _RATE_DECIMAL)
    shares = (w.get("billing") or {}).get("shares") or {}
    _one(writes, "Inputs_v2", "C114", shares.get("currency1"), "wacc.billing.shares.currency1", _RATE_DECIMAL)
    _one(writes, "Inputs_v2", "C115", shares.get("currency2"), "wacc.billing.shares.currency2", _RATE_DECIMAL)
    latest = (w.get("billing") or {}).get("latest_fy") or {}
    _one(writes, "WACC_US", "K18", latest.get("geo1"), "wacc.billing.latest_fy.geo1", _AMOUNT)
    _one(writes, "WACC_US", "K19", latest.get("geo2"), "wacc.billing.latest_fy.geo2", _AMOUNT)
    periods = list((w.get("billing") or {}).get("periods") or [])[:3]
    geos = (w.get("billing") or {}).get("geographies") or {}
    columns = ["K", "L", "M"]
    for index, key in enumerate(("1", "2", "3")):
        geo = geos.get(key) or {}
        row = 34 + index
        _one(writes, "WACC_US", f"J{row}", geo.get("name"), f"wacc.billing.geographies.{key}.name")
        by_period = geo.get("by_period") or {}
        for col, period in zip(columns, periods):
            _one(writes, "WACC_US", f"{col}{row}", by_period.get(str(period)),
                 f"wacc.billing.geographies.{key}.by_period.{period}", _AMOUNT)
    policy = w.get("policy") or {}
    _one(writes, "Inputs_v2", "D67", policy.get("nwc_debt_weight"), "wacc.policy.nwc_debt_weight", _RATE_DECIMAL)
    _one(writes, "Inputs_v2", "D68", policy.get("fixed_assets_debt_weight"),
         "wacc.policy.fixed_assets_debt_weight", _RATE_DECIMAL)
    premiums = policy.get("premium_over_wacc") or {}
    for row, key in ((69, "customer_contracts"), (70, "customer_relationships"), (71, "brand"),
                     (72, "software"), (73, "non_compete"), (74, "assembled_workforce"), (75, "goodwill")):
        _one(writes, "Inputs_v2", f"D{row}", premiums.get(key),
             f"wacc.policy.premium_over_wacc.{key}", _RATE_DECIMAL)
    return writes
