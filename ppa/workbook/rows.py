"""Add rows to a sheet as desktop Excel does: everything below moves down and every formula follows.

openpyxl moves cells but not the references to them, so the references are moved here. Formulas are read with a
tokenizer: text inside quotes and names that only look like addresses are left alone.
"""
from __future__ import annotations

import copy
import re

from openpyxl.formatting.formatting import ConditionalFormattingList
from openpyxl.formula.tokenizer import Token, Tokenizer
from openpyxl.worksheet.cell_range import CellRange, MultiCellRange

LAST_ROW = 1048576
_PART = re.compile(r"(\$?)([A-Za-z]{1,3})?(\$?)(\d+)?")


class RowsInUse(ValueError):
    """A formula reads a row that was to be deleted."""


def shift_span(r1: int, r2: int, at: int, n: int) -> tuple[int, int]:
    """Where rows r1..r2 end up when n rows are inserted before `at` (n > 0), or -n rows from `at` are deleted."""
    if n > 0:
        if r1 >= at:
            return min(r1 + n, LAST_ROW), min(r2 + n, LAST_ROW)
        return (r1, min(r2 + n, LAST_ROW)) if r2 >= at else (r1, r2)
    end = at - n - 1                                  # last deleted row
    if r1 >= at and r2 <= end:
        raise RowsInUse("Another formula uses this row.")
    return (r1 if r1 < at else at if r1 <= end else r1 + n), (r2 if r2 < at else at - 1 if r2 <= end else r2 + n)


def shift_address(addr: str, at: int, n: int) -> str:
    parts = addr.split(":")
    found = [_PART.fullmatch(p) for p in parts]
    if len(parts) > 2 or not all(found) or not all(m.group(4) for m in found):
        return addr                                   # a name, or whole columns (A:C), which rows do not move
    rows = [int(m.group(4)) for m in found]
    new_lo, new_hi = shift_span(min(rows), max(rows), at, n)
    out = []
    for m, r in zip(found, rows):
        dollar = m.group(3) if m.group(2) else m.group(1) or m.group(3)
        column = f"{m.group(1)}{m.group(2)}" if m.group(2) else ""
        out.append(f"{column}{dollar}{new_lo if r == min(rows) else new_hi}")
    return ":".join(out)


def sheet_of(prefix: str) -> str:
    return prefix[1:-1].replace("''", "'") if prefix.startswith("'") else prefix


def shift_formula(text: str, on_sheet: str, sheet: str, at: int, n: int) -> str:
    """`text` as it reads after rows of `sheet` move. `on_sheet` is the sheet the formula is on."""
    target = sheet.casefold()
    if on_sheet.casefold() != target and target.replace("'", "''") not in text.casefold():
        return text
    tok, changed = Tokenizer(text), False
    for t in tok.items:
        if t.type != Token.OPERAND or t.subtype != Token.RANGE:
            continue
        prefix, bang, addr = t.value.rpartition("!")
        if (sheet_of(prefix) if bang else on_sheet).casefold() != target:
            continue
        new = prefix + bang + shift_address(addr, at, n)
        if new != t.value:
            t.value, changed = new, True
    return "=" + "".join(t.value for t in tok.items) if changed else text


def _bare(text, on_sheet: str, sheet: str, at: int, n: int):
    """A formula stored without its equals sign (validation lists, conditional formats, defined names)."""
    if not isinstance(text, str) or not text or text.startswith('"'):
        return text
    return shift_formula("=" + text.lstrip("="), on_sheet, sheet, at, n)[0 if text.startswith("=") else 1:]


def _ranges(ranges, at: int, n: int) -> str:
    out = []
    for r in getattr(ranges, "ranges", ranges):
        try:
            lo, hi = shift_span(r.min_row, r.max_row, at, n)
        except RowsInUse:
            continue
        out.append(CellRange(min_col=r.min_col, max_col=r.max_col, min_row=lo, max_row=hi).coord)
    return " ".join(out)


def _move(wb, sheet: str, at: int, n: int) -> None:
    ws = wb[sheet]
    dropped = range(at, at - n) if n < 0 else range(0)
    # formulas first: a refused delete must leave the workbook as it was
    moved = []
    for other in wb.worksheets:
        for (row, _), cell in other._cells.items():
            if isinstance(cell.value, str) and cell.value.startswith("=") and not (other is ws and row in dropped):
                new = shift_formula(cell.value, other.title, ws.title, at, n)
                if new != cell.value:
                    moved.append((cell, new))
    for cell, new in moved:
        cell.value = new

    cells = {}
    for (row, col), cell in ws._cells.items():
        if row in dropped:
            continue
        if row >= at:
            row += n
            cell.row = row
            if getattr(cell, "hyperlink", None) is not None:
                cell.hyperlink.ref = cell.coordinate
        cells[(row, col)] = cell
    ws._cells = cells
    dims = {}
    for row, dim in list(ws.row_dimensions.items()):
        if row in dropped:
            continue
        if row >= at:
            row += n
            dim.index = row
        dims[row] = dim
    ws.row_dimensions.clear()
    ws.row_dimensions.update(dims)

    for m in list(ws.merged_cells.ranges):
        lo, hi = shift_span(m.min_row, m.max_row, at, n)
        ws.merged_cells.ranges.discard(m) if hasattr(ws.merged_cells.ranges, "discard") else ws.merged_cells.ranges.remove(m)
        m.min_row, m.max_row = (lo, hi) if hi >= m.min_row else (lo, hi)
        ws.merged_cells.ranges.add(m) if hasattr(ws.merged_cells.ranges, "add") else ws.merged_cells.ranges.append(m)
    for other in wb.worksheets:
        for dv in other.data_validations.dataValidation:
            dv.formula1 = _bare(dv.formula1, other.title, ws.title, at, n)
            dv.formula2 = _bare(dv.formula2, other.title, ws.title, at, n)
            if other is ws:
                dv.sqref = MultiCellRange(_ranges(dv.sqref, at, n))
        if len(other.conditional_formatting):
            formats = ConditionalFormattingList()
            for block in other.conditional_formatting:
                where = _ranges(block.sqref, at, n) if other is ws else str(block.sqref)
                for rule in block.rules:
                    rule.formula = [_bare(f, other.title, ws.title, at, n) for f in rule.formula]
                    if where:
                        formats.add(where, rule)
            other.conditional_formatting = formats
        for name in other.defined_names.values():
            name.attr_text = _bare(name.attr_text, other.title, ws.title, at, n)
    for name in wb.defined_names.values():
        name.attr_text = _bare(name.attr_text, "", ws.title, at, n)
    if ws.auto_filter.ref:
        ws.auto_filter.ref = shift_address(ws.auto_filter.ref, at, n)
    if ws.freeze_panes:
        cell = _PART.fullmatch(ws.freeze_panes)
        if cell and cell.group(4) and int(cell.group(4)) > at:          # the new row is above the frozen line
            ws.freeze_panes = f"{cell.group(2)}{int(cell.group(4)) + n}"


def insert_rows(wb, sheet: str, at: int, n: int = 1) -> None:
    """Insert n blank rows before row `at`, formatted as the row above."""
    _move(wb, sheet, at, n)
    ws = wb[sheet]
    if at == 1:
        return
    styles = [(col, cell._style) for (row, col), cell in ws._cells.items() if row == at - 1 and cell.has_style]
    height = ws.row_dimensions[at - 1].height if at - 1 in ws.row_dimensions else None
    for row in range(at, at + n):
        for col, style in styles:
            ws.cell(row, col)._style = copy.copy(style)
        if height:
            ws.row_dimensions[row].height = height


def delete_rows(wb, sheet: str, at: int, n: int = 1) -> None:
    """Delete n rows from row `at`. Raises RowsInUse, changing nothing, when a formula reads only those rows."""
    _move(wb, sheet, at, -n)
