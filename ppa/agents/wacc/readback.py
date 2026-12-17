"""Evaluate WACC_US and the discount-rate rows on the in-memory model. Nothing is saved."""
from __future__ import annotations

from pathlib import Path

from openpyxl.utils import coordinate_to_tuple
from openpyxl.utils import get_column_letter, range_boundaries

from ppa.excel import cells

def _asset_rate_cells() -> tuple[tuple[str, str], ...]:
    sheet, block = cells.ref("wacc.asset_rates")
    col, first, _, last = range_boundaries(block)
    return tuple((sheet, f"{get_column_letter(col)}{r}") for r in range(first, last + 1))


READBACK = tuple(cells.ref(n) for n in (
    "wacc_us.relevered_beta", "wacc_us.base_ke", "wacc_us.crp", "wacc_us.irp", "wacc_us.ke", "wacc_us.kd",
    "wacc_us.kd_post_tax", "wacc_us.wacc", "wacc_us.long_term_growth")) + _asset_rate_cells()


def evaluate(state, upload_dir: Path | None = None) -> dict:
    from ppa.excel.calc import Calc, Unsupported, XlError
    wb = _workbook(state, upload_dir)
    calc = Calc(wb)
    out: dict = {}
    try:
        for sheet, cell in READBACK:
            row, col = coordinate_to_tuple(cell)
            key = f"{sheet}!{cell}"
            try:
                value = calc.value(sheet, row, col)
            except (Unsupported, XlError) as exc:
                out[key] = {"unevaluated": f"{type(exc).__name__}: {exc}"}
                continue
            if isinstance(value, bool) or value is None:
                out[key] = value
            elif isinstance(value, (int, float)):
                out[key] = float(value)
            else:
                out[key] = {"unevaluated": f"not a number: {type(value).__name__}"}
    finally:
        wb.close()
    return out


def _workbook(state, upload_dir: Path | None):
    from ppa.excel.model import assemble
    return assemble(state, Path(upload_dir) if upload_dir is not None else Path("."))
