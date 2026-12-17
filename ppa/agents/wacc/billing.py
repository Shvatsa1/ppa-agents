"""Billing split by currency, from a customer file's sheet or entity names, or from a verified quote.

Patterns come from config/wacc.yaml. Longer patterns win, so "AUS" is not read as "US"
and "Pvt Ltd" is not read as "Ltd".
"""
from __future__ import annotations

import re
from collections import defaultdict
from datetime import date

from ppa.agents.wacc.compute import shares_ok

_CODE = {
    "usd": "USD", "us$": "USD", "dollar": "USD", "dollars": "USD",
    "united states": "USD", "u.s.": "USD", "america": "USD",
    "inr": "INR", "rupee": "INR", "rupees": "INR", "india": "INR",
    "aud": "AUD", "australia": "AUD",
    "gbp": "GBP", "sterling": "GBP", "pound": "GBP",
    "united kingdom": "GBP", "britain": "GBP", "u.k.": "GBP",
}


def patterns_from(cfg: dict) -> list[tuple[str, str]]:
    rows = []
    for row in cfg.get("entity_currency") or []:
        pattern = str(row.get("pattern") or "").strip().lower()
        currency = str(row.get("currency") or "").strip().upper()
        if pattern and currency:
            rows.append((pattern, currency))
    rows.sort(key=lambda item: -len(item[0]))
    return rows


def currency_from_label(text: str, patterns: list[tuple[str, str]]) -> str | None:
    folded = re.sub(r"[_\-./]+", " ", text or "").lower()
    for pattern, currency in patterns:
        if re.search(rf"(?<![a-z]){re.escape(pattern)}(?![a-z])", folded):
            return currency
    return None


def last_full_year(valuation: date, fye: str | None, years: list[int]) -> int | None:
    """Latest fiscal year in `years` that has ended on or before the valuation date.

    A year label Y is the fiscal year ending in calendar year Y.
    """
    if not years:
        return None
    if not fye or "-" not in fye:
        ended = [y for y in years if y <= valuation.year]
        return max(ended) if ended else None
    try:
        month, day = (int(p) for p in fye.split("-", 1))
    except ValueError:
        ended = [y for y in years if y <= valuation.year]
        return max(ended) if ended else None
    done = []
    for year in years:
        try:
            end = date(year, month, day)
        except ValueError:
            continue
        if end <= valuation:
            done.append(year)
    return max(done) if done else None


def _row_currency(row, patterns) -> tuple[str | None, str]:
    """`(currency, client label)`. The label is the sheet or the entity text, whichever mapped."""
    for key, value in (getattr(row, "attrs", None) or {}).items():
        blob = f"{key} {value}"
        code = re.search(r"\b(USD|INR|AUD|GBP)\b", str(value).upper())
        if code and re.search(r"currenc|ccy|country|entity|geo|region|books", str(key), re.I):
            return code.group(1), str(value).strip()
        mapped = currency_from_label(blob, patterns)
        if mapped and re.search(r"currenc|ccy|country|entity|geo|region|books", str(key), re.I):
            return mapped, str(value).strip()
    sheet = getattr(row, "sheet", None) or ""
    mapped = currency_from_label(sheet, patterns)
    if mapped:
        return mapped, sheet
    # never the row's own name: in a customer file that is the customer, which says nothing of where it is billed
    # ("Ltd" is a company in India as much as in the UK), and it would put customers on the geography table
    return None, sheet or (getattr(row, "name", "") or "")


def totals_from_rows(rows, year: int, patterns) -> dict:
    """Last-year amounts by currency, geography totals by year, and labels that did not map."""
    by_currency: dict[str, float] = defaultdict(float)
    by_label: dict[str, dict[int, float]] = defaultdict(lambda: defaultdict(float))
    unmapped: list[str] = []
    seen_unmapped: set[str] = set()
    unknown = 0.0
    for row in rows:
        currency, label = _row_currency(row, patterns)
        values = getattr(row, "values", None) or {}
        if currency is None:
            unknown += abs(float(values.get(year) or 0))
            if year in values and values[year] and label not in seen_unmapped:
                seen_unmapped.add(label)
                unmapped.append(label)
            continue
        for y, amount in values.items():
            by_label[label][int(y)] += float(amount)
        if year in values:
            by_currency[currency] += float(values[year])
    return {
        "by_currency": dict(by_currency),
        "by_label": {k: dict(v) for k, v in by_label.items()},
        "unmapped": unmapped, "unmapped_amount": unknown,
    }


def two_slots(by_currency: dict[str, float], reference: str) -> dict | None:
    """Currency 1 is the reference currency. Currency 2 is the only other currency.
    More than one other currency returns None so the consultant can group them."""
    if not by_currency:
        return None
    others = {k: v for k, v in by_currency.items() if k != reference}
    total = sum(by_currency.values())
    if total == 0:
        return None
    share1 = by_currency.get(reference, 0.0) / total
    if len(others) > 1:
        return None
    if len(others) == 0:
        return {"currency1": reference, "currency2": None, "share1": share1, "share2": 0.0,
                "grouped": {}}
    code, amount = next(iter(others.items()))
    share2 = amount / total
    return {"currency1": reference, "currency2": code, "share1": share1, "share2": share2,
            "grouped": {code: amount / total}}


def parse_grouping(answer: str, by_currency: dict[str, float], reference: str) -> dict | None:
    """`USD | INR, AUD` or an acceptance ('yes' / the option sentence). Shares are of the total."""
    total = sum(by_currency.values())
    if total == 0:
        return None
    text = (answer or "").strip()
    if text.lower() in ("yes", "y") or text.lower().startswith("use "):
        others = {k: v for k, v in by_currency.items() if k != reference}
        share1 = by_currency.get(reference, 0.0) / total
        share2 = sum(others.values()) / total
        return {"currency1": reference, "currency2": None if len(others) != 1 else next(iter(others)),
                "share1": share1, "share2": share2,
                "grouped": {k: v / total for k, v in others.items()}}
    if "|" not in text:
        return None
    left, right = text.split("|", 1)

    def codes(side: str) -> list[str]:
        return [c.strip().upper() for c in re.split(r"[,/]+", side) if c.strip()]

    g1, g2 = codes(left), codes(right)
    known = {k.upper(): v for k, v in by_currency.items()}
    if not g1 and not g2:
        return None
    share1 = sum(known.get(c, 0.0) for c in g1) / total
    share2 = sum(known.get(c, 0.0) for c in g2) / total
    if not shares_ok(share1, share2, tol=0.02):
        return None
    second = g2[0] if len(g2) == 1 else None
    return {"currency1": reference, "currency2": second, "share1": share1, "share2": share2,
            "grouped": {c: known.get(c, 0.0) / total for c in g2}}


def _currency_in(window: str) -> str | None:
    """Earliest currency name in `window`. A longer name wins when both start at the same place."""
    best: tuple[int, int, str] | None = None
    for token, code in _CODE.items():
        pos = window.find(token)
        while pos >= 0:
            before = window[pos - 1] if pos else " "
            after_at = pos + len(token)
            after = window[after_at] if after_at < len(window) else " "
            if not before.isalpha() and not after.isalpha():
                if best is None or pos < best[0] or (pos == best[0] and len(token) > best[1]):
                    best = (pos, len(token), code)
                break
            pos = window.find(token, pos + 1)
    return None if best is None else best[2]


def shares_from_text(text: str) -> dict[str, float] | None:
    """Percents in a verified sentence, each paired with the currency named before the next percent.

    "60% ... United States and 40% in India" is USD 0.6 and INR 0.4. A currency written
    just before the percent ("USD 60%") is used when nothing follows it. Returned shares
    are decimals. None when they do not add to about 1.
    """
    if not text:
        return None
    found: dict[str, float] = defaultdict(float)
    matches = list(re.finditer(r"(\d+(?:\.\d+)?)\s*%", text))
    lowered = text.lower()
    for index, match in enumerate(matches):
        end = matches[index + 1].start() if index + 1 < len(matches) else min(len(text), match.end() + 80)
        currency = _currency_in(lowered[match.end():end])
        if currency is None:
            currency = _currency_in(lowered[max(0, match.start() - 40):match.start()])
        if currency is None:
            continue
        found[currency] += float(match.group(1)) / 100.0
    if len(found) < 1:
        return None
    if abs(sum(found.values()) - 1.0) > 0.02:
        return None
    return dict(found)


def shares_from_answer(text: str) -> dict[str, float] | None:
    """A typed split: "INR 80%, USD 20%", "80% INR and 20% USD", "INR 100" or just "INR"."""
    text = (text or "").strip()
    if re.fullmatch(r"(?:all\s+)?([A-Za-z]{3})", text):
        return {text[-3:].upper(): 1.0}
    found: dict[str, float] = defaultdict(float)
    for part in re.split(r"[,;\n]+|\band\b", text):
        number = re.search(r"\d+(?:\.\d+)?", part)
        code = re.search(r"\b[A-Z]{3}\b", part)
        currency = code.group(0) if code else _currency_in(part.lower())
        if number and currency:
            found[currency] += float(number.group(0)) / 100
    return dict(found) if found and abs(sum(found.values()) - 1) <= 0.005 else shares_from_text(text)


def interest_sentence(text: str) -> str | None:
    """A sentence that states an interest rate, copied from the document, or None."""
    if not text:
        return None
    match = re.search(
        r"[^.|\n]{0,100}interest(?:\s+rate)?[^.|\n]{0,60}?(\d+(?:\.\d+)?)\s*%[^.|\n]{0,80}",
        text, re.I)
    if not match:
        return None
    sentence = re.sub(r"\s+", " ", match.group(0)).strip()
    return sentence[:200]


def weighted_crp(grouped_shares: dict[str, float], crp_by_currency: dict[str, float]) -> float | None:
    """Billing-weighted CRP of the currencies grouped into one slot. None if a country is missing."""
    total = sum(grouped_shares.values())
    if total == 0:
        return 0.0
    acc = 0.0
    for code, share in grouped_shares.items():
        if code not in crp_by_currency:
            return None
        acc += share * crp_by_currency[code]
    return acc / total


def top_geographies(by_label: dict[str, dict[int, float]], periods: list[int], limit: int = 3) -> list[tuple[str, dict[int, float]]]:
    if not periods:
        return []
    latest = periods[-1]
    ranked = sorted(by_label.items(), key=lambda item: -item[1].get(latest, 0.0))
    return ranked[:limit]
