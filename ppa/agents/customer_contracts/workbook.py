"""Order book details: B32 in thousands, and the detail table when the setting is on.

Only a filled or overridden total is written. A suggested or unanswered total leaves the cell blank.
"""
from __future__ import annotations

from ppa.config import flag
from ppa.excel.contributions import CellWrite
from ppa.excel import cells

SHEET = cells.sheet("order_book.table")
HEADERS = ["Customer", "SOW", "Period", "Amount", "Stub amount", "Source"]
_MAX_LINES = 195                     # D6:D200 under the header on row 5


def model_writes(state) -> list:
    cc = _section(state)
    if not cc:
        return []
    total = cc.get("b32_thousands") or {}
    if not isinstance(total, dict):
        return []
    status = total.get("status")
    value = total.get("value")
    if status not in ("filled", "overridden") or value is None:
        return []
    writes = [CellWrite(
        *cells.ref("order_book.total"), float(value), number_format="#,##0.00",
        agent="customer_contracts", state_path="intangibles.customer_contracts.b32_thousands",
        status=status, sources=tuple(total.get("sources") or ()))]
    if flag("ORDER_BOOK_WRITE_DETAIL", True):
        lines = _lines(cc)
        if lines:
            block = [HEADERS] + lines[:_MAX_LINES]
            writes.append(CellWrite(
                *cells.ref("order_book.anchor"), rows=block, agent="customer_contracts",
                state_path="intangibles.customer_contracts.rows", status=status))
    return writes


def _section(state) -> dict:
    intang = state.intangibles if hasattr(state, "intangibles") else (state.get("intangibles") if isinstance(state, dict) else {})
    return (intang or {}).get("customer_contracts") or {}


def _lines(cc: dict) -> list[list]:
    out = []
    for row in cc.get("rows") or []:
        source = row.get("source") or {}
        where = ", ".join(str(source.get(k)) for k in ("file", "sheet", "row") if source.get(k))
        periods = row.get("lines") or []
        if not periods:
            periods = [{
                "period": ", ".join((row.get("period_amounts") or {}).keys()),
                "amount": sum((row.get("period_amounts") or {}).values()) if row.get("period_amounts") else None,
                "stub_amount": row.get("stub_amount"),
            }]
        for line in periods:
            out.append([
                row.get("customer") or "",
                row.get("sow") or "",
                line.get("period") or "",
                line.get("amount"),
                line.get("stub_amount"),
                where,
            ])
    return out
