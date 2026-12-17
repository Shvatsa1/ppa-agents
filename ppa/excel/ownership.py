"""Which agent may write which input cell of GT's model.

The cells and their owners are in config/template_cells.yaml (`owners`), by name. Ranges are expanded to
single cells. A cell has one owner. Formula cells in the template are never owned: Inputs_v2!C149:C153 stay
formulas, and so does every other formula. Variable tables are owned so a block write is legal, and they are
omitted from the pending-inputs list (only their fixed cells appear there).

Data Entry's statement copies are one range per sheet (the FSA periods, columns C-S), the same kind of owned
block as the variable tables. pending_inputs does not list those cells one by one.

The tables are built on first use from the template in use (MODEL_TEMPLATE unless `use_template` names
another), not at import: a template GT has changed must not stop the app from starting. A cell the map
declares that is a formula in that template is left unowned and listed in PROBLEMS.
"""
from __future__ import annotations

import logging
from pathlib import Path

from openpyxl import load_workbook
from openpyxl.utils import coordinate_to_tuple, get_column_letter, range_boundaries

from ppa.excel import cells
from ppa.excel.attrition_cr import MODEL_TEMPLATE

_log = logging.getLogger(__name__)

# Formulas an agent writes into cells the template leaves blank (the peer selection, spec 03).
AGENT_FORMULA_CELLS: set[tuple[str, str]] = {cells.ref("ciq.de"), cells.ref("ciq.beta")}

# Data Entry's statement copies. One range per sheet, omitted from the cell-by-cell pending list.
STATEMENT_RANGES: tuple[tuple[str, str], ...] = (cells.ref("fsa_pl.statement"), cells.ref("fsa_bs.statement"))


def owner(sheet: str, cell: str) -> str | None:
    return OWNERSHIP.get((sheet, cell))


def _expand(a1: str) -> list[str]:
    if ":" not in a1:
        return [a1]
    min_col, min_row, max_col, max_row = range_boundaries(a1)
    return [f"{get_column_letter(c)}{r}"
            for r in range(min_row, max_row + 1)
            for c in range(min_col, max_col + 1)]


def _formula(wb, sheet: str, cell: str) -> bool:
    """True when the template already has a formula. Missing cells are empty, not formulas.
    Looks only at cells openpyxl already loaded, so a wide range does not create thousands of cells."""
    if sheet not in wb.sheetnames:
        raise KeyError(f"template has no sheet {sheet!r} (ownership of {cell})")
    row, col = coordinate_to_tuple(cell)
    existing = wb[sheet]._cells.get((row, col))
    if existing is None:
        return False
    return isinstance(existing.value, str) and existing.value.startswith("=")


def _declared() -> tuple[list[tuple[str, str, str]], list[tuple[str, str, str, bool]]]:
    """(fixed cells, ranges) from the map's `owners`: (sheet, cell, owner) and (sheet, range, owner, variable)."""
    fixed: list[tuple[str, str, str]] = []
    ranges: list[tuple[str, str, str, bool]] = []
    for owner, groups in cells.owners().items():
        for name in groups.get("cells") or []:
            fixed.append((*cells.ref(name), owner))
        for name in groups.get("fixed") or []:
            sheet, a1 = cells.ref(name)
            only = cells.block_rows(name)
            fixed.extend((sheet, c, owner) for c in _expand(a1)
                         if only is None or coordinate_to_tuple(c)[0] in only)
        for name in groups.get("ranges") or []:
            ranges.append((*cells.ref(name), owner, False))
        for name in groups.get("variable") or []:
            ranges.append((*cells.ref(name), owner, True))
    return fixed, ranges


PROBLEMS: list[str] = []


def build(template: Path | str | None = None) -> tuple[dict[tuple[str, str], str], set[tuple[str, str]]]:
    """Owner of each input cell, and the cells of variable tables, for `template` (GT's model by default)."""
    wb = load_workbook(template or MODEL_TEMPLATE, read_only=False, data_only=False)
    problems: list[str] = []
    try:
        owned: dict[tuple[str, str], str] = {}
        variable: set[tuple[str, str]] = set()

        def add(sheet: str, cell: str, owner: str, is_variable: bool, *, required: bool) -> None:
            key = (sheet, cell)
            try:
                formula = _formula(wb, sheet, cell)
            except KeyError as exc:
                problems.append(str(exc))
                return
            if formula:
                if required:
                    problems.append(f"{sheet}!{cell} is a formula in the template and cannot be owned")
                return
            prev = owned.get(key)
            if prev is not None and prev != owner:
                problems.append(f"{sheet}!{cell} is owned by {prev} and {owner}")
                return
            owned[key] = owner
            if is_variable:
                variable.add(key)

        fixed, ranges = _declared()
        for sheet, cell, owner in fixed:
            add(sheet, cell, owner, False, required=True)
        for sheet, a1, owner, is_variable in ranges:
            for cell in _expand(a1):
                add(sheet, cell, owner, is_variable, required=False)
    finally:
        wb.close()
    for p in problems:
        _log.warning("template cell map: %s", p)
    PROBLEMS[:] = problems
    return owned, variable


class _Lazy:
    """A table built from the template on first use."""

    def __init__(self, part: int):
        self._part = part

    def _get(self):
        global _BUILT
        if _BUILT is None:
            _BUILT = build()
        return _BUILT[self._part]

    def __getattr__(self, attr):
        return getattr(self._get(), attr)

    def __contains__(self, key):
        return key in self._get()

    def __getitem__(self, key):
        return self._get()[key]

    def __iter__(self):
        return iter(self._get())

    def __len__(self):
        return len(self._get())


_BUILT: tuple | None = None


def use_template(template: Path | str | None) -> None:
    """Build the tables from this template (the one a case uses) from now on."""
    global _BUILT
    _BUILT = build(template)


OWNERSHIP = _Lazy(0)
VARIABLE = _Lazy(1)
