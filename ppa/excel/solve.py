"""Solve the discount rate that makes DCF value equal the price, using GT's formulas.

The calculator is ppa.excel.calc. This module does not restate the valuation. When a formula in the
chain is outside that calculator and RECALC_BACKEND is xlwings, Excel's GoalSeek is used instead.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path

from openpyxl.utils import coordinate_to_tuple

from ppa.excel.calc import Calc, Unsupported, XlError
from ppa.excel.links import unfilled_upstream
from ppa.excel import cells

_ABOVE_GROWTH = 0.0005
_SEARCH_HIGH = 1.0


@dataclass
class SolveResult:
    status: str = "pending"                 # solved | pending
    method: str | None = None               # calc | xlwings
    value: float | None = None
    residual: float | None = None
    iterations: int = 0
    c70: float | None = None
    c73: float | None = None
    growth: float | None = None
    low: float | None = None
    high: float | None = None
    f_low: float | None = None
    f_high: float | None = None
    missing: list[str] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)


def solve_irr(wb, *, input_ref=None, target_ref=None, growth_ref=None, price_ref=None, tol_rel=1e-7, max_iter=200,
              upstream_ref=None, save_path: Path | None = None) -> SolveResult:
    """Bisect `input_ref` until `target_ref` is within `tol_rel` of zero relative to the price.

    Search is (growth + 0.0005, 1]. The terminal-value formula is undefined when the discount rate
    equals long-term growth, so the growth rate itself is not tried. The cell being solved is ignored
    when listing blank upstream inputs: it is blank until this function sets it.
    """
    input_ref = input_ref or cells.ref("dcf.irr")
    target_ref = target_ref or cells.ref("dcf.irr_gap")
    growth_ref = growth_ref or cells.ref("dcf.long_term_growth")
    price_ref = price_ref or cells.ref("dcf.consideration_paid")
    upstream_ref = upstream_ref or cells.ref("dcf.fair_equity_value")
    result = SolveResult()
    original = _cell_value(wb, input_ref)
    try:
        return _solve(wb, result, input_ref, target_ref, growth_ref, price_ref,
                      tol_rel, max_iter, upstream_ref, save_path, original)
    except Unsupported as exc:
        _restore(wb, input_ref, original)
        return _unsupported(wb, result, exc, input_ref, target_ref, save_path)
    finally:
        if result.status != "solved":
            _restore(wb, input_ref, original)


def _solve(wb, result, input_ref, target_ref, growth_ref, price_ref,
           tol_rel, max_iter, upstream_ref, save_path, original) -> SolveResult:
    missing = unfilled_upstream(wb, {}, upstream_ref[0], upstream_ref[1], ours=())
    ignore = f"{input_ref[0]}!{input_ref[1]}"
    result.missing = [ref for ref in missing if ref != ignore]
    if result.missing:
        result.notes.append("blank inputs feed the equity value")
        return result

    growth = _read(wb, growth_ref)
    price = _read(wb, price_ref)
    result.growth = growth if isinstance(growth, float) else None
    if not isinstance(growth, float):
        result.notes.append(f"{growth_ref[0]}!{growth_ref[1]} is not a number")
        return result
    if not isinstance(price, float) or price <= 0:
        result.notes.append(f"{price_ref[0]}!{price_ref[1]} is not a number above zero")
        return result
    low = growth + _ABOVE_GROWTH
    high = _SEARCH_HIGH
    result.low, result.high = low, high
    if low >= high:
        result.notes.append("long-term growth leaves no discount rate to search")
        return result

    tol = tol_rel * price
    f_low, calc_low = _f(wb, input_ref, target_ref, low)
    result.iterations += 1
    f_high, calc_high = _f(wb, input_ref, target_ref, high)
    result.iterations += 1
    result.f_low = f_low
    result.f_high = f_high
    if f_low is None or f_high is None:
        result.notes.append(f"{target_ref[0]}!{target_ref[1]} is not a number at an end of the search")
        return result

    chosen, residual, _calc = _pick_end(low, f_low, calc_low, high, f_high, calc_high, tol)
    if chosen is None and f_low * f_high > 0:
        result.notes.append("no sign change")
        return result
    if chosen is None:
        chosen, residual, _calc, steps = _bisect(
            wb, input_ref, target_ref, low, high, f_low, f_high, tol, max_iter)
        result.iterations += steps
    if chosen is None or residual is None or abs(residual) > tol:
        result.notes.append("bisection did not reach the tolerance")
        return result

    # The search evaluates both ends before it picks one, so the cell is put back to the rate we keep.
    _set(wb, input_ref, chosen)
    calc = Calc(wb)
    try:
        residual_now = _number(_value(calc, target_ref))
        c70 = _number(_value(calc, upstream_ref))
        c73 = _number(_value(calc, price_ref))
    except XlError:
        residual_now, c70, c73 = residual, None, price
    result.status = "solved"
    result.method = "calc"
    result.value = chosen
    result.residual = residual if residual_now is None else residual_now
    result.c70 = c70
    result.c73 = price if c73 is None else c73
    return result


def _pick_end(low, f_low, calc_low, high, f_high, calc_high, tol):
    if abs(f_low) <= tol:
        return low, f_low, calc_low
    if abs(f_high) <= tol:
        return high, f_high, calc_high
    return None, None, None


def _bisect(wb, input_ref, target_ref, low, high, f_low, f_high, tol, max_iter):
    steps = 0
    calc = None
    residual = None
    mid = None
    for _ in range(max_iter):
        mid = (low + high) / 2.0
        residual, calc = _f(wb, input_ref, target_ref, mid)
        steps += 1
        if residual is None:
            return None, None, None, steps
        if abs(residual) <= tol:
            return mid, residual, calc, steps
        if f_low * residual <= 0:
            high, f_high = mid, residual
        else:
            low, f_low = mid, residual
        if high - low < 1e-12:
            break
    return mid, residual, calc, steps


def _f(wb, input_ref, target_ref, rate: float):
    _set(wb, input_ref, rate)
    calc = Calc(wb)
    try:
        value = _value(calc, target_ref)
    except XlError:
        return None, calc
    return _number(value), calc


def _unsupported(wb, result: SolveResult, exc: Unsupported, input_ref, target_ref, save_path) -> SolveResult:
    formula = str(exc).strip() or "unsupported formula"
    from ppa.excel.recalc import available, backend
    if backend() == "xlwings" and available() and save_path is not None:
        path = Path(save_path)
        path.parent.mkdir(parents=True, exist_ok=True)
        wb.save(path)
        try:
            rate = _goal_seek(path, target_ref, input_ref)
        except Exception as goal_exc:
            result.notes.append(f"Excel goal seek failed ({type(goal_exc).__name__})")
            result.notes.append(formula)
            return result
        _set(wb, input_ref, rate)
        result.status = "solved"
        result.method = "xlwings"
        result.value = rate
        result.notes.append("Solved in Excel. The Python calculator does not evaluate a formula in this chain.")
        return result
    result.notes.append(formula)
    return result


def _goal_seek(path: Path, target_ref, input_ref) -> float:
    """Excel GoalSeek: set target_ref to 0 by changing input_ref. Returns the rate Excel stored."""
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
            target = book.sheets[target_ref[0]].range(target_ref[1])
            changing = book.sheets[input_ref[0]].range(input_ref[1])
            target.api.GoalSeek(0, changing.api)
            value = changing.value
            book.save()
        finally:
            book.close()
    finally:
        app.quit()
    if not isinstance(value, (int, float)):
        raise RuntimeError("goal seek did not return a rate")
    return float(value)


def _read(wb, ref) -> float | None:
    """A number, or None when the cell is blank, an error, or not numeric. Unsupported is re-raised."""
    calc = Calc(wb)
    try:
        value = _value(calc, ref)
    except XlError:
        return None
    return _number(value)


def _value(calc: Calc, ref):
    row, col = coordinate_to_tuple(ref[1])
    return calc.value(ref[0], row, col)


def _number(value) -> float | None:
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, (int, float)):
        return float(value)
    return None


def _cell_value(wb, ref):
    if ref[0] not in wb.sheetnames:
        return None
    return wb[ref[0]][ref[1]].value


def _set(wb, ref, value) -> None:
    wb[ref[0]][ref[1]].value = value


def _restore(wb, ref, original) -> None:
    if ref[0] in wb.sheetnames:
        wb[ref[0]][ref[1]].value = original
