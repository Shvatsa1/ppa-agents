"""The canonical FSA line-item catalogue (config/fsa_line_items.yaml + local overlay) and the
deterministic subtotal arithmetic. The model never computes these numbers."""
from __future__ import annotations

import re
from dataclasses import dataclass
from functools import lru_cache

from ppa import config


@dataclass(frozen=True)
class LineItem:
    id: str
    label: str
    statement: str            # pnl | bs
    section: str
    is_subtotal: bool
    formula: tuple[tuple[int, str], ...] = ()   # ((+1, "a"), (-1, "b"), ...)
    template_sign: int = 1                      # -1: written into GT's sheet as a negative number
    fallback_input: str | None = None           # input line that carries this total when no detail is given
    writes_to: str | None = None                # no row of its own on GT's sheet: shown on this line's row
    write_sign: int = 1                         # sign used when shown on another line's row
    memo: bool = False                          # Master Data only: no row on GT's sheets (capital expenditure)


def parse_formula(expr: str) -> tuple[tuple[int, str], ...]:
    terms, sign = [], 1
    for tok in re.findall(r"[+-]|[a-z_][a-z0-9_]*", expr or ""):
        if tok in "+-":
            sign = 1 if tok == "+" else -1
        else:
            terms.append((sign, tok))
            sign = 1
    return tuple(terms)


@lru_cache(maxsize=1)
def catalog() -> tuple[LineItem, ...]:
    raw = config.load_yaml("fsa_line_items").get("line_items", [])
    return tuple(LineItem(id=r["id"], label=r["label"], statement=r["statement"], section=r.get("section", ""),
                          is_subtotal=bool(r.get("is_subtotal")),
                          formula=parse_formula(r.get("subtotal_formula", "")),
                          template_sign=-1 if int(r.get("template_sign", 1)) < 0 else 1,
                          fallback_input=r.get("fallback_input"), writes_to=r.get("writes_to"),
                          write_sign=-1 if int(r.get("write_sign", 1)) < 0 else 1,
                          memo=bool(r.get("memo"))) for r in raw)


def by_id() -> dict[str, LineItem]:
    return {li.id: li for li in catalog()}


def items(statement: str | None = None, inputs_only: bool = False) -> list[LineItem]:
    return [li for li in catalog() if (statement is None or li.statement == statement)
            and (not inputs_only or not li.is_subtotal)]


def compute_subtotals(values: dict[str, float]) -> dict[str, float]:
    """Given input values for one period, return every subtotal (missing inputs count as 0).
    Subtotals are evaluated in catalog order, so later subtotals can use earlier ones."""
    out = dict(values)
    for li in catalog():
        if li.is_subtotal:
            out[li.id] = sum(sign * out.get(ref, 0.0) for sign, ref in li.formula)
    return out


EXPENSE_SECTIONS = {"cogs", "operating_expenses", "tax", "d_and_a", "finance"}
EXPENSE_IDS = {"exceptional_items"}
LIABILITY_SECTIONS = {"equity", "non_current_liabilities", "current_liabilities"}


def is_expense(item_id: str) -> bool:
    li = by_id().get(item_id)
    return bool(li) and (li.section in EXPENSE_SECTIONS or li.id in EXPENSE_IDS)
