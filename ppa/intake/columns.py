"""Which column holds the money, when a table gives one period more than one column.

Client files often print two or three columns under one year: a quantity and a value, a gross and a net
amount, a billed and a converted amount. Taking the first column of each year silently reads tonnes as rupees.
The choice here comes from the column's own headings (the year's row, the row under it and a group heading over
it), never from the size of the figures.
"""
from __future__ import annotations

import re
from typing import Any, Callable

QUANTITY = re.compile(r"\b(?:qty|quantit(?:y|ies)|volumes?|mts?|tonnes?|tonnage|tons?|kgs?|kilograms?|quintals?|litres?|"
                      r"liters?|kl|pcs|pieces|nos|units sold|no\.? of|number of|metres?|meters?|sq\.? ?(?:ft|m)|"
                      r"kwh|mwh|man[- ]?(?:days|hours))\b", re.I)
NOT_AMOUNT = re.compile(r"%|\b(?:share|growth|yoy|cagr|variance|rate|price|realisation|realization|rank|per unit|"
                        r"per (?:kg|mt|tonne|ton))\b", re.I)
MONEY = re.compile(r"₹|\$|€|£|\b(?:rs|inr|usd|eur|gbp|lakhs?|lacs?|crores?|cr|mn|millions?|values?|amounts?|amt|"
                   r"sales|revenues?|turnover|billing|billed)\b", re.I)
GROSS = re.compile(r"\bgross\b|\bincl(?:uding|usive|\.)?\b.{0,12}\b(?:gst|tax(?:es)?|vat|duty)\b|\binvoice value\b|"
                   r"\bwith gst\b", re.I)
NET = re.compile(r"\bnet\b|\bexcl(?:uding|usive|\.)?\b.{0,12}\b(?:gst|tax(?:es)?|vat|duty)\b|\btaxable\b|"
                 r"\bwithout gst\b|\bbefore (?:gst|tax)\b", re.I)


def _is_text(v: Any, is_number: Callable[[Any], bool]) -> bool:
    return isinstance(v, str) and bool(v.strip()) and not is_number(v)


def _cell(grid, r: int, c: int):
    return grid[r][c] if 0 <= r < len(grid) and c < len(grid[r]) else None


def spread(grid, h: int, cols: dict[int, Any], is_number: Callable[[Any], bool],
           is_period: Callable[[Any], bool]) -> dict[int, Any]:
    """A year printed once over several columns (a merged header, or a blank cell beside it) belongs to each
    column that has its own heading on the next row and figures below. Returns the columns with those added."""
    out = dict(cols)
    width = max((len(r) for r in grid), default=0)
    for c in sorted(cols):
        if not _is_text(_cell(grid, h + 1, c), is_number) or is_period(_cell(grid, h + 1, c)):
            continue
        for k in range(c + 1, width):
            sub = _cell(grid, h + 1, k)
            if k in cols or _cell(grid, h, k) not in (None, "") or not _is_text(sub, is_number) or is_period(sub):
                break
            if not any(is_number(_cell(grid, r, k)) for r in range(h + 2, len(grid))):
                break
            out[k] = cols[c]
    return dict(sorted(out.items()))


def heading(grid, h: int, c: int, first: int, is_number: Callable[[Any], bool]) -> str:
    """The words over column c: its own header cell, the cell under it, and the group heading above it."""
    parts = [v.strip() for r in (h, h + 1) if _is_text(v := _cell(grid, r, c), is_number)
             # the row under the header is data, not a second heading, once it holds a figure ("5%", "n.m." beside 40)
             and (r == h or not any(is_number(x) or (isinstance(x, str) and re.search(r"\d", x))
                                    for x in grid[r][first:]))]
    if h > 0:
        # a group heading ("Quantity" | "Value") stands over the first of its columns. One text alone on the
        # row is a caption for the whole table, not a group
        over = [(k, v) for k in range(first, len(grid[h - 1])) if _is_text(v := grid[h - 1][k], is_number)]
        if len(over) >= 2:
            left = [v for k, v in over if k <= c]
            if left:
                parts.append(left[-1].strip())
    return " ".join(parts)


def is_quantity(text: str) -> bool:
    """A count or a physical measure, not money. 'Value (MT basis)' names money and stays."""
    return bool(QUANTITY.search(text)) and not MONEY.search(text)


def money_columns(cands: list[int], heads: dict[int, str]) -> list[int]:
    """The candidate columns of one period that may hold its amount, best basis only: quantities, rates and
    percentages are out; an amount net of tax is preferred to a gross one. Empty when none holds money."""
    left = [c for c in cands if not is_quantity(heads[c])
            and not (NOT_AMOUNT.search(heads[c]) and not MONEY.search(heads[c]))]
    if len(left) < 2:
        return left
    net = [c for c in left if NET.search(heads[c]) and not GROSS.search(heads[c])]
    return net or [c for c in left if not GROSS.search(heads[c])] or left
