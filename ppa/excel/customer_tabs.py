"""The client's customer revenue files inside the model, and Attrition's figures as links to them.

    customer file  ->  client tab (C3 ..., after the Data Entry tabs)  ->  Attrition

Each customer file the customer relationships agent read is copied the way Data Entry copies the statements
(ppa.excel.client_sheets): an Excel sheet cell for cell at the same addresses, a CSV converted. The file gets a row
on the Client Files index with the factor that turns its unit into the deal's.

An Attrition revenue cell then becomes a formula over the client cells it came from, e.g.
='C3 Services revenue'!C7*'Client Files'!$G$9 + ... A link is written only when those cells give back the figure
the agent read; otherwise the figure stays typed. A year assembled from many rows of a long file (invoices) has
no cell list and stays typed: a SUMIFS per customer over tens of thousands of rows would stall the workbook.
"""
from __future__ import annotations

import re
from pathlib import Path

from openpyxl.styles import Font
from openpyxl.worksheet.hyperlink import Hyperlink

from ppa.excel.client_sheets import INDEX_SHEET, KINDS, LINK_FONT, USED_FILL, ClientBook, _put, quoted
from ppa.intake import units

_TAB_NO = re.compile(r"^C(\d+) ")
_TOL = 1e-6


def _index_rows(ws) -> tuple[dict[tuple[str, str], str], int]:
    """(client file, sheet) -> tab already in the workbook, and the last row of the index's file list."""
    have: dict[tuple[str, str], str] = {}
    last = 5
    for r in range(6, ws.max_row + 1):
        tab = ws.cell(r, 1).value
        if not tab:
            break
        have[(str(ws.cell(r, 2).value or ""), str(ws.cell(r, 3).value or ""))] = str(tab)
        last = r
    return have, last


def _factor_cell(unit: str | None, base: str) -> object:
    if unit and unit != base and unit.split("_")[0] == base.split("_")[0]:
        return f"={units.FACTORS[unit]:.0f}/{units.FACTORS[base]:.0f}"
    return 1 if unit else None


def link_customers(wb, state, upload_dir: Path, customers: list[dict], lay, years: list[int], sheet: str,
                   first_row: int) -> dict:
    """Copy each customer file into a client tab and point Attrition's revenue cells at it. Returns a report."""
    rep = {"tabs": [], "linked": 0, "typed": 0}
    cr = (state.intangibles or {}).get("customer_relationships") or {}
    infos = {i.get("stored_as"): i for i in cr.get("files") or [] if i.get("stored_as")}
    wanted = {cu.get("file") for cu in customers if cu.get("links")}
    if not wanted:
        return rep
    base = state.deal.base_unit or "INR_mn"
    files = {f.name: f for f in state.files}
    index = wb[INDEX_SHEET] if INDEX_SHEET in wb.sheetnames else None
    have, last = _index_rows(index) if index is not None else ({}, 5)
    book = ClientBook(wb, state, upload_dir)
    taken = {n.lower() for n in wb.sheetnames}
    n = max((int(m.group(1)) for s in wb.sheetnames if (m := _TAB_NO.match(s))), default=0)
    tabs: dict[tuple[str, str | None], str] = {}          # (stored file, sheet) -> tab title
    factor_ref: dict[str, str] = {}                        # stored file -> Client Files cell of its factor
    new_rows: list[list] = []
    for stored in sorted(x for x in wanted if x):
        f, info = files.get(stored), infos.get(stored) or {}
        path = upload_dir / stored
        if f is None or not path.exists() or path.suffix.lower() == ".pdf":
            continue
        cells = {(sh, c) for cu in customers if cu.get("file") == stored
                 for parts in (cu.get("links") or {}).values() for sh, c, _ in parts}
        before = len(book.tabs)
        reused = {sh: have[(f.original_name, sh)] for sh in info.get("sheets") or [] if (f.original_name, sh) in have}
        if reused and len(reused) == len(info.get("sheets") or []):
            for sh, title in reused.items():
                tabs[(stored, sh)] = title
        else:
            n += 1
            book._grid(n, f, path, taken, {(sh, c) for sh, c in cells})
        for t in book.tabs[before:]:
            tabs[(stored, t.sheet)] = t.title
            if path.suffix.lower() == ".csv":
                tabs[(stored, None)] = t.title
            rep["tabs"].append(t.title)
            new_rows.append([t, f.original_name, info.get("unit")])
    # Client Files: one row per new tab, below the existing ones (Master Data's factor cells do not move)
    if index is not None and new_rows:
        tail = [[index.cell(r, c).value for c in range(1, 10)] for r in range(last + 1, index.max_row + 1)]
        bold = {r - last - 1 for r in range(last + 1, index.max_row + 1) if index.cell(r, 1).font.b}
        for r in range(last + 1, index.max_row + 1):
            for c in range(1, 10):
                index.cell(r, c).value = None
        row = last
        for t, original, unit in new_rows:
            row += 1
            cell = index.cell(row=row, column=1, value=t.title)
            cell.hyperlink = Hyperlink(ref=cell.coordinate, location=f"{quoted(t.title)}!A1")
            cell.font = Font(color="0563C1", underline="single")
            for c, v in enumerate([original, t.places, KINDS["customer_list"], t.how,
                                   units.LABELS.get(unit, unit) if unit else None], 2):
                _put(index, row, c, v)
            index.cell(row=row, column=7, value=_factor_cell(unit, base))
            _put(index, row, 9, t.note or None)
            factor_ref.setdefault(t.stored, f"{quoted(INDEX_SHEET)}!$G${row}")
            t.index_row[unit or ""] = row
        for i, vals in enumerate(tail):
            for c, v in enumerate(vals, 1):
                if v is not None:
                    index.cell(row=row + 1 + i, column=c, value=v)
            if i in bold:
                index.cell(row=row + 1 + i, column=1).font = Font(bold=True)
    # Attrition: each revenue cell as the sum of its client cells, when they give the figure back
    ws = wb[sheet]
    count: dict[str, int] = {}
    for i, cu in enumerate(customers):
        stored = cu.get("file")
        for j, y in enumerate(years):
            parts = (cu.get("links") or {}).get(str(y))
            target = ws.cell(first_row + i, lay.raw(j))
            if not parts or stored is None:
                continue
            terms, total, ok = [], 0.0, True
            for sh, ref, k in parts:
                title = tabs.get((stored, sh)) or tabs.get((stored, None))
                v = wb[title][ref].value if title in wb.sheetnames else None
                if not isinstance(v, (int, float)) or isinstance(v, bool):
                    ok = False
                    break
                total += v * k
                terms.append((title, ref, k))
            want = float(target.value or 0.0)
            if not ok or abs(total - want) > _TOL * max(1.0, abs(want)):
                rep["typed"] += 1
                continue
            fac = factor_ref.get(stored)
            unit = (infos.get(stored) or {}).get("unit")
            scale = units.convert(1.0, unit, base) if fac and unit and unit.split("_")[0] == base.split("_")[0] \
                else None
            refs = [f"{quoted(t)}!{ref}" for t, ref, _ in terms]
            if fac and scale and all(abs(k - scale) <= 1e-12 * max(1.0, abs(scale)) for _, _, k in terms):
                body = refs[0] if len(refs) == 1 else "(" + "+".join(refs) + ")"
                formula = f"={body}*{fac}"
            elif all(abs(k - 1.0) <= 1e-12 for _, _, k in terms):
                formula = "=" + "+".join(refs)
            else:
                formula = "=" + "+".join(f"{r}*{format(k, '.12g')}" for r, (_, _, k) in zip(refs, terms))
            target.value = formula
            target.font = Font(color=LINK_FONT)
            for t, r, _ in terms:
                wb[t][r].fill = USED_FILL
                count[t] = count.get(t, 0) + 1
            rep["linked"] += 1
    if index is not None:
        for t, _, unit in new_rows:
            r = t.index_row.get(unit or "")
            if r:
                index.cell(row=r, column=8, value=count.get(t.title, 0))
    return rep
