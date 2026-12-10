"""Recalculate a workbook in desktop Excel and read the results back (RECALC_BACKEND=xlwings).

Used where calc.py cannot go: the circular tax amortisation blocks (CR, CC, Brand) need Excel's iterative
calculation. Iteration is switched on for the session (100 iterations, change 0.0001, as GT's model).
Values are read with err_to_str=True so an error cell comes back as its text ("#DIV/0!"), never as None:
a check reading None would pass vacuously.
"""
from __future__ import annotations

from pathlib import Path
from typing import Any

from ppa import config


def backend() -> str:
    return (config.setting("RECALC_BACKEND", "none") or "none").strip().lower()


def available() -> bool:
    try:
        import xlwings  # noqa: F401
    except Exception:
        return False
    return True


def recalc_xlwings(path: Path, sheets: list[str] | None = None, save: bool = True,
                   before_calc=None) -> dict[str, dict[tuple[int, int], Any]]:
    """Open `path` in a hidden Excel, calculate fully with iteration on, optionally save, and return
    {sheet: {(row, col): value}} for the used range of each sheet (all sheets when `sheets` is None).
    `before_calc(book)` may write test inputs first (tests only)."""
    import xlwings as xw
    app = xw.App(visible=False, add_book=False)
    try:
        app.display_alerts = False
        app.screen_updating = False
        book = app.books.open(str(Path(path).resolve()), update_links=False)
        try:
            app.api.Iteration = True
            app.api.MaxIterations = 100
            app.api.MaxChange = 0.0001
            if before_calc:
                before_calc(book)
            app.api.CalculateFull()
            out: dict[str, dict[tuple[int, int], Any]] = {}
            for sh in book.sheets:
                if sheets is not None and sh.name not in sheets:
                    continue
                rng = sh.used_range
                r0, c0 = rng.row, rng.column
                data = rng.options(ndim=2, err_to_str=True).value or []
                vals: dict[tuple[int, int], Any] = {}
                for i, row in enumerate(data):
                    for j, v in enumerate(row):
                        if v is not None:
                            vals[(r0 + i, c0 + j)] = v
                out[sh.name] = vals
            if save:
                book.save()
            return out
        finally:
            book.close()
    finally:
        app.quit()
