"""Deal state to the input cells spec 04 owns. Suggested and pending values are not written."""
from __future__ import annotations

from ppa.excel.contributions import CellWrite
from openpyxl.utils import get_column_letter, range_boundaries

from ppa.excel import cells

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
    _one(writes, *cells.ref("wacc.rf"), w.get("rf"), "wacc.rf", _PERCENT_POINTS)
    tenors = w.get("rf_tenors") or {}
    for series, name in (("DGS1", "wacc.rf_tenor1"), ("DGS2", "wacc.rf_tenor2"), ("DGS3", "wacc.rf_tenor3")):
        _one(writes, *cells.ref(name), tenors.get(series), f"wacc.rf_tenors.{series}", _PERCENT_POINTS)
    _one(writes, *cells.ref("wacc.erp"), w.get("erp"), "wacc.erp", _PERCENT_POINTS)
    _one(writes, *cells.ref("wacc.size_premium"), w.get("size_premium"), "wacc.size_premium", _RATE_DECIMAL)
    crp = w.get("crp") or {}
    _one(writes, *cells.ref("wacc.crp_currency1"), crp.get("currency1"), "wacc.crp.currency1", _RATE_DECIMAL)
    _one(writes, *cells.ref("wacc.crp_currency2"), crp.get("currency2"), "wacc.crp.currency2", _RATE_DECIMAL)
    irp = w.get("irp") or {}
    _one(writes, *cells.ref("wacc.irp_currency1"), irp.get("currency1"), "wacc.irp.currency1", _PERCENT_POINTS)
    _one(writes, *cells.ref("wacc.irp_currency2"), irp.get("currency2"), "wacc.irp.currency2", _PERCENT_POINTS)
    _one(writes, *cells.ref("wacc.kd_addon"), w.get("kd_addon"), "wacc.kd_addon", _RATE_DECIMAL)
    _one(writes, *cells.ref("wacc.csrp"), w.get("csrp"), "wacc.csrp", _RATE_DECIMAL)
    shares = (w.get("billing") or {}).get("shares") or {}
    _one(writes, *cells.ref("wacc.billing_share1"), shares.get("currency1"), "wacc.billing.shares.currency1", _RATE_DECIMAL)
    _one(writes, *cells.ref("wacc.billing_share2"), shares.get("currency2"), "wacc.billing.shares.currency2", _RATE_DECIMAL)
    latest = (w.get("billing") or {}).get("latest_fy") or {}
    _one(writes, *cells.ref("wacc.billing_geo1"), latest.get("geo1"), "wacc.billing.latest_fy.geo1", _AMOUNT)
    _one(writes, *cells.ref("wacc.billing_geo2"), latest.get("geo2"), "wacc.billing.latest_fy.geo2", _AMOUNT)
    periods = list((w.get("billing") or {}).get("periods") or [])[:3]
    geos = (w.get("billing") or {}).get("geographies") or {}
    geo_sheet, geo_block = cells.ref("wacc.geography_table")      # J34:M36: name, then one column a period
    first_col, first_row, last_col, _ = range_boundaries(geo_block)
    columns = [get_column_letter(c) for c in range(first_col + 1, last_col + 1)]
    for index, key in enumerate(("1", "2", "3")):
        geo = geos.get(key) or {}
        row = first_row + index
        _one(writes, geo_sheet, f"{get_column_letter(first_col)}{row}", geo.get("name"), f"wacc.billing.geographies.{key}.name")
        by_period = geo.get("by_period") or {}
        for col, period in zip(columns, periods):
            _one(writes, geo_sheet, f"{col}{row}", by_period.get(str(period)),
                 f"wacc.billing.geographies.{key}.by_period.{period}", _AMOUNT)
    policy = w.get("policy") or {}
    _one(writes, *cells.ref("wacc.nwc_debt_weight"), policy.get("nwc_debt_weight"), "wacc.policy.nwc_debt_weight", _RATE_DECIMAL)
    _one(writes, *cells.ref("wacc.fixed_assets_debt_weight"), policy.get("fixed_assets_debt_weight"),
         "wacc.policy.fixed_assets_debt_weight", _RATE_DECIMAL)
    premiums = policy.get("premium_over_wacc") or {}
    w_sheet, w_block = cells.ref("wacc.debt_weights")             # D67 NWC, D68 fixed assets, then the premiums
    w_col, w_row, _, _ = range_boundaries(w_block)
    for offset, key in enumerate(("customer_contracts", "customer_relationships", "brand", "software", "non_compete",
                                  "assembled_workforce", "goodwill"), start=2):
        _one(writes, w_sheet, f"{get_column_letter(w_col)}{w_row + offset}", premiums.get(key),
             f"wacc.policy.premium_over_wacc.{key}", _RATE_DECIMAL)
    return writes
