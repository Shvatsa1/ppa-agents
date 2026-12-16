"""Apply each agent's cell writes to a model workbook, and list what is still unfilled.

`apply` checks ownership and the template (not the output) before it writes. A formula already
written earlier in the same export is left alone by that check, because the template cell is still
empty. Suggested and pending values are not written: the cell stays as the template has it, and
the pending list names it.
"""
from __future__ import annotations

import json
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any

from openpyxl.utils import coordinate_to_tuple, get_column_letter

from ppa.excel.ownership import AGENT_FORMULA_CELLS, OWNERSHIP, STATEMENT_RANGES, VARIABLE


@dataclass(frozen=True)
class CellWrite:
    sheet: str
    cell: str
    value: float | int | str | None = None
    rows: list[list] | None = None
    formula: str | None = None
    number_format: str | None = None
    agent: str = ""
    state_path: str = ""
    status: str = "filled"
    sources: tuple = ()


@dataclass
class ApplyReport:
    written: list[dict] = field(default_factory=list)
    refused_not_owned: list[str] = field(default_factory=list)
    refused_formula: list[str] = field(default_factory=list)
    skipped_status: list[str] = field(default_factory=list)


def owner(sheet: str, cell: str) -> str | None:
    return OWNERSHIP.get((sheet, cell))


def _expand(write: CellWrite) -> list[tuple[str, Any, str | None]]:
    if write.rows:
        r0, c0 = coordinate_to_tuple(write.cell)
        out = []
        for i, row in enumerate(write.rows):
            for j, val in enumerate(row):
                out.append((f"{get_column_letter(c0 + j)}{r0 + i}", val, None))
        return out
    return [(write.cell, write.value, write.formula)]


def _template_value(template_wb, sheet: str, cell: str):
    if sheet not in template_wb.sheetnames:
        return None
    return template_wb[sheet][cell].value


def _is_formula(value) -> bool:
    return isinstance(value, str) and value.startswith("=")


def _where(sheet: str, cell: str) -> str:
    return f"{sheet}!{cell}"


def apply(wb, writes: list[CellWrite], template_wb) -> ApplyReport:
    """Write filled and overridden cells. Refusals are reported; nothing is written for a refused cell."""
    report = ApplyReport()
    for write in writes:
        targets = _expand(write)
        owned_ok = True
        formula_ok = True
        for cell, _val, formula in targets:
            if owner(write.sheet, cell) != write.agent:
                report.refused_not_owned.append(_where(write.sheet, cell))
                owned_ok = False
                continue
            template_value = _template_value(template_wb, write.sheet, cell)
            listed = (write.sheet, cell) in AGENT_FORMULA_CELLS
            if _is_formula(template_value):
                report.refused_formula.append(_where(write.sheet, cell))
                formula_ok = False
            elif formula and not (listed and template_value in (None, "")):
                report.refused_formula.append(_where(write.sheet, cell))
                formula_ok = False
        if not owned_ok or not formula_ok:
            continue
        if write.status not in ("filled", "overridden"):
            report.skipped_status.append(_where(write.sheet, write.cell))
            continue
        ws = wb[write.sheet]
        for cell, val, formula in targets:
            target = ws[cell]
            if formula:
                target.value = formula if formula.startswith("=") else "=" + formula
            else:
                target.value = val
            if write.number_format:
                target.number_format = write.number_format
            report.written.append({
                "sheet": write.sheet, "cell": cell,
                "value": target.value, "agent": write.agent,
                "state_path": write.state_path, "sources": list(write.sources),
            })
    return report


def _label(template_wb, sheet: str, cell: str):
    if sheet != "Inputs_v2" or "Inputs_v2" not in template_wb.sheetnames:
        return None
    row = coordinate_to_tuple(cell)[0]
    label = template_wb["Inputs_v2"].cell(row, 2).value
    return label if isinstance(label, str) and label.strip() else None


def _pending_sort(row: dict):
    cell = row["cell"] or ""
    if ":" in cell:
        return (row["sheet"], (10**9, 0))
    return (row["sheet"], coordinate_to_tuple(cell))


def pending_inputs(template_wb, written: set[tuple[str, str]]) -> list[dict]:
    """Inputs_v2 cells and each agent's fixed cells that this export did not write.

    Includes template zeros and ones. Variable tables (the peer block, the order-book block,
    the attrition grid) and Data Entry's statement copies are owned as one range and are not
    listed cell by cell. A statement sheet Data Entry wrote nothing to is one line.
    """
    out = []
    for (sheet, cell), agent in OWNERSHIP.items():
        if (sheet, cell) in VARIABLE or (sheet, cell) in written:
            continue
        value = _template_value(template_wb, sheet, cell)
        if _is_formula(value):
            continue
        out.append({
            "sheet": sheet, "cell": cell, "agent": agent,
            "label": _label(template_wb, sheet, cell), "template_value": value,
        })
    written_sheets = {sheet for sheet, _cell in written}
    names = set(getattr(template_wb, "sheetnames", ()) or ())
    for sheet, rng in STATEMENT_RANGES:
        if sheet in written_sheets or sheet not in names:
            continue
        out.append({
            "sheet": sheet, "cell": rng, "agent": "data_entry",
            "label": None, "template_value": None,
        })
    out.sort(key=_pending_sort)
    return out


def excel_serial(d: date) -> int:
    return (d - date(1899, 12, 30)).days


def _norm(value):
    if isinstance(value, datetime):
        return excel_serial(value.date())
    if isinstance(value, date):
        return excel_serial(value)
    if isinstance(value, str):
        return value.strip()
    return value


def same_value(left, right) -> bool:
    a, b = _norm(left), _norm(right)
    if isinstance(a, bool) or isinstance(b, bool):
        return a == b
    if isinstance(a, (int, float)) and isinstance(b, (int, float)):
        return abs(float(a) - float(b)) <= 1e-6 * max(1.0, abs(float(b)))
    return a == b


def _iso_date(value) -> str | None:
    if isinstance(value, datetime):
        return value.date().isoformat()
    if isinstance(value, date):
        return value.isoformat()
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return (date(1899, 12, 30) + timedelta(days=int(value))).isoformat()
    if isinstance(value, str) and value.strip():
        return value.strip()
    return None


def _force(state, path: str, value) -> None:
    """Set a path, replacing an earlier override. Upload is the consultant's latest word."""
    parts = path.split(".")
    obj: Any = state
    for part in parts[:-1]:
        nxt = obj.get(part) if isinstance(obj, dict) else getattr(obj, part)
        if nxt is None:
            nxt = {}
            if isinstance(obj, dict):
                obj[part] = nxt
            else:
                setattr(obj, part, nxt)
        obj = nxt
    last = parts[-1]
    if isinstance(obj, dict):
        obj[last] = value
    else:
        setattr(obj, last, value)


def _override_value(path: str, raw):
    if path == "deal.valuation_date":
        return _iso_date(raw)
    if path == "deal.fiscal_year_end":
        iso = _iso_date(raw)
        if iso and len(iso) >= 10:
            return iso[5:10]
        return None
    if path.startswith("deal."):
        return "" if raw is None else str(raw)
    return {
        "value": raw, "status": "overridden", "set_by": "user:analyst",
        "sources": [],
    }


def record_model_overrides(state, workbook: Path, inputs_path: Path | None, user: str = "analyst") -> list[str]:
    """Where a re-uploaded model differs from the last export, store an override at that cell's state path.

    Cells with no state path (FSA copies, attrition rows) are left to the agent that reads the file.
    """
    if inputs_path is None or not inputs_path.is_file() or not workbook.is_file():
        return []
    try:
        recorded = json.loads(inputs_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    from openpyxl import load_workbook
    wb = load_workbook(workbook, data_only=False)
    changed: list[str] = []
    try:
        for rec in recorded.get("cells") or []:
            sheet, cell = rec.get("sheet"), rec.get("cell")
            path = rec.get("state_path") or ""
            if not sheet or not cell or not path or sheet not in wb.sheetnames:
                continue
            if owner(sheet, cell) is None:
                continue
            current = wb[sheet][cell].value
            if _is_formula(current) or same_value(current, rec.get("value")):
                continue
            value = _override_value(path, current)
            if value is None:
                continue
            if isinstance(value, dict):
                value["set_by"] = f"user:{user}"
                value["sources"] = [{"file": workbook.name, "cell": f"{sheet}!{cell}"}]
            _force(state, path, value)
            changed.append(path)
    finally:
        wb.close()
    return changed
