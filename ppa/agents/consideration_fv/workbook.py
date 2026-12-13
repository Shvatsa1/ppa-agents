"""Cells this agent contributes. Only filled and overridden values are written."""
from __future__ import annotations

from ppa.excel.contributions import CellWrite


def model_writes(state) -> list:
    fv = getattr(state, "consideration_fv", None) or {}
    if not isinstance(fv, dict):
        return []
    cells = fv.get("cells") or {}
    out = []
    for key, row in cells.items():
        if not isinstance(row, dict):
            continue
        val = row.get("value") or {}
        if val.get("status") not in ("filled", "overridden") or val.get("value") is None:
            continue
        sheet, cell = row.get("sheet"), row.get("cell")
        if not sheet or not cell:
            if isinstance(key, str) and "!" in key:
                sheet, cell = key.split("!", 1)
            else:
                continue
        out.append(CellWrite(
            sheet=sheet, cell=cell, value=val.get("value"),
            number_format=row.get("number_format"),
            agent="consideration_fv",
            state_path="consideration_fv.cells." + str(key),
            status=val.get("status") or "filled",
            sources=tuple(val.get("sources") or ()),
        ))
    return out
