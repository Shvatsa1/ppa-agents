"""Statements of work: keep a fact only when its quote is in the document, then flag rows.

Nothing in the order book is changed from a flag. The caller puts the flags into one question.
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import date, datetime

from ppa.intake.doc_text import locate, norm
from ppa.intake.units import parse_amount

_MARK = re.compile(r"statement of work|\bwork orders?\b|\bsows?\b", re.I)
_LONG_DATE = re.compile(
    r"\b(\d{1,2})\s+(January|February|March|April|May|June|July|August|September|October|November|December)\s+(\d{4})\b",
    re.I)
_MONTHS = {m: i for i, m in enumerate(
    ["january", "february", "march", "april", "may", "june", "july", "august", "september", "october", "november", "december"], 1)}


@dataclass
class SowFact:
    customer: str
    sow: str
    end: date | None
    absolute: float | None
    currency: str | None
    file: str


def is_sow_text(text: str) -> bool:
    return bool(_MARK.search(text or ""))


def quote_ok(quote: str, pages: list[tuple[int, str]]) -> bool:
    if not quote or len(norm(quote)) < 4:
        return False
    if locate(quote, pages):
        return True
    folded = norm(quote)
    return any(folded in norm(text) for _, text in pages)


def _end_date(quote: str) -> date | None:
    text = quote.strip()
    for fmt in ("%Y-%m-%d", "%d %B %Y", "%d %b %Y"):
        try:
            return datetime.strptime(text, fmt).date()
        except ValueError:
            continue
    found = _LONG_DATE.search(text)
    if not found:
        return None
    try:
        return date(int(found.group(3)), _MONTHS[found.group(2).lower()], int(found.group(1)))
    except ValueError:
        return None


def facts_from(items, pages: list[tuple[int, str]], file_name: str) -> tuple[list[SowFact], int]:
    """Facts whose customer quote is in the document. The second value is how many quotes were rejected."""
    kept, rejected = [], 0
    for item in items:
        if not quote_ok(item.customer_quote, pages):
            rejected += 1
            continue
        end = _end_date(item.end_quote) if item.end_quote and quote_ok(item.end_quote, pages) else None
        amount = parse_amount(item.value_quote) if item.value_quote and quote_ok(item.value_quote, pages) else None
        if item.end_quote and end is None:
            rejected += 1
        if item.value_quote and amount is None:
            rejected += 1
        sow = item.sow_quote.strip() if item.sow_quote and quote_ok(item.sow_quote, pages) else ""
        kept.append(SowFact(
            customer=item.customer_quote.strip(), sow=sow, end=end,
            absolute=amount[0] if amount else None, currency=amount[1] if amount else None,
            file=file_name))
    return kept, rejected


def flags_for(rows: list[dict], facts: list[SowFact], valuation: date, fx: dict[str, float]) -> list[str]:
    """One line per row that ended early or whose amount is above the statement-of-work value.

    `rows` carry customer, sow, and absolute (deal currency). `fx` is deal currency per 1 source
    currency, for a statement of work priced in another currency. Missing rate: the date can still
    flag; the amount is not compared.
    """
    from ppa.intake.names import normalise
    out = []
    for fact in facts:
        row = _row_for(fact, rows, normalise)
        if row is None:
            continue
        bits = []
        if fact.end and fact.end < valuation:
            bits.append(f"ends {fact.end.isoformat()}, before the valuation date")
        if fact.absolute is not None and row.get("absolute") is not None:
            sow_deal = _to_deal(fact.absolute, fact.currency, fx)
            if sow_deal is not None and row["absolute"] > sow_deal * 1.001:
                bits.append("the order-book amount is above the statement-of-work value")
        if bits:
            who = row.get("customer") or fact.customer
            ref = f", {fact.sow}" if fact.sow else ""
            out.append(f"{who}{ref} ({fact.file}): " + "; ".join(bits))
    return out


def _to_deal(absolute: float, currency: str | None, fx: dict[str, float]) -> float | None:
    if not currency:
        return None
    if currency in fx:
        return absolute * fx[currency]
    return None


def _row_for(fact: SowFact, rows: list[dict], normalise) -> dict | None:
    if fact.sow:
        key = normalise(fact.sow)
        for row in rows:
            if row.get("sow") and (normalise(row["sow"]) == key or key in normalise(row["sow"]) or normalise(row["sow"]) in key):
                return row
    key = normalise(fact.customer)
    for row in rows:
        if row.get("customer") and normalise(row["customer"]) == key:
            return row
    return None
