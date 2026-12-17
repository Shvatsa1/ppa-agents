"""Tax rate, opening loss and other adjustments. The model quotes; this module parses and chooses nothing
until the consultant answers."""
from __future__ import annotations

import re
from datetime import date, datetime

from ppa.intake import doc_text, units
from openpyxl.utils import get_column_letter, range_boundaries

from ppa.excel import cells

# Pages worth sending. The spec names these topics; "demand" is included as written.
PAGE_HINT = re.compile(
    r"tax\s*rate|rate\s+of\s+tax|losses?\s+carried\s+forward|carried\s+forward|"
    r"unabsorbed\s+depreciation|\bNOL\b|net\s+operating\s+loss|\bexposure\b|\bdemand\b",
    re.I,
)

_ADJ_FIRST_COL, _, _ADJ_LAST_COL, _ = range_boundaries(cells.cell("dcf.adjustments"))
PERIOD_COLUMNS = [get_column_letter(c) for c in range(_ADJ_FIRST_COL, _ADJ_LAST_COL + 1)]     # D..J
ADJUSTMENT_ROWS = list(cells.block_rows("dcf.adjustments"))                                  # 19, 21 .. 35
DCF_PERIODS = 7

_MONTHS = {
    "jan": 1, "january": 1, "feb": 2, "february": 2, "mar": 3, "march": 3,
    "apr": 4, "april": 4, "may": 5, "jun": 6, "june": 6, "jul": 7, "july": 7,
    "aug": 8, "august": 8, "sep": 9, "sept": 9, "september": 9,
    "oct": 10, "october": 10, "nov": 11, "november": 11, "dec": 12, "december": 12,
}
_UTILISED = re.compile(
    r"complet\w*\s+utili[sz]ed|fully\s+(?:utili[sz]ed|used|absorbed)|no\s+(?:brought[- ]forward|opening)\s+loss",
    re.I,
)
_RATE = re.compile(r"(\d+(?:\.\d+)?)\s*(%|percent|per\s*cent)?", re.I)
_PAIR = re.compile(
    r"([+-]?(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?)\s+in\s+([A-Za-z][A-Za-z0-9]*)",
    re.I,
)
_SCALED = re.compile(
    r"([+-]?(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?)\s*"
    r"(crores?|cr|lakhs?|lacs?|millions?|mn|billions?|bn|thousands?)",
    re.I,
)
_CURRENCIES = (
    ("INR", re.compile(r"\b(india|indian|inr)\b", re.I)),
    ("USD", re.compile(r"\b(united states|u\.s\.a\.|u\.s\.|usa|usd|us)\b", re.I)),
    ("AUD", re.compile(r"\b(australia|australian|aud|aus)\b", re.I)),
    ("GBP", re.compile(r"\b(united kingdom|britain|british|\buk\b|gbp)\b", re.I)),
    ("EUR", re.compile(r"\b(europe|eurozone|eur)\b", re.I)),
)
_KNOWN = {"INR", "USD", "AUD", "GBP", "EUR"}


def select_pages(pages: list[tuple[int, str]], limit: int = 25) -> list[tuple[int, str]]:
    """Pages that mention a tax rate, a carried loss, an exposure or a demand. At most `limit`."""
    hit = [(n, t) for n, t in pages if t and PAGE_HINT.search(t)]
    return hit[:limit]


def parse_rate(text: str | None) -> float | None:
    """'25.17%' -> 0.2517. A bare number above 1 is treated as a percent; 1 or below is already a decimal."""
    if not text:
        return None
    m = _RATE.search(text.replace(",", ""))
    if not m:
        return None
    number = float(m.group(1))
    if m.group(2) or number > 1:
        return number / 100.0
    return number


def pct_text(rate: float) -> str:
    shown = f"{rate * 100:.4f}".rstrip("0").rstrip(".")
    return f"{shown}%"


def number_of(value) -> float | None:
    if isinstance(value, dict):
        raw = value.get("value")
    elif hasattr(value, "value") and hasattr(value, "set_by"):
        raw = value.value
    else:
        raw = value
    if isinstance(raw, bool) or raw is None:
        return None
    if isinstance(raw, (int, float)):
        return float(raw)
    return None


def sources_of(value) -> list[dict]:
    raw = value.sources if hasattr(value, "sources") else (value.get("sources") if isinstance(value, dict) else [])
    out = []
    for src in raw or []:
        out.append(src.model_dump() if hasattr(src, "model_dump") else dict(src))
    return out


def projection_periods(financials) -> list[str]:
    stated = list(getattr(financials, "periods_estimate", None) or [])
    if stated:
        return stated
    found: list[str] = []
    for line in (getattr(financials, "projections", None) or {}).values():
        for period in line or {}:
            if period not in found:
                found.append(period)
    return found


def period_column(period: str, periods: list[str]) -> str | None:
    folded = {p.casefold(): i for i, p in enumerate(periods)}
    index = folded.get((period or "").casefold())
    if index is None or index >= len(PERIOD_COLUMNS):
        return None
    return PERIOD_COLUMNS[index]


def effective_rates(historicals: dict) -> list[dict]:
    """Total tax divided by profit before tax, one figure per actual year. Years with PBT at or below 0 are skipped."""
    pbt = (historicals or {}).get("pbt") or {}
    tax = (historicals or {}).get("total_tax") or {}
    out = []
    for period in pbt:
        profit = number_of(pbt[period])
        charge = number_of(tax.get(period))
        if profit is None or profit <= 0 or charge is None:
            continue
        out.append({
            "period": period,
            "rate": charge / profit,
            "basis": "effective",
            "jurisdiction": "",
            "reasoning": f"Total tax divided by profit before tax for {period}.",
            "sources": sources_of(tax.get(period)) or sources_of(pbt[period]),
        })
    return out


def jurisdiction_currency(name: str | None) -> str | None:
    text = name or ""
    if text.upper() in _KNOWN:
        return text.upper()
    for code, pattern in _CURRENCIES:
        if pattern.search(text):
            return code
    return None


def billing_shares(wacc: dict | None) -> dict[str, float]:
    """Currency code -> share, from the cost-of-capital billing split when it names currencies."""
    billing = (wacc or {}).get("billing") or {}
    shares = billing.get("shares") or {}
    names = billing.get("currencies") or billing.get("names") or {}
    out: dict[str, float] = {}
    for key, raw in shares.items():
        weight = number_of(raw)
        if weight is None:
            continue
        code = jurisdiction_currency(str(key))
        if code is None:
            code = jurisdiction_currency(str(names.get(key) or ""))
        if code is None:
            continue
        out[code] = float(weight)
    return out


def blend_rate(rates_by_jurisdiction: dict[str, float], wacc: dict | None) -> float | None:
    """A revenue-weighted blend. Returned only to be shown. The caller does not select it."""
    if len(rates_by_jurisdiction) < 2:
        return None
    weights = billing_shares(wacc)
    if not weights:
        return None
    mapped: dict[str, float] = {}
    for name, rate in rates_by_jurisdiction.items():
        code = jurisdiction_currency(name)
        if code is None or code not in weights:
            return None
        mapped[code] = rate
    if set(mapped) != set(weights):
        return None
    total = sum(weights.values())
    if total <= 0 or abs(total - 1) > 0.02:
        return None
    return sum(mapped[code] * weights[code] / total for code in mapped)


def parse_as_of(text: str | None) -> date | None:
    if not text:
        return None
    iso = re.search(r"(\d{4})-(\d{2})-(\d{2})", text)
    if iso:
        return _date(int(iso.group(1)), int(iso.group(2)), int(iso.group(3)))
    dmy = re.search(r"\b(\d{1,2})[./](\d{1,2})[./](\d{4})\b", text)
    if dmy:
        return _date(int(dmy.group(3)), int(dmy.group(2)), int(dmy.group(1)))
    long = re.search(r"\b(\d{1,2})\s+([A-Za-z]+)\s+(\d{4})\b", text)
    if long and long.group(2).lower() in _MONTHS:
        return _date(int(long.group(3)), _MONTHS[long.group(2).lower()], int(long.group(1)))
    month_first = re.search(r"\b([A-Za-z]+)\s+(\d{1,2}),?\s+(\d{4})\b", text)
    if month_first and month_first.group(1).lower() in _MONTHS:
        return _date(int(month_first.group(3)), _MONTHS[month_first.group(1).lower()], int(month_first.group(2)))
    return None


def _date(year: int, month: int, day: int) -> date | None:
    try:
        return date(year, month, day)
    except ValueError:
        return None


def parse_valuation_date(text: str | None) -> date | None:
    if not text:
        return None
    try:
        return datetime.strptime(text[:10], "%Y-%m-%d").date()
    except ValueError:
        return None


def _scale_unit(word: str) -> str:
    low = word.lower()
    if low.startswith("crore") or low == "cr":
        return "INR_crore"
    if low.startswith("lakh") or low.startswith("lac"):
        return "INR_lakh"
    if low.startswith("billion") or low == "bn":
        return "INR"  # handled below in absolute rupees; billion is not in FACTORS as a name
    if low.startswith("million") or low == "mn":
        return "INR_mn"
    if low.startswith("thousand"):
        return "INR_thousand"
    return "INR"


def parse_loss_amount(text: str | None, stated_unit: str | None, base_unit: str) -> tuple[float | None, str]:
    """A loss in the deal's base unit, negative. 0 when the text says the loss was fully used.

    The second value is a short reason when the amount cannot be parsed.
    """
    if not text or not text.strip():
        return None, "no amount was written"
    if _UTILISED.search(text):
        return 0.0, ""
    parsed = units.parse_amount(text)
    if parsed is not None:
        absolute, currency = parsed
        origin = currency  # absolute currency units, e.g. INR
        try:
            amount = units.convert(absolute, origin, base_unit)
        except (ValueError, KeyError) as exc:
            return None, str(exc)
        return -abs(amount), ""
    detected = units.detect_unit([text, stated_unit or ""])
    scaled = _SCALED.search(text)
    if scaled:
        number = float(scaled.group(1).replace(",", ""))
        unit = detected or _scale_unit(scaled.group(2))
        if unit == "INR" and scaled.group(2).lower().startswith("billion"):
            number = number * 1e9
            unit = "INR"
        try:
            amount = units.convert(number, unit, base_unit)
        except (ValueError, KeyError) as exc:
            return None, str(exc)
        return -abs(amount), ""
    if detected:
        bare = re.search(r"([+-]?(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?)", text)
        if bare:
            number = float(bare.group(1).replace(",", ""))
            try:
                amount = units.convert(number, detected, base_unit)
            except (ValueError, KeyError) as exc:
                return None, str(exc)
            return -abs(amount), ""
    return None, "the amount could not be read"


def verify_quote(quote: str, pages: list[tuple[int, str]]) -> int | None:
    """Page the quote appears on, or None when it is not in the text."""
    if not quote or not quote.strip():
        return None
    return doc_text.locate(quote, pages)


def choose_loss(losses: list[dict], valuation: date | None) -> tuple[dict | None, str]:
    """One pool for the template.

    Returns (loss, reason) where reason is 'one', 'several', 'after' or 'none'.
    Several jurisdictions are not combined. Kinds in the same jurisdiction on the chosen date are summed,
    because the sheet has one loss balance.
    """
    usable = [row for row in losses if row.get("verified") and row.get("amount") is not None]
    if not usable:
        return None, "none"
    names = {(row.get("jurisdiction") or "unspecified").casefold() for row in usable}
    if len(names) > 1:
        return None, "several"
    if valuation is not None:
        dated = [row for row in usable if row.get("as_of") and row["as_of"] <= valuation]
        future = [row for row in usable if row.get("as_of") and row["as_of"] > valuation]
        if dated:
            chosen_date = max(row["as_of"] for row in dated)
            pool = [row for row in dated if row["as_of"] == chosen_date]
            return _sum_pool(pool), "one"
        if future and not any(row.get("as_of") is None for row in usable):
            return None, "after"
    undated = [row for row in usable if not row.get("as_of")]
    if undated:
        return _sum_pool(undated), "one"
    return None, "none"


def _sum_pool(rows: list[dict]) -> dict:
    amount = sum(row["amount"] for row in rows)
    first = dict(rows[0])
    first["amount"] = amount
    first["parts"] = len(rows)
    return first


def exceptional_by_period(projections: dict, periods: list[str],
                          base_unit: str | None = None) -> dict[str, dict]:
    """Projected exceptional items as positive amounts (the DCF row subtracts them).

    With `base_unit`, a stated same-currency scale is converted. A missing unit is kept and
    marked `guess`. A different currency is marked `fx` and is not a usable amount.
    """
    from ppa.intake.units import FACTORS, convert
    line = (projections or {}).get("exceptional_items") or {}
    out: dict[str, dict] = {}
    for period, raw in line.items():
        amount = number_of(raw)
        if amount is None or amount == 0:
            continue
        unit = raw.get("unit") if isinstance(raw, dict) else getattr(raw, "unit", None)
        basis = None
        foreign = None
        shown = abs(amount)
        if base_unit and unit and unit in FACTORS and unit != base_unit:
            if unit.split("_")[0] != base_unit.split("_")[0]:
                basis = "fx"
                foreign = unit.split("_")[0]
                shown = None
            else:
                shown = abs(convert(amount, unit, base_unit))
                basis = "clear"
        elif base_unit and not unit:
            basis = "guess"
        entry = {
            "value": shown,
            "period": period,
            "column": period_column(period, periods),
            "status": "suggested",
            "set_by": "dcf",
            "reasoning": "Projected exceptional items. A positive amount reduces EBIT.",
            "sources": sources_of(raw),
        }
        if basis:
            entry["unit_basis"] = basis
        if foreign:
            entry["foreign"] = foreign
        out[period] = entry
    return out


def parse_adjustment_text(text: str | None, periods: list[str]):
    """'none', a {label, by_period} dict, or None when the answer is not an amount list."""
    if text is None:
        return None
    stripped = text.strip()
    if re.fullmatch(r"none|no|no adjustments?", stripped, re.I):
        return "none"
    pairs = list(_PAIR.finditer(stripped))
    if not pairs:
        return None
    label = stripped[:pairs[0].start()].strip(" ,;:-") or "Other adjustment"
    by_period = {}
    for match in pairs:
        period = match.group(2)
        amount = abs(float(match.group(1).replace(",", "")))
        by_period[period] = {
            "value": amount,
            "period": period,
            "column": period_column(period, periods),
            "status": "overridden",
            "set_by": "user:analyst",
            "reasoning": "Named by the consultant.",
            "sources": [],
        }
    return {"label": label, "by_period": by_period}


def loss_amount_from_answer(answer: str) -> float | None:
    """A typed opening loss. Stored negative, except 0 when the answer says none or zero."""
    if _UTILISED.search(answer) or re.search(r"\b(none|zero)\b", answer, re.I):
        return 0.0
    match = re.search(r"[-+]?\d+(?:,\d{3})*(?:\.\d+)?", answer)
    if not match:
        return None
    return -abs(float(match.group().replace(",", "")))
