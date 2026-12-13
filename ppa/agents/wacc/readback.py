"""Evaluate WACC_US and the discount-rate rows on the in-memory model. Nothing is saved."""
from __future__ import annotations

from pathlib import Path

from openpyxl.utils import coordinate_to_tuple

READBACK = (
    ("WACC_US", "C14"), ("WACC_US", "C17"), ("WACC_US", "C19"), ("WACC_US", "C21"),
    ("WACC_US", "C22"), ("WACC_US", "C24"), ("WACC_US", "C27"), ("WACC_US", "C29"),
    ("WACC_US", "L28"),
) + tuple(("Inputs_v2", f"C{row}") for row in range(67, 76))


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
