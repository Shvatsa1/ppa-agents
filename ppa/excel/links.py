"""Cells that feed a formula, for the IRR precondition and the goodwill pending list.

`attrition_cr.pending_upstream` classifies error cells on one sheet. `unfilled_upstream` is the
same walk aimed at one target cell: which of its input cells are still blank. A zero is a value
(the DCF adjustment cells hold 0). Only None and an empty string count as blank.
"""
from __future__ import annotations

from ppa.excel import cells

# Inputs_v2 shows these from GT's supporting WACC tab, which is blank in the template: the same lines of WACC_US.
# Keys are WACC tab cells (laid out as WACC_US); values are the WACC_US lines in template_cells.yaml.
WACC_LINES = {k: cells.cell(v) for k, v in {
    "C16": "wacc_us.erp", "C18": "wacc_us.csrp", "C19": "wacc_us.crp", "C22": "wacc_us.ke",
    "C24": "wacc_us.kd", "C26": "wacc_us.kd_post_tax"}.items()}


def read_wacc_us(wb) -> None:
    """Point Inputs_v2's cost of capital lines at WACC_US while the WACC tab is blank. Running it twice is safe."""
    if not {"WACC", "WACC_US", "Inputs_v2"} <= set(wb.sheetnames):
        return
    for (_, col), cell in list(wb["Inputs_v2"]._cells.items()):
        if col == 3 and isinstance(cell.value, str) and cell.value.startswith("=WACC!"):
            line = cell.value[6:].replace("$", "")
            if line in WACC_LINES and wb["WACC"][line].value is None:
                cell.value = f"=WACC_US!{WACC_LINES[line]}"

import re
from typing import Any

from openpyxl.utils import column_index_from_string, coordinate_to_tuple, get_column_letter

# Same shape as attrition_cr._refs. Quoted text is stripped before the search so a label
# that looks like a cell is not followed.
_REF = re.compile(
    r"(?:(?:'((?:[^']|'')+)'|([A-Za-z_][\w\.]*))!)?\$?([A-Z]{1,3})\$?(\d+)"
    r"(?::\$?([A-Z]{1,3})\$?(\d+))?"
)
_RANGE_CAP = 2000
_DEPTH_CAP = 60


def iter_refs(formula: str, sheet: str):
    """Every cell a formula mentions, on its own sheet when the reference has none."""
    text = re.sub(r'"(?:[^"]|"")*"', '""', formula)
    for m in _REF.finditer(text):
        sh = (m.group(1) or "").replace("''", "'") or m.group(2) or sheet
        c1, r1 = column_index_from_string(m.group(3)), int(m.group(4))
        if m.group(5):
            c2, r2 = column_index_from_string(m.group(5)), int(m.group(6))
        else:
            c2, r2 = c1, r1
        if (abs(r2 - r1) + 1) * (abs(c2 - c1) + 1) > _RANGE_CAP:
            continue
        for r in range(min(r1, r2), max(r1, r2) + 1):
            for c in range(min(c1, c2), max(c1, c2) + 1):
                yield sh, r, c


def _formula(wb, sheet: str, row: int, col: int) -> str | None:
    if sheet not in wb.sheetnames:
        return None
    cell = wb[sheet]._cells.get((row, col))
    value = cell.value if cell is not None else None
    if isinstance(value, str) and value.startswith("="):
        return value
    return None


def _stored(wb, values: dict, sheet: str, row: int, col: int):
    """The constant in the cell. A calculated cache wins when it has this cell; otherwise the workbook."""
    sheet_values = values.get(sheet) if values else None
    if sheet_values is not None and (row, col) in sheet_values:
        return sheet_values[(row, col)]
    if sheet not in wb.sheetnames:
        return None
    cell = wb[sheet]._cells.get((row, col))
    return cell.value if cell is not None else None


def _walk(wb, sheet: str, cell: str, *, limit: int = 20000):
    """Non-formula cells in the precedent tree of `sheet!cell`, as (sheet, row, col).

    The second return is True when the walk stopped early.
    """
    row, col = coordinate_to_tuple(cell)
    seen: set[tuple[str, int, int]] = set()
    inputs: list[tuple[str, int, int]] = []
    truncated = False

    def visit(sh: str, r: int, c: int, depth: int) -> None:
        nonlocal truncated
        if truncated:
            return
        key = (sh, r, c)
        if key in seen or depth > _DEPTH_CAP:
            return
        if len(seen) >= limit:
            truncated = True
            return
        seen.add(key)
        formula = _formula(wb, sh, r, c)
        if formula is None:
            if sh in wb.sheetnames:
                inputs.append(key)
            return
        for psh, pr, pc in iter_refs(formula, sh):
            visit(psh, pr, pc, depth + 1)

    visit(sheet, row, col, 0)
    return inputs, truncated


def _blank(value) -> bool:
    return value is None or value == ""


def unfilled_upstream(formula_wb, values: dict[str, dict[tuple[int, int], Any]] | None,
                      sheet: str, cell: str, ours: tuple[str, ...] = (), *, limit: int = 20000) -> list[str]:
    """Input cells feeding `sheet!cell` whose value is blank, as 'Sheet!A1'. Sheets in `ours` are skipped."""
    inputs, _truncated = _walk(formula_wb, sheet, cell, limit=limit)
    out: list[str] = []
    for sh, r, c in inputs:
        if sh in ours:
            continue
        if _blank(_stored(formula_wb, values or {}, sh, r, c)):
            out.append(f"{sh}!{get_column_letter(c)}{r}")
    return out


def precedent_report(formula_wb, sheet: str, cell: str, *, limit: int = 20000) -> tuple[set[tuple[str, str]], bool]:
    """Non-formula cells that feed `sheet!cell`, and whether the walk stopped early."""
    inputs, truncated = _walk(formula_wb, sheet, cell, limit=limit)
    return {(sh, f"{get_column_letter(c)}{r}") for sh, r, c in inputs}, truncated


def input_precedents(formula_wb, sheet: str, cell: str, *, limit: int = 20000) -> set[tuple[str, str]]:
    """Every non-formula cell that feeds `sheet!cell`, blank or not, as (sheet, A1)."""
    found, _truncated = precedent_report(formula_wb, sheet, cell, limit=limit)
    return found


def group_pending(pending_rows: list[dict], precedents: set[tuple[str, str]]) -> list[dict]:
    """Pending inputs that sit in `precedents`, grouped by owning agent."""
    buckets: dict[str, list[dict]] = {}
    for row in pending_rows:
        key = (row.get("sheet"), row.get("cell"))
        if key not in precedents:
            continue
        agent = row.get("agent") or ""
        buckets.setdefault(agent, []).append({
            "sheet": row.get("sheet"), "cell": row.get("cell"),
            "label": row.get("label"), "template_value": row.get("template_value"),
        })
    return [{"agent": agent, "cells": cells} for agent, cells in sorted(buckets.items())]
