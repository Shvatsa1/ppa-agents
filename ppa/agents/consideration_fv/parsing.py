"""Parse amounts, dates and rates the earn-out agent has to read. No valuation arithmetic."""
from __future__ import annotations

import re
from datetime import date, datetime

from ppa.intake import doc_text, units

_MONTHS = {
    "jan": 1, "feb": 2, "mar": 3, "apr": 4, "may": 5, "jun": 6,
    "jul": 7, "aug": 8, "sep": 9, "oct": 10, "nov": 11, "dec": 12,
}
_NUM = re.compile(r"\(?-?\d[\d,]*(?:\.\d+)?\)?")
_ISO = re.compile(r"\b(20\d{2})-(\d{2})-(\d{2})\b")
_DMY = re.compile(
    r"\b(\d{1,2})(?:st|nd|rd|th)?\s+([A-Za-z]{3,9}),?\s+(20\d{2})\b", re.I)
_MDY = re.compile(
    r"\b([A-Za-z]{3,9})\s+(\d{1,2})(?:st|nd|rd|th)?,?\s+(20\d{2})\b", re.I)
_SLASH = re.compile(r"\b(\d{1,2})[./](\d{1,2})[./](20\d{2})\b")


def norm_quote(text: str) -> str:
    return doc_text.norm(text).strip(" .\"'")


def quote_in_text(quote: str, corpus: str) -> bool:
    """True when `quote` appears in `corpus` after whitespace normalisation."""
    q = norm_quote(quote or "")
    if len(q) < 6 or not corpus:
        return False
    return q in norm_quote(corpus)


def quotes_verified(quotes: list, corpus: str) -> bool:
    texts = []
    for q in quotes or []:
        if isinstance(q, str):
            texts.append(q)
        elif isinstance(q, dict):
            texts.append(q.get("quote") or "")
        else:
            texts.append(getattr(q, "quote", "") or "")
    if not texts:
        return False
    return all(quote_in_text(t, corpus) for t in texts)


def parse_date(text: str | None) -> date | None:
    """A specific date. Numeric dates with both parts ≤ 12 are left unread (day/month unclear)."""
    if not text:
        return None
    raw = " ".join(str(text).split())
    m = _ISO.search(raw)
    if m:
        return _safe(int(m.group(1)), int(m.group(2)), int(m.group(3)))
    m = _DMY.search(raw)
    if m and _MONTHS.get(m.group(2).lower()[:3]):
        return _safe(int(m.group(3)), _MONTHS[m.group(2).lower()[:3]], int(m.group(1)))
    m = _MDY.search(raw)
    if m and _MONTHS.get(m.group(1).lower()[:3]):
        return _safe(int(m.group(3)), _MONTHS[m.group(1).lower()[:3]], int(m.group(2)))
    for fmt in ("%d-%b-%Y", "%d-%B-%Y", "%d %b %Y", "%d %B %Y"):
        try:
            return datetime.strptime(raw, fmt).date()
        except ValueError:
            continue
    m = _SLASH.search(raw)
    if m:
        a, b, y = int(m.group(1)), int(m.group(2)), int(m.group(3))
        if a > 12 and b <= 12:
            return _safe(y, b, a)
        if b > 12 and a <= 12:
            return _safe(y, a, b)
        return None
    return None


def _safe(year: int, month: int, day: int) -> date | None:
    try:
        return date(year, month, day)
    except ValueError:
        return None


def parse_price_answer(text: str) -> tuple[float | None, date | None]:
    """'250 2024-06-30' → (250.0, date). The date is taken out before the amount is read."""
    if not text:
        return None, None
    found = parse_date(text)
    rest = _ISO.sub(" ", text)
    rest = _DMY.sub(" ", rest)
    rest = _MDY.sub(" ", rest)
    amount = _first_number(rest)
    return amount, found


def _first_number(text: str) -> float | None:
    m = _NUM.search(text or "")
    if not m:
        return None
    return _number_token(m.group(0))


def _number_token(token: str) -> float:
    neg = token.startswith("(") or token.startswith("-")
    n = float(token.replace(",", "").strip("()"))
    return -abs(n) if neg else n


def parse_rate_trio(text: str) -> list[float] | None:
    """Three rates. A number above 1, or one written with %, is percent and becomes a decimal."""
    found = re.findall(r"\d+(?:\.\d+)?\s*%?", text or "")
    if len(found) < 3:
        return None
    return [as_decimal(tok) for tok in found[:3]]


def as_decimal(token: str) -> float:
    pct = "%" in token
    n = float(token.replace("%", "").strip())
    if pct or n > 1:
        return n / 100.0
    return n


def parse_one_rate(text: str) -> float | None:
    m = re.search(r"\d+(?:\.\d+)?\s*%?", text or "")
    if not m:
        return None
    return as_decimal(m.group(0))


def parse_money(text: str | None, deal_currency: str, base_unit: str,
                stated_currency: str | None = None) -> dict:
    """Parse an amount as written.

    Returns value (in `base_unit` when the currency converts), unit, currency, fx (True when a
    rate is required), and ok. A bare number takes `stated_currency` or the deal currency and is
    treated as major units of that currency, then converted into the base unit.
    """
    out = {"value": None, "unit": None, "currency": None, "fx": False, "ok": False, "absolute": None}
    if not text or not str(text).strip():
        return out
    parsed = units.parse_amount(text)
    bare = False
    if parsed:
        absolute, cur = parsed
    else:
        m = _NUM.search(text)
        if not m:
            return out
        absolute = _number_token(m.group(0))
        cur = (stated_currency or deal_currency or "INR").upper()
        bare = True
        low = text.lower()
        scale = 1.0
        if re.search(r"\b(crores?|cr)\b", low):
            scale = 1e7
        elif re.search(r"\b(lakhs?|lacs?)\b", low):
            scale = 1e5
        elif re.search(r"\b(billion|bn)\b", low):
            scale = 1e9
        elif re.search(r"\b(million|mn)\b", low):
            scale = 1e6
        elif re.search(r"\b(thousand|k)\b", low):
            scale = 1e3
        absolute *= scale
    cur = cur.upper()
    out["absolute"] = absolute
    out["currency"] = cur
    deal = (deal_currency or "INR").upper()
    if cur != deal:
        out["fx"] = True
        out["unit"] = cur
        out["value"] = absolute
        out["ok"] = True
        return out
    try:
        out["value"] = units.convert(absolute, cur, base_unit)
        out["unit"] = base_unit
        out["ok"] = True
    except (ValueError, KeyError):
        out["value"] = absolute
        out["unit"] = cur
        out["fx"] = True
        out["ok"] = True
    if bare and out["ok"]:
        out["bare"] = True
    return out


def apply_fx(parsed: dict, rate: float, deal_currency: str, base_unit: str) -> float | None:
    """`rate` is deal-currency major units per 1 unit of the foreign currency."""
    if parsed.get("absolute") is None or rate is None:
        return None
    in_deal = parsed["absolute"] * rate
    try:
        return units.convert(in_deal, deal_currency, base_unit)
    except (ValueError, KeyError):
        return None


def years_between(start: date, end: date, day_count: float = 365.0) -> float:
    return (end - start).days / float(day_count)


def pv_factor(rate: float, years: float) -> float:
    """1 / (1 + rate) ^ years. A payment on or before the valuation date has factor 1."""
    if years <= 0:
        return 1.0
    return 1.0 / (1.0 + rate) ** years


def nearest_tenor(rates: list[float | None], years: float) -> tuple[float | None, int | None]:
    """`rates[0]` is the 1-year rate. Ties go to the shorter tenor."""
    available = [(i, r) for i, r in enumerate(rates) if r is not None]
    if not available:
        return None, None
    target = years if years > 0 else 1.0
    i, r = min(available, key=lambda ir: (abs((ir[0] + 1) - target), ir[0]))
    return r, i + 1
