"""Rule-based sheet classifier. The model fallback for low-confidence sheets is added in Step 4."""
from __future__ import annotations

import re

SHEET_TYPES = ["pnl", "bs", "cashflow", "projections", "customer_list", "order_book", "headcount",
               "fixed_asset_register", "notes", "other"]
SUPPORTING_TYPES = ["customer_list", "order_book", "headcount", "fixed_asset_register"]

_NAME_RULES: list[tuple[str, str]] = [
    (r"\b(p\s*&\s*l|pnl|p\s*and\s*l|profit|income\s*statement|is)\b", "pnl"),
    (r"\b(bs|balance\s*sheet|b/s)\b", "bs"),
    (r"\b(cash\s*flow|cfs|cf)\b", "cashflow"),
    (r"\b(projection|forecast|budget|plan|bp|pfi)\b", "projections"),
    (r"\b(order\s*book|backlog|unexecuted|open\s*orders?)\b", "order_book"),
    (r"\b(headcount|head\s*count|employees?|manpower|workforce|staff|payroll)\b", "headcount"),
    (r"\b(customer|client)s?\b", "customer_list"),
    (r"\b(far|fixed\s*asset|asset\s*register)\b", "fixed_asset_register"),
    (r"\b(note|schedule)s?\b", "notes"),
]

_CONTENT_RULES: dict[str, list[str]] = {
    "pnl": ["revenue from operations", "turnover", "net sales", "ebitda", "profit before tax",
            "employee benefit", "finance cost", "depreciation"],
    "bs": ["total assets", "trade receivables", "sundry debtors", "share capital", "reserves",
           "borrowings", "equity and liabilities", "property, plant"],
    "cashflow": ["cash flow from operating", "operating activities", "investing activities",
                 "financing activities"],
    "order_book": ["order value", "unexecuted", "backlog", "order book", "po number", "purchase order"],
    "headcount": ["designation", "grade", "headcount", "ctc", "employee code", "date of joining"],
    # revenue by customer: an account column beside geography, currency or vertical columns. A P&L that
    # mentions "revenue from contracts with customers" scores one of these at most, and more P&L words.
    "customer_list": ["customer name", "client name", "account name", "account (", "customer id", "client id",
                      "sold to", "bill to", "ccy", "geo", "vertical", "by customer", "customer-wise",
                      "customer wise", "top customers"],
}


# work not yet won: a sales pipeline lists the same columns as an order book and is not one
_NOT_FIRM = re.compile(r"\b(pipeline|unsigned|prospects?|proposals?|opportunit(?:y|ies)|leads)\b", re.I)


def classify_sheet(name: str, first_col: list[str], texts: list[str]) -> tuple[str, str]:
    """Return (classification, confidence)."""
    found, confidence = _classify(name, first_col, texts)
    if found == "order_book" and _NOT_FIRM.search(name.replace("_", " ")):
        return "other", "medium"
    return found, confidence


def _classify(name: str, first_col: list[str], texts: list[str]) -> tuple[str, str]:
    lname = name.lower()
    by_name = next((cls for pat, cls in _NAME_RULES if re.search(pat, lname)), None)

    blob = " ".join(first_col + texts[:300]).lower()
    scores = {cls: sum(1 for kw in kws if kw in blob) for cls, kws in _CONTENT_RULES.items()}
    if scores.get("customer_list", 0) < 2:
        scores["customer_list"] = 0     # one customer word is common in a plan or a note; a list shows several
    best, hits = max(scores.items(), key=lambda kv: kv[1])

    if by_name and (by_name == best or hits == 0):
        return by_name, "high" if hits else "medium"
    if hits >= 3:
        return best, "high" if not by_name else "medium"
    if hits >= 1:
        return best, "low"
    if by_name:
        return by_name, "low"
    return "other", "low"
