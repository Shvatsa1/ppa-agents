"""Cells the DCF agent contributes. Suggested and pending values are not written."""
from __future__ import annotations

from ppa.excel.contributions import CellWrite
from ppa.excel import cells

_WRITE = ("filled", "overridden")


def model_writes(state) -> list:
    raw = getattr(state, "dcf", None) or {}
    if not isinstance(raw, dict):
        return []
    writes: list[CellWrite] = []
    _rate(writes, raw.get("tax_rate"), *cells.ref("dcf.tax_rate"), "dcf.tax_rate")
    _rate(writes, _irr_value(raw.get("irr")), *cells.ref("dcf.irr"), "dcf.irr.value")
    _loss(writes, raw.get("opening_tax_loss"))
    _adjustments(writes, raw)
    return writes


def _rate(writes: list, node, sheet: str, cell: str, path: str) -> None:
    if _status(node) not in _WRITE:
        return
    number = _number(node)
    if number is None:
        return
    writes.append(CellWrite(sheet, cell, number, agent="dcf", state_path=path, status=_status(node)))


def _loss(writes: list, node) -> None:
    if _status(node) not in _WRITE:
        return
    number = _number(node)
    if number is None:
        return
    writes.append(CellWrite(
        *cells.ref("dcf.opening_tax_loss"), number, agent="dcf", state_path="dcf.opening_tax_loss", status=_status(node)))


def _adjustments(writes: list, raw: dict) -> None:
    chosen: dict[str, tuple] = {}
    for row in raw.get("adjustments") or []:
        if not isinstance(row, dict) or row.get("status") not in _WRITE:
            continue
        for period, val in (row.get("by_period") or {}).items():
            column = val.get("column") if isinstance(val, dict) else None
            number = _number(val)
            if not column or number is None:
                continue
            cell = f"{column}{row.get('row')}"
            chosen[cell] = (number, row.get("status") or "filled")
    for cell, val in (raw.get("adjustment_cells") or {}).items():
        if _status(val) != "overridden":
            continue
        number = _number(val)
        if number is None:
            continue
        chosen[str(cell)] = (number, "overridden")
    for cell, (number, status) in sorted(chosen.items()):
        writes.append(CellWrite(
            cells.sheet("dcf.adjustments"), cell, number, agent="dcf", state_path=f"dcf.adjustment_cells.{cell}", status=status))


def _irr_value(node):
    """The rate, whether it sits on irr.value or the whole irr node was replaced by an override."""
    if not isinstance(node, dict):
        return None
    inner = node.get("value")
    if isinstance(inner, dict) and _status(inner) in _WRITE:
        return inner
    if _status(node) in _WRITE and _number(node) is not None and "method" not in node:
        return node
    return None


def _status(node) -> str | None:
    if isinstance(node, dict):
        return node.get("status")
    if hasattr(node, "status"):
        return node.status
    return None


def _number(node) -> float | None:
    if isinstance(node, dict):
        raw = node.get("value")
    elif hasattr(node, "value") and hasattr(node, "set_by"):
        raw = node.value
    else:
        raw = node
    if isinstance(raw, bool) or raw is None:
        return None
    if isinstance(raw, (int, float)):
        return float(raw)
    return None
