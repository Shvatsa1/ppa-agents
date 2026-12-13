"""Which agent may write which input cell of GT's model.

Ranges are expanded to single cells. A cell has one owner. Formula cells in the template are never
owned: Inputs_v2!C149:C153 stay formulas, and so does every other formula. Variable tables are owned
so a block write is legal, and they are omitted from the pending-inputs list (only their fixed cells
appear there).

Data Entry's FSA sheets are owned for the value cells on labelled rows (columns C-L, rows 1-150).
The copy in attrition_cr writes those cells directly; they count as written when the copy records them.
"""
from __future__ import annotations

from openpyxl import load_workbook
from openpyxl.utils import coordinate_to_tuple, get_column_letter, range_boundaries

from ppa.excel.attrition_cr import MODEL_TEMPLATE

# Blank in the template. Spec 03 writes a formula here; every other write is a value.
AGENT_FORMULA_CELLS: set[tuple[str, str]] = {("CIQ", "CJ19"), ("CIQ", "CK19")}

# (sheet, cell or range, owner, variable)
_FIXED: list[tuple[str, str, str]] = []
_RANGES: list[tuple[str, str, str, bool]] = []


def _fix(sheet: str, cells: str, owner: str) -> None:
    for part in cells.split():
        _FIXED.append((sheet, part, owner))


def _rng(sheet: str, a1: str, owner: str, variable: bool) -> None:
    _RANGES.append((sheet, a1, owner, variable))


# Deal header. The builder writes these; no agent does.
_fix("Inputs_v2", "C20 C21 C23 C24", "deal")

# Customer relationships: the four inputs, plus the attrition grid it fills (variable).
_fix("Inputs_v2", "C143 C144 C145 C148", "customer_relationships")
_rng("Attrition", "B11:C210", "customer_relationships", True)
_rng("Attrition", "E11:L210", "customer_relationships", True)

# Comparables (spec 03). A3:M200 is the peer table. CJ19 and CK19 are the selection formulas.
_rng("CIQ", "A3:M200", "comparables", True)
_fix("CIQ", "CJ19 CK19", "comparables")

# Cost of capital (spec 04).
_fix("Rf_US", "K16680 G16693 G16694 G16695", "wacc")
_fix("ERP", "D9", "wacc")
_fix("Size Premium", "T11", "wacc")
_fix("CRP", "F159 F72", "wacc")
_fix("IRP", "DL189 DK3996", "wacc")
_fix("WACC_US", "K5 K18 K19 J34 J35 J36 K34 L34 M34 K35 L35 M35 K36 L36 M36", "wacc")
_fix("Inputs_v2", "C113 C114 C115", "wacc")
_rng("Inputs_v2", "D67:D75", "wacc", False)

# Workforce and contributory charges (spec 05).
for _row in (5, 8, 11, 14):
    _fix("Appendix 2", f"B{_row} C{_row} D{_row}", "contributory_assets")
_rng("Inputs_v2", "C95:C110", "contributory_assets", False)

# Customer contracts / order book (spec 06).
_fix("Order book details", "B32", "customer_contracts")
_rng("Order book details", "D5:I200", "customer_contracts", True)

# DCF (spec 07). Odd rows 19-35, columns D-J, are the adjustment lines (template holds 0).
_fix("Inputs_v2", "C55 C118", "dcf")
_fix("DCF", "C93", "dcf")
for _r in range(19, 36, 2):
    _fix("DCF", " ".join(f"{get_column_letter(c)}{_r}" for c in range(4, 11)), "dcf")

# Consideration at fair value (spec 08).
_fix("Inputs_v2", "C81 C82 C85 C125 C157 C158 C159 C163 C164 C165", "consideration_fv")
_rng("Inputs_v2", "C128:C135", "consideration_fv", False)
_fix("Consideration", "C50 C51 C52 F51 F52 D24 D25 D26 D27 D28 D31 D32 D33 D34 "
     "H24 H25 H26 H27 H28 H31 H32 H33 H34", "consideration_fv")
_fix("Operational Leverage", "F7 G7 H7", "consideration_fv")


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


def _fsa_value_cells(wb) -> list[tuple[str, str]]:
    """Value cells on labelled FSA rows, columns C-L, rows 1-150. Formulas and text are left out.
    Empty year-cells are included without creating them in the workbook."""
    found = []
    for name in ("FSA-PL", "FSA -BS"):
        if name not in wb.sheetnames:
            continue
        ws = wb[name]
        labelled: set[int] = set()
        skip: set[tuple[int, int]] = set()
        for (r, c), cell in ws._cells.items():
            if r > 150:
                continue
            if c == 2 and isinstance(cell.value, str) and cell.value.strip():
                labelled.add(r)
            if 3 <= c <= 12 and isinstance(cell.value, str):
                skip.add((r, c))
        for r in labelled:
            for c in range(3, 13):
                if (r, c) in skip:
                    continue
                found.append((name, f"{get_column_letter(c)}{r}"))
    return found


def _build() -> tuple[dict[tuple[str, str], str], set[tuple[str, str]]]:
    wb = load_workbook(MODEL_TEMPLATE, read_only=False, data_only=False)
    try:
        owned: dict[tuple[str, str], str] = {}
        variable: set[tuple[str, str]] = set()

        def add(sheet: str, cell: str, owner: str, is_variable: bool, *, required: bool) -> None:
            key = (sheet, cell)
            if _formula(wb, sheet, cell):
                if required:
                    raise AssertionError(f"{sheet}!{cell} is a formula in the template and cannot be owned")
                return
            prev = owned.get(key)
            if prev is not None and prev != owner:
                raise AssertionError(f"{sheet}!{cell} is owned by {prev} and {owner}")
            owned[key] = owner
            if is_variable:
                variable.add(key)

        for sheet, cell, owner in _FIXED:
            add(sheet, cell, owner, False, required=True)
        for sheet, a1, owner, is_variable in _RANGES:
            for cell in _expand(a1):
                add(sheet, cell, owner, is_variable, required=False)
        for sheet, cell in _fsa_value_cells(wb):
            add(sheet, cell, "data_entry", False, required=False)
    finally:
        wb.close()
    return owned, variable


OWNERSHIP, VARIABLE = _build()
