"""Read earn-out inputs from the assembled model.

`assemble` builds the workbook in memory and does not calculate formula results.
A number already on that workbook is used. A formula cell is taken from the saved
model when Excel, or the calc cache, has stored a number there. The acquirer cost
of debt falls back to Inputs_v2 C163:C165, which is what Earnout!D12:F12 links to.
Nothing here is estimated.
"""
from __future__ import annotations

from pathlib import Path

from openpyxl import load_workbook
from ppa.excel import cells as tc

# (sheet, cells) in year order 1, 2, 3.
_ROWS = {key: (tc.sheet(f"{prefix}1"), tuple(tc.cell(f"{prefix}{i}") for i in (1, 2, 3))) for key, prefix in (
    ("revenue", "cfv.revenue"), ("ebitda", "cfv.ebitda"), ("k_revenue", "earnout.k_revenue"),
    ("k_ebitda", "earnout.k_ebitda"), ("rf", "earnout.rf"), ("kd", "earnout.kd"))}
_KD_INPUTS = tuple(tc.cell(f"cfv.kd_tenor{i}") for i in (1, 2, 3))


def locate_model(ctx) -> Path | None:
    opt = (getattr(ctx, "options", None) or {}).get("model_path")
    if opt and Path(opt).is_file():
        return Path(opt)
    root = getattr(ctx, "run_dir", None)
    if root is None:
        return None
    root = Path(root).parent
    if not root.is_dir():
        return None
    found = sorted(root.glob("*/model.xlsx"))
    others = [p for p in found if p.parent != Path(ctx.run_dir)]
    pick = others or found
    return pick[-1] if pick else None


def read_assembled(state, ctx) -> dict:
    """Numbers from `assemble`, with a saved model filling formula cells that have no result yet."""
    # the deal's writer may be saving this file right now (it rewrites the model as agents finish): read it
    # between writes, never half-written
    from ppa.orchestrator.flow import _export_lock
    with _export_lock:
        cached = read_model(locate_model(ctx))
    upload = Path(getattr(ctx, "upload_dir", None) or ".")
    try:
        from ppa.excel.model import assemble
        wb = assemble(state, upload)
    except Exception:
        return cached
    try:
        live = _from_book(wb)
    finally:
        wb.close()
    return _prefer(live, cached)


def read_model(path: Path | None) -> dict:
    blank = _blank()
    if path is None or not Path(path).is_file():
        return blank
    wb = load_workbook(path, data_only=True)
    try:
        out = {key: [_num(wb, sheet, cell) for cell in cells] for key, (sheet, cells) in _ROWS.items()}
        out.update(_totals(wb))
        out["source"] = str(path)
    finally:
        wb.close()
    if all(v is None for v in out["kd"]):
        out["kd"] = _kd_from_inputs(path)
    return out


def _totals(wb) -> dict:
    return {"pv_fixed": _num(wb, *tc.ref("cfv.pv_fixed")), "pv_ebitda": _num(wb, *tc.ref("cfv.pv_ebitda")),
            "h36": _num(wb, *tc.ref("cfv.total_consideration"))}


def _blank() -> dict:
    out = {k: [None, None, None] for k in _ROWS}
    out.update({"pv_fixed": None, "pv_ebitda": None, "h36": None, "source": None})
    return out


def _from_book(wb) -> dict:
    out = {key: [_num(wb, sheet, cell) for cell in cells] for key, (sheet, cells) in _ROWS.items()}
    out.update(_totals(wb))
    out["source"] = "assemble"
    return out


def _prefer(live: dict, cached: dict) -> dict:
    """A number on the assembled workbook wins. A formula with no result keeps the saved value."""
    out = _blank()
    out["source"] = live.get("source") or cached.get("source")
    for key in list(_ROWS) + ["pv_fixed", "pv_ebitda", "h36"]:
        a, b = live.get(key), cached.get(key)
        if isinstance(a, list):
            b = b if isinstance(b, list) else [None, None, None]
            out[key] = [a[i] if a[i] is not None else (b[i] if i < len(b) else None) for i in range(3)]
        else:
            out[key] = a if a is not None else b
    if out["source"] == "assemble" and cached.get("source"):
        out["source"] = f"assemble; calculated cells from {cached['source']}"
    return out


def _kd_from_inputs(path: Path) -> list[float | None]:
    """Earnout!D12:F12 are =Inputs_v2!C163:C165. Use the inputs when the formula has no cached value."""
    wb = load_workbook(path, data_only=False)
    try:
        linked = []
        kd_sheet, kd_cells = _ROWS["kd"]
        src_sheet = tc.sheet("cfv.kd_tenor1")
        for cell, src in zip(kd_cells, _KD_INPUTS):
            formula = wb[kd_sheet][cell].value if kd_sheet in wb.sheetnames else None
            if isinstance(formula, str) and src in formula.replace("$", ""):
                linked.append(_num(wb, src_sheet, src))
            else:
                linked.append(None)
        return linked
    finally:
        wb.close()


def _num(wb, sheet: str, cell: str) -> float | None:
    if sheet not in wb.sheetnames:
        return None
    value = wb[sheet][cell].value
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, (int, float)):
        return float(value)
    return None
