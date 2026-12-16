"""Pay basis, unit and currency. Totals are compared with FSA employee benefit expense in Python."""
from __future__ import annotations

import re
import statistics
from datetime import date

from ppa import config
from ppa.intake.mapper import normalise_label
from ppa.intake.units import FACTORS, detect_unit

# Searched when the header does not state a unit. Millions and crores are used only when the header says so.
SILENT_UNITS = (("units", 1.0), ("thousands", 1_000.0), ("lakh", 100_000.0))
STATED_UNIT = {
    "INR": ("units", 1.0), "USD": ("units", 1.0),
    "INR_thousand": ("thousands", 1_000.0), "USD_thousand": ("thousands", 1_000.0), "thousand": ("thousands", 1_000.0),
    "INR_lakh": ("lakh", 100_000.0),
    "INR_mn": ("million", 1_000_000.0), "USD_mn": ("million", 1_000_000.0),
    "INR_crore": ("crore", 10_000_000.0),
}
# Spec 04's entity tokens, longest match wins. Used when config/wacc.yaml has no table yet.
_DEFAULT_ENTITY = (
    ("pvt ltd", "INR"), ("private limited", "INR"), ("india", "INR"),
    ("pty ltd", "AUD"), ("pty", "AUD"), ("australia", "AUD"), ("aus", "AUD"),
    ("united kingdom", "GBP"), ("uk", "GBP"), ("ltd", "GBP"),
    ("united states", "USD"), ("usa", "USD"), ("us", "USD"),
)
_CURRENCY_WORDS = {
    "inr": "INR", "rs": "INR", "rupee": "INR", "rupees": "INR",
    "usd": "USD", "dollar": "USD", "dollars": "USD",
    "aud": "AUD", "gbp": "GBP", "eur": "EUR", "sgd": "SGD", "aed": "AED", "cad": "CAD",
}
_NON_EMPLOYEE = re.compile(r"\b(contractors?|consultants?|interns?|freelancers?)\b", re.I)
_EXITED = re.compile(r"\b(exit|resigned|resign|terminated|inactive|separated|abscond|relieved|left)\b", re.I)
_RATE = re.compile(
    r"\b(?P<cur>USD|AUD|GBP|EUR|SGD|AED|CAD)\b\s*(?:=|/|per|:)?\s*(?:INR|Rs\.?|₹)?\s*(?P<rate>\d+(?:\.\d+)?)",
    re.I,
)


def within_25(annualised: float, fsa_absolute: float) -> bool:
    if not fsa_absolute:
        return False
    return abs(annualised - fsa_absolute) / abs(fsa_absolute) <= 0.25 + 1e-9


def fsa_employee_cost_absolute(state) -> tuple[float | None, str | None]:
    """Last actual year of employee benefit expense, in absolute currency units. Expenses may be stored negative."""
    hist = (state.financials.historicals or {}).get("employee_costs") or {}
    if not hist:
        return None, None
    order = list(state.financials.periods_actual or [])
    keys = [p for p in order if p in hist] or list(hist)
    chosen = None
    for period in reversed(keys):
        val = hist.get(period)
        value = val.get("value") if isinstance(val, dict) else getattr(val, "value", None)
        if value is not None:
            chosen = (period, float(value))
            break
    if chosen is None:
        return None, None
    factor = FACTORS.get(state.deal.base_unit or "", 1.0)
    return abs(chosen[1]) * factor, chosen[0]


def stated_unit(texts: list[str]) -> tuple[str, float] | None:
    code = detect_unit([t for t in texts if t])
    if not code:
        return None
    return STATED_UNIT.get(code)


def choose_scale(raw_sum: float, basis: str | None, unit: tuple[str, float] | None,
                 fsa_absolute: float | None) -> dict:
    """Pick basis and unit. A header that already says both is kept even when it misses the FSA figure."""
    bases = [basis] if basis else ["annual", "monthly"]
    units = [unit] if unit else list(SILENT_UNITS)
    best = None
    for b in bases:
        mult = 12.0 if b == "monthly" else 1.0
        for name, factor in units:
            annualised = raw_sum * mult * factor
            gap = abs(annualised - fsa_absolute) if fsa_absolute else None
            close = fsa_absolute is not None and within_25(annualised, fsa_absolute)
            rank = (0 if close else 1, gap if gap is not None else 1e99, 0 if b == "annual" else 1)
            if best is None or rank < best[0]:
                best = (rank, {
                    "basis": b, "unit": name, "factor": factor, "annualised": annualised,
                    "within": close, "header_stated": bool(basis) and bool(unit),
                })
    assert best is not None
    return best[1]


def entity_table() -> list[tuple[str, str]]:
    raw = config.load_yaml("wacc")
    table = raw.get("entity_currency") or raw.get("entity_currencies")
    if isinstance(table, dict) and table:
        return [(str(k), str(v).upper()) for k, v in table.items()]
    return [(k, v) for k, v in _DEFAULT_ENTITY]


def currency_for_entity(name: str | None, table: list[tuple[str, str]] | None = None) -> str | None:
    n = normalise_label(name or "")
    if not n:
        return None
    hits = []
    for token, cur in (table if table is not None else entity_table()):
        t = normalise_label(token)
        if t and re.search(rf"(?:^| ){re.escape(t)}(?: |$)", n):
            hits.append((len(t), cur))
    if not hits:
        return None
    hits.sort(reverse=True)
    return hits[0][1]


def normalise_currency(value: str | None) -> str | None:
    if not value:
        return None
    text = value.strip()
    if "₹" in text or re.search(r"\bRs\.?\b", text, re.I):
        return "INR"
    if "A$" in text or "AU$" in text:
        return "AUD"
    if "£" in text:
        return "GBP"
    if "€" in text:
        return "EUR"
    if "$" in text:
        return "USD"
    n = normalise_label(text).split(" ")[0]
    if n in _CURRENCY_WORDS:
        return _CURRENCY_WORDS[n]
    if re.fullmatch(r"[a-z]{3}", n):
        return n.upper()
    return None


def row_currency(row: dict, deal_currency: str, table: list[tuple[str, str]]) -> str | None:
    stated = normalise_currency(row.get("currency"))
    if stated:
        return stated
    return currency_for_entity(row.get("entity"), table) or deal_currency


def find_stated_rates(texts: list[str], deal_currency: str) -> dict[str, dict]:
    """Rates written in the file, as deal-currency units per 1 foreign unit. A number below 1 is ignored."""
    found: dict[str, dict] = {}
    deal = (deal_currency or "INR").upper()
    for text in texts:
        if not text or len(text) > 400:
            continue
        for m in _RATE.finditer(text):
            cur = m.group("cur").upper()
            if cur == deal:
                continue
            rate = float(m.group("rate"))
            if rate < 1:
                continue
            quote = text.strip()[:200]
            prev = found.get(cur)
            if prev and abs(prev["rate"] - rate) / rate > 0.01:
                prev["conflict"] = True
            elif prev is None:
                found[cur] = {"rate": rate, "quote": quote}
    return found


def is_non_employee(value: str | None) -> bool:
    return bool(value and _NON_EMPLOYEE.search(value))


def is_exited_status(value: str | None) -> bool:
    return bool(value and _EXITED.search(value))


def active_at(row: dict, valuation: date | None) -> str | None:
    """None when the row stays. Otherwise why it was dropped: exited, or other."""
    if is_exited_status(row.get("status")):
        return "exited"
    if valuation is None:
        return None
    joined = row.get("joining_date")
    if isinstance(joined, date) and joined > valuation:
        return "other"
    left = row.get("exit_date")
    if isinstance(left, date) and left <= valuation:
        return "exited"
    return None


def median(values: list[float]) -> float | None:
    return statistics.median(values) if values else None


def parse_rates_answer(answer: str) -> dict[str, float]:
    """'USD=83.2, AUD=55' -> {USD: 83.2}."""
    out = {}
    for cur, rate in re.findall(r"\b([A-Za-z]{3})\s*[=:]\s*(\d+(?:\.\d+)?)", answer or ""):
        out[cur.upper()] = float(rate)
    return out
