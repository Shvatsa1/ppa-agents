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

# (sheet, cells) in year order 1, 2, 3.
_ROWS = {
    "revenue": ("Operational Leverage", ("F10", "G10", "H10")),
    "ebitda": ("Operational Leverage", ("F18", "G18", "H18")),
    "k_revenue": ("Earnout", ("D14", "E14", "F14")),
    "k_ebitda": ("Earnout", ("D15", "E15", "F15")),
    "rf": ("Earnout", ("D18", "E18", "F18")),
    "kd": ("Earnout", ("D12", "E12", "F12")),
}
_KD_INPUTS = ("C163", "C164", "C165")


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
        out["pv_fixed"] = _num(wb, "Operational Leverage", "H28")
        out["pv_ebitda"] = _num(wb, "Operational Leverage", "H29")
        out["h36"] = _num(wb, "Consideration", "H36")
        out["source"] = str(path)
    finally:
        wb.close()
    if all(v is None for v in out["kd"]):
        out["kd"] = _kd_from_inputs(path)
    return out


def _blank() -> dict:
    out = {k: [None, None, None] for k in _ROWS}
    out.update({"pv_fixed": None, "pv_ebitda": None, "h36": None, "source": None})
    return out


def _from_book(wb) -> dict:
    out = {key: [_num(wb, sheet, cell) for cell in cells] for key, (sheet, cells) in _ROWS.items()}
    out["pv_fixed"] = _num(wb, "Operational Leverage", "H28")
    out["pv_ebitda"] = _num(wb, "Operational Leverage", "H29")
    out["h36"] = _num(wb, "Consideration", "H36")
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
        for cell, src in zip(("D12", "E12", "F12"), _KD_INPUTS):
            formula = wb["Earnout"][cell].value if "Earnout" in wb.sheetnames else None
            if isinstance(formula, str) and src in formula.replace("$", ""):
                linked.append(_num(wb, "Inputs_v2", src))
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
