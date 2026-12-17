"""Where a named cell of GT's model is, in the template and in a case the analyst has reshaped.

config/template_cells.yaml names every cell, block and anchor row the code reads or writes, at its address
in GT's template as shipped. GT's file is never changed to carry names.

A case (ppa.workbook.session.Case) records the analyst's row and column inserts and deletes in the order
they were made (Case.moves, Case.col_moves: lists of (at, n), n < 0 for a delete). `shift` replays them on
a template address; `unshift` takes a case address back to the template. A cell whose row or column was
deleted has no place in the case: `shift` raises Gone, and nothing is written there.
"""
from __future__ import annotations

from functools import lru_cache

from openpyxl.utils import column_index_from_string, get_column_letter, range_boundaries
from openpyxl.utils.cell import coordinate_from_string

from ppa import config


class Gone(KeyError):
    """The cell's row or column was deleted in this case."""


@lru_cache(maxsize=1)
def _map() -> dict:
    return config.load_yaml("template_cells")


def reload() -> None:
    _map.cache_clear()


def _entry(name: str) -> dict:
    m = _map()
    for kind in ("cells", "blocks", "rows"):
        if name in (m.get(kind) or {}):
            return m[kind][name]
    raise KeyError(f"no cell named {name!r} in template_cells.yaml")


def ref(name: str, case=None) -> tuple[str, str]:
    """(sheet, address) of a named cell or block, moved by the case's inserts and deletes when given."""
    e = _entry(name)
    a1 = e.get("cell") or e.get("range")
    if a1 is None:
        raise KeyError(f"{name!r} is a row, not a cell")
    return e["sheet"], shift(e["sheet"], a1, case)


def cell(name: str, case=None) -> str:
    """The address alone: cell("dcf.irr") -> "C118"."""
    return ref(name, case)[1]


def sheet(name: str) -> str:
    return _entry(name)["sheet"]


def row(name: str, case=None) -> int:
    """An anchor row (the first customer row of Attrition, the FSA header row), moved by the case's edits."""
    e = _entry(name)
    r = e.get("row")
    if r is None:
        r = coordinate_from_string(e["cell"])[1]
    return _shift_one(r, (case.moves.get(e["sheet"], []) if case is not None else []))


def block_rows(name: str) -> list[int] | None:
    """The rows a block is limited to, when it is (`rows:` in the yaml)."""
    return _entry(name).get("rows")


def names(prefix: str) -> list[str]:
    """Every cell name starting with `prefix`, in the yaml's order."""
    return [n for n in (_map().get("cells") or {}) if n.startswith(prefix)]


def owners() -> dict:
    return _map().get("owners") or {}


# ------------------------------------------------------------------------------------------ moving addresses

def _shift_one(i: int, moves) -> int:
    """Where row (or column) i of the template is after `moves`, applied in order. Raises Gone if deleted."""
    for at, n in moves:
        if n > 0:
            if i >= at:
                i += n
        elif at <= i < at - n:
            raise Gone(i)
        elif i >= at - n:
            i += n
    return i


def _unshift_one(i: int, moves) -> int | None:
    """The template row (or column) of case row i, or None for one the analyst added."""
    for at, n in reversed(moves):
        if n > 0:
            if at <= i < at + n:
                return None
            if i >= at:
                i -= n
        elif i >= at:
            i -= n
    return i


def _moves(case, sheet: str) -> tuple[list, list]:
    if case is None:
        return [], []
    return case.moves.get(sheet, []), case.col_moves.get(sheet, [])


def shift(sheet: str, a1: str, case=None) -> str:
    """`a1` (a cell or a range, in GT's template) as it is addressed in the case. A range keeps its corners;
    a range losing a corner row or column raises Gone."""
    rows_moved, cols_moved = _moves(case, sheet)
    if not rows_moved and not cols_moved:
        return a1
    if ":" in a1:
        c1, r1, c2, r2 = range_boundaries(a1)
        return (f"{get_column_letter(_shift_one(c1, cols_moved))}{_shift_one(r1, rows_moved)}:"
                f"{get_column_letter(_shift_one(c2, cols_moved))}{_shift_one(r2, rows_moved)}")
    col, r = coordinate_from_string(a1.replace("$", ""))
    c = column_index_from_string(col)
    return f"{get_column_letter(_shift_one(c, cols_moved))}{_shift_one(r, rows_moved)}"


def at(sheet: str, a1: str, case=None) -> tuple[int, int]:
    """(row, column) numbers of a template address in the case."""
    col, r = coordinate_from_string(shift(sheet, a1, case))
    return r, column_index_from_string(col)


def unshift(sheet: str, a1: str, case=None) -> str | None:
    """A case address back in GT's template, or None for a cell in a row or column the analyst added."""
    rows_moved, cols_moved = _moves(case, sheet)
    col, r = coordinate_from_string(a1.replace("$", ""))
    tr = _unshift_one(r, rows_moved)
    tc = _unshift_one(column_index_from_string(col), cols_moved)
    if tr is None or tc is None:
        return None
    return f"{get_column_letter(tc)}{tr}"
