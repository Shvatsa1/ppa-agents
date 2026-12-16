"""Column widths, row heights and hidden rows or columns a person set on the grid. Kept beside the workbook, shown on
the grid and written into the download. Not a change to any figure, so not in the list of changes.

Rows are kept by their number on screen. A row added later above one of them moves the figures but not this record.
"""
from __future__ import annotations

from openpyxl.utils import get_column_letter

from ppa.workbook import store

FILE = "layout.json"


def of(deal_id: str) -> dict:
    return store.read(deal_id, FILE, {}) or {}


def _sheet(data: dict, sheet: str) -> dict:
    return data.setdefault(sheet, {"cols": {}, "rows": {}, "hide_cols": [], "hide_rows": [], "show_cols": [], "show_rows": []})


def change(deal_id: str, sheet: str, body: dict, hidden_now: tuple[list[int], list[int]] = ([], [])) -> None:
    data = of(deal_id)
    one = _sheet(data, sheet)
    for kind in ("cols", "rows"):
        for k, px in (body.get(kind) or {}).items():
            if str(k).isdigit() and isinstance(px, (int, float)) and 4 <= px <= 2000:
                one[kind][str(int(k))] = round(px)
    for kind in ("cols", "rows"):
        for n in (body.get("hide") or {}).get(kind) or []:
            if isinstance(n, int) and n > 0:
                one[f"hide_{kind}"] = sorted(set(one[f"hide_{kind}"]) | {n})
                one[f"show_{kind}"] = [x for x in one[f"show_{kind}"] if x != n]
    if body.get("show_all"):
        rows_now, cols_now = hidden_now
        one["hide_rows"], one["hide_cols"] = [], []
        one["show_rows"], one["show_cols"] = sorted(set(rows_now)), sorted(set(cols_now))
    store.write(deal_id, FILE, data)


def on_view(deal_id: str, out: dict) -> dict:
    """The sheet as the grid draws it, with the person's widths, heights and hidden lines."""
    one = of(deal_id).get(out["name"])
    if not one:
        return out
    widths, heights = dict(out["widths"]), dict(out["heights"])
    for c in one["show_cols"]:
        if widths.get(c) == 0:
            widths[c] = out["default_width"]
    widths.update({int(c): px for c, px in one["cols"].items()})
    widths.update({c: 0 for c in one["hide_cols"]})
    heights.update({int(r): px for r, px in one["rows"].items()})
    hidden = (set(out["hidden"]) - set(one["show_rows"])) | set(one["hide_rows"])
    return {**out, "widths": widths, "heights": heights, "hidden": sorted(hidden)}


def on_book(deal_id: str, wb) -> None:
    """The same, written into the workbook that is downloaded."""
    for sheet, one in of(deal_id).items():
        if sheet not in wb.sheetnames:
            continue
        ws = wb[sheet]
        for c, px in one["cols"].items():
            ws.column_dimensions[get_column_letter(int(c))].width = round((px - 5) / 7, 2)
        for r, px in one["rows"].items():
            ws.row_dimensions[int(r)].height = round(px * 3 / 4, 2)
        for c in one["show_cols"]:
            ws.column_dimensions[get_column_letter(c)].hidden = False
        for r in one["show_rows"]:
            ws.row_dimensions[r].hidden = False
        for c in one["hide_cols"]:
            ws.column_dimensions[get_column_letter(c)].hidden = True
        for r in one["hide_rows"]:
            ws.row_dimensions[r].hidden = True
