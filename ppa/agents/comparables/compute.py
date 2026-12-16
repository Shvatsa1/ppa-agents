"""Peer filters, leverage and the optional peer-export reader. No model calls."""
from __future__ import annotations

import math
import re
from datetime import date, datetime
from pathlib import Path

import pandas as pd

from ppa.config import load_yaml
from ppa.intake.doc_text import norm
from ppa.market.beta import trading_as_of, unlever

CRORE = 10_000_000
APPROVE = "Approve"
RETRY = "Retry"

DEFAULTS = {
    "beta_windows_years": [2, 3, 5],
    "beta_frequency": "weekly",
    "default_window_years": 2,
    "default_index": "Nifty 500",
    "index_options": ["Nifty 500", "Nifty 50", "sector"],
    "beta_type": "raw",
    "selection_stat": "median",
    "de_basis": "point",
    "debt_includes_leases": True,
    "unlever_tax": "effective_3y",
    "statutory_tax_rate": None,
    "max_candidates": 40,
    "min_similarity": 3,
    "target_peer_count": 10,
    "min_peers": 4,
    "max_zero_return_weeks": 0.20,
    "auto_approve": False,
    "write_peer_table": True,
    "us_index": "SP500",
    "us_unlever_tax": 0.21,
}

US_PREFIX = "US:"


def is_us(symbol: str | None) -> bool:
    """A US peer is typed as US:SYMBOL (for example US:AAPL); anything else is an NSE symbol."""
    return bool(symbol) and str(symbol).upper().startswith(US_PREFIX)


def us_ticker(symbol: str) -> str:
    return str(symbol)[len(US_PREFIX):].upper() if is_us(symbol) else str(symbol).upper()

SHORT_HISTORY = "trading history shorter than the beta window"
THINLY_TRADED = "thinly traded"
OUTSIDE_RANGE = "beta/leverage outside usual range"
LEASE_SPLIT_MISSING = "lease split not available"
REMOVED = "removed by the consultant"
NOT_CLOSEST = "not among the closest peers"

_MONTHS = {"jan": 1, "feb": 2, "mar": 3, "apr": 4, "may": 5, "jun": 6,
           "jul": 7, "aug": 8, "sep": 9, "oct": 10, "nov": 11, "dec": 12}


def load_settings() -> dict:
    data = load_yaml("comparables")
    out = dict(DEFAULTS)
    for key in DEFAULTS:
        if key in data:
            out[key] = data[key]
    return out


def settings_from(options: dict | None, answered: list[str]) -> dict:
    """YAML defaults, then ctx.options, then each answered beta-settings line in order."""
    out = load_settings()
    options = options or {}
    extra = options.get("settings") if isinstance(options.get("settings"), dict) else {}
    for key in DEFAULTS:
        if key in options:
            out[key] = options[key]
        if key in extra:
            out[key] = extra[key]
    for text in answered:
        out.update(parse_settings_answer(text))
    out["default_window_years"] = int(out["default_window_years"])
    out["min_similarity"] = int(out["min_similarity"])
    out["target_peer_count"] = int(out["target_peer_count"])
    out["min_peers"] = int(out["min_peers"])
    out["max_candidates"] = int(out["max_candidates"])
    out["beta_windows_years"] = [int(y) for y in out["beta_windows_years"]]
    return out


def parse_settings_answer(text: str) -> dict:
    out: dict = {}
    if not text:
        return out
    window = re.search(r"\bwindow\s*[=:]?\s*(\d+)", text, re.I)
    if window:
        out["default_window_years"] = int(window.group(1))
    us_index = re.search(r"\bus_index\s*[=:]\s*([A-Za-z0-9^]+)", text, re.I)
    if us_index:
        out["us_index"] = us_index.group(1).strip().upper()
        text = text[:us_index.start()] + text[us_index.end():]
    index = re.search(r"\bindex\s*[=:]\s*([^;\n]+)", text, re.I)
    if index:
        out["default_index"] = index.group(1).strip()
    if re.search(r"\bblume\b", text, re.I):
        out["beta_type"] = "blume"
    elif re.search(r"\braw\b", text, re.I):
        out["beta_type"] = "raw"
    if re.search(r"\bmean\b", text, re.I):
        out["selection_stat"] = "mean"
    elif re.search(r"\bmedian\b", text, re.I):
        out["selection_stat"] = "median"
    return out


def is_approve(text: str | None) -> bool:
    return re.sub(r"\s+", " ", text or "").strip().casefold() == APPROVE.casefold()


def is_retry(text: str | None) -> bool:
    return (text or "").strip().casefold() == RETRY.casefold()


def peer_edits(text: str | None) -> tuple[list[str], list[str]]:
    if not text or is_approve(text):
        return [], []
    adds: list[str] = []
    drops: list[str] = []
    for sign, sym in re.findall(r"([+-])\s*((?:US:)?[A-Za-z][A-Za-z0-9&.]{0,20})", text, re.I):
        (adds if sign == "+" else drops).append(sym.upper())
    adds += [s.upper() for s in re.findall(r"\badd\s+([A-Za-z][A-Za-z0-9&]{0,20})", text, re.I)]
    drops += [s.upper() for s in re.findall(r"\bremove\s+([A-Za-z][A-Za-z0-9&]{0,20})", text, re.I)]
    return _unique(adds), _unique(drops)


def manual_leverage(text: str | None) -> dict[str, tuple[float, float]]:
    """`ABCD debt=10 equity=200` in INR crore. Later mentions of a symbol replace earlier ones."""
    found: dict[str, tuple[float, float]] = {}
    pattern = re.compile(
        r"\b([A-Za-z][A-Za-z0-9&]{0,20})\b\s+debt\s*[=:]?\s*([0-9]+(?:\.[0-9]+)?)"
        r"\s+equity\s*[=:]?\s*([0-9]+(?:\.[0-9]+)?)", re.I)
    for sym, debt, equity in pattern.findall(text or ""):
        found[sym.upper()] = (float(debt), float(equity))
    return found


def quote_in(quote: str | None, text: str | None) -> bool:
    cleaned = norm(quote or "").strip(" .\"'")
    if len(cleaned) < 6:
        return False
    return cleaned in norm(text or "")


def selection_stat(values, stat: str) -> float | None:
    nums = [float(v) for v in values if v is not None and not (isinstance(v, float) and math.isnan(v))]
    if not nums:
        return None
    if stat == "mean":
        return sum(nums) / len(nums)
    nums.sort()
    mid = len(nums) // 2
    if len(nums) % 2:
        return nums[mid]
    return (nums[mid - 1] + nums[mid]) / 2


def selection_formula(stat: str, column: str, first: int, last: int) -> str:
    name = "AVERAGE" if stat == "mean" else "MEDIAN"
    return f"={name}({column}{first}:{column}{last})"


def beta_key(years: int, index: str) -> str:
    return f"{int(years)}y|{index}"


def sector_index_name(industry: str | None) -> str | None:
    """Index name from config/market/indices.yaml. None when that file has no match."""
    if not industry:
        return None
    sectors = load_yaml("market/indices").get("sectors") or {}
    key = industry.strip().casefold()
    if key in sectors:
        return sectors[key]
    for label, index in sectors.items():
        label_key = str(label).casefold()
        if key == label_key or key in label_key or label_key in key:
            return index
    return None


def resolve_index(settings: dict, industry: str | None, available: list[str] | None) -> str | None:
    """The index the default beta uses. None when the pack does not have it."""
    chosen = settings.get("default_index") or "Nifty 500"
    if chosen == "sector":
        chosen = sector_index_name(industry)
    if not chosen:
        return None
    if available is not None and chosen not in available:
        return None
    return chosen


def index_plan(settings: dict, industry: str | None, available: list[str] | None) -> list[tuple[str, str | None]]:
    """(label, pack index name or None when that option is unavailable)."""
    have = set(available) if available is not None else None
    out = []
    for option in settings.get("index_options") or []:
        if option == "sector":
            name = sector_index_name(industry)
            if name is None or (have is not None and name not in have):
                out.append(("sector", None))
            else:
                out.append((name, name))
            continue
        if have is not None and option not in have:
            out.append((option, None))
        else:
            out.append((option, option))
    return out


TARGET_ITSELF = "the target itself"
_SUFFIXES = re.compile(r"\b(?:limited|ltd|private|pvt|inc|incorporated|corp|corporation|plc|llc|co|company)\b")


def _company_key(text: str | None) -> str:
    """Company key: lower case, letters and digits only, company suffixes dropped: 'Tata Elxsi Ltd.' -> 'tataelxsi'."""
    words = _SUFFIXES.sub(" ", re.sub(r"[^a-z0-9 ]+", " ", (text or "").casefold()))
    return "".join(words.split())


def mark_target(peers: list[dict], target_names: list[str]) -> None:
    """Flag a candidate that is the company being valued, by its symbol or its name."""
    names = {_company_key(n) for n in target_names if _company_key(n)}
    if not names:
        return
    for peer in peers:
        if _company_key(peer.get("symbol")) in names or _company_key(peer.get("name")) in names:
            peer["is_target"] = True
    if any(p.get("is_target") for p in peers):
        return
    # a deal often gives a short name ("Acme" for Acme Components Limited): the one company whose name starts
    # with it is the target. Two or more could be group companies, so none is picked.
    for name in target_names:
        want = _SUFFIXES.sub(" ", re.sub(r"[^a-z0-9 ]+", " ", (name or "").casefold())).split()
        if len("".join(want)) < 4:
            continue
        hits = [p for p in peers
                if re.sub(r"[^a-z0-9 ]+", " ", (p.get("name") or "").casefold()).split()[:len(want)] == want]
        if len(hits) == 1:
            hits[0]["is_target"] = True
            return


def apply_filters(peers: list[dict], settings: dict) -> None:
    """Set status and exclusion_reason on each peer. Typed peers keep a beta outside the usual range."""
    for peer in peers:
        if peer.get("is_target"):
            peer["status"] = "excluded"
            peer["exclusion_reason"] = TARGET_ITSELF
            continue
        if peer.get("forced_out"):
            peer["status"] = "excluded"
            peer["exclusion_reason"] = REMOVED
            continue
        reason = _exclude(peer, settings)
        peer["status"] = "excluded" if reason else "included"
        peer["exclusion_reason"] = reason
    _cap(peers, settings)


def _exclude(peer: dict, settings: dict) -> str | None:
    typed = peer.get("source") == "typed"
    if not typed:
        similarity = peer.get("similarity")
        if peer.get("include") is False or similarity is None or similarity < int(settings["min_similarity"]):
            return f"business not comparable: {peer.get('reason') or 'not comparable'}"
    if peer.get("insufficient") or peer.get("levered") is None:
        if peer.get("levered") is None and not peer.get("insufficient"):
            return "beta could not be estimated"
        return SHORT_HISTORY
    if not typed and (peer.get("leverage") or {}).get("stale_balance_sheet"):
        return f"latest balance sheet is {peer['leverage'].get('debt_period')}"
    zero = peer.get("zero_share")
    if zero is not None and zero > float(settings["max_zero_return_weeks"]):
        return THINLY_TRADED
    levered = peer.get("levered")
    de = peer.get("de")
    if not typed and (levered <= 0 or levered > 3 or (de is not None and de > 2.0)):
        return OUTSIDE_RANGE
    if de is None:
        return "leverage not available"
    if peer.get("unlevered") is None:
        return "tax rate not available"
    return None


def _cap(peers: list[dict], settings: dict) -> None:
    included = [p for p in peers if p.get("status") == "included"]
    included.sort(key=lambda p: (-(p.get("similarity") or 0), -(p.get("rank_cap") or 0), p.get("symbol") or ""))
    keep = {p["symbol"] for p in included[: int(settings["target_peer_count"])]}
    for peer in included:
        if peer["symbol"] not in keep:
            peer["status"] = "excluded"
            peer["exclusion_reason"] = NOT_CLOSEST


def trim_candidates(candidates: list[dict], settings: dict) -> list[dict]:
    """Keep every typed, export and web-search name, then fill up to max_candidates by market cap."""
    protected = [c for c in candidates if c.get("source") in ("typed", "export", "web")]
    rest = [c for c in candidates if c.get("source") not in ("typed", "export", "web")]
    rest.sort(key=lambda c: (-(c.get("market_cap_cr") or 0), c.get("symbol") or ""))
    room = max(0, int(settings["max_candidates"]) - len(protected))
    if len(protected) >= int(settings["max_candidates"]):
        return protected
    return protected + rest[:room]


def dedupe(candidates: list[dict]) -> list[dict]:
    rank = {"typed": 0, "export": 1, "web": 2, "industry": 3, "screener_peer": 4}
    best: dict[str, dict] = {}
    for candidate in candidates:
        symbol = candidate.get("symbol")
        if not symbol:
            continue
        previous = best.get(symbol)
        if previous is None or rank.get(candidate.get("source"), 9) < rank.get(previous.get("source"), 9):
            best[symbol] = candidate
    return list(best.values())


def period_end(label: str) -> date | None:
    text = str(label or "").strip()
    iso = re.fullmatch(r"(\d{4})-(\d{2})-(\d{2})", text)
    if iso:
        try:
            return date(int(iso.group(1)), int(iso.group(2)), int(iso.group(3)))
        except ValueError:
            return None
    named = re.fullmatch(r"([A-Za-z]{3,9})\s+(\d{4})", text)
    if named:
        month = _MONTHS.get(named.group(1).casefold()[:3])
        if not month:
            return None
        year = int(named.group(2))
        return _month_end(year, month)
    return None


def minus_months(day: date, months: int) -> date:
    month = day.month - months
    year = day.year
    while month <= 0:
        month += 12
        year -= 1
    return date(year, month, min(day.day, _month_end(year, month).day))


def latest_column(columns: dict | None, on: date) -> tuple[str, date] | None:
    best: tuple[str, date] | None = None
    for label, _value in (columns or {}).items():
        end = period_end(str(label))
        if end is None or end > on:
            continue
        if best is None or end > best[1]:
            best = (str(label), end)
    return best


def as_rate(value: float) -> float:
    number = float(value)
    if abs(number) > 1:
        number = number / 100.0
    return number


def clip_tax(rate: float) -> float:
    return min(0.40, max(0.0, float(rate)))


def tax_from_profit_loss(table: dict | None, on: date) -> tuple[float | None, str]:
    row = _row(table, ("Tax %", "Tax", "Effective tax rate"))
    dated = []
    for label, value in (row or {}).items():
        end = period_end(str(label))
        if end is None or end > on or value is None:
            continue
        dated.append((end, as_rate(value)))
    dated.sort()
    take = dated[-3:]
    if not take:
        return None, "missing"
    mean = sum(v for _, v in take) / len(take)
    return clip_tax(mean), f"effective_{len(take)}y"


def shares_from_capital(equity_crore, face_value) -> float | None:
    if equity_crore is None or face_value is None:
        return None
    face = float(face_value)
    if face <= 0:
        return None
    return float(equity_crore) * CRORE / face


def market_value_crore(close_raw, shares) -> float | None:
    if close_raw is None or shares is None:
        return None
    if float(close_raw) <= 0 or float(shares) <= 0:
        return None
    return float(close_raw) * float(shares) / CRORE


def approximate_mve(market_cap, close_asof, close_latest) -> float | None:
    """Screener's current market cap scaled by the adjusted-price ratio. This is a value, not a share count."""
    if market_cap is None or close_asof is None or close_latest is None:
        return None
    if float(close_latest) <= 0:
        return None
    return float(market_cap) * float(close_asof) / float(close_latest)


def debt_equity(debt, equity) -> float | None:
    if debt is None or equity is None or float(equity) <= 0:
        return None
    return float(debt) / float(equity)


def debt_amount(borrowings, breakdown: dict | None, include_leases: bool) -> tuple[float | None, str | None]:
    if borrowings is None:
        return None, None
    if include_leases:
        return float(borrowings), None
    if not breakdown:
        return float(borrowings), LEASE_SPLIT_MISSING
    lease = 0.0
    found = False
    for key, value in breakdown.items():
        if "lease" in str(key).casefold() and value is not None:
            found = True
            lease += float(value)
    if not found:
        return float(borrowings), LEASE_SPLIT_MISSING
    return max(0.0, float(borrowings) - lease), None


def price_on(series: pd.Series | None, day: date) -> tuple[float | None, date | None]:
    if series is None or len(series) == 0:
        return None, None
    hit = trading_as_of(series, day)
    if hit is None:
        return None, None
    for raw, value in zip(series.index, series.tolist()):
        if _as_date(raw) == hit and value is not None:
            try:
                number = float(value)
            except (TypeError, ValueError):
                continue
            if not math.isnan(number):
                return number, hit
    return None, hit


def point_leverage(page, on: date, close_raw, close_adj_asof, close_adj_latest,
                   shares_info: dict | None, split_or_bonus: bool, settings: dict,
                   breakdown: dict | None) -> dict:
    """D/E at the valuation date. Amounts stay in INR crore."""
    tables = _tables(page)
    balance = tables.get("balance-sheet") or {}
    profit = tables.get("profit-loss") or {}
    borrowings_row = _row(balance, ("Borrowings", "Borrowing"))
    period = latest_column(borrowings_row, on)
    borrowings = borrowings_row.get(period[0]) if period and borrowings_row else None
    debt, lease_note = debt_amount(borrowings, breakdown, bool(settings.get("debt_includes_leases", True)))
    equity_row = _row(balance, ("Equity Capital", "Share Capital", "Equity Share Capital"))
    equity_pick = latest_column(equity_row, on) if equity_row else None
    equity_cap = equity_row.get(equity_pick[0]) if equity_pick and equity_row else None
    face = _field(page, "face_value")
    shares = None
    shares_source = None
    action_note = None
    if shares_info and shares_info.get("shares"):
        shares = float(shares_info["shares"])
        shares_source = shares_info.get("source") or "pack"
        mve = market_value_crore(close_raw, shares)
    elif equity_cap is not None and face:
        shares = shares_from_capital(equity_cap, face)
        shares_source = "equity capital / face value"
        mve = market_value_crore(close_raw, shares)
        if split_or_bonus:
            action_note = "split or bonus between the balance-sheet date and today; face value is today's"
    else:
        mve = approximate_mve(_field(page, "market_cap"), close_adj_asof, close_adj_latest)
        shares_source = "approximate"
    tax, tax_source = tax_from_profit_loss(profit, on)
    stale = bool(period and period[1] < minus_months(on, 15))
    return {
        "debt_cr": debt,
        "debt_period": period[0] if period else None,
        "debt_period_end": period[1].isoformat() if period else None,
        "debt_basis": _field(page, "basis") or "consolidated",
        "lease_note": lease_note,
        "shares": shares,
        "shares_source": shares_source,
        "close_raw": close_raw,
        "market_cap_cr": mve,
        "de": debt_equity(debt, mve),
        "tax": tax,
        "tax_source": tax_source,
        "stale_balance_sheet": stale,
        "corporate_action_note": action_note,
        "unit": "INR_crore",
    }


def fill_missing_tax(rows: list[dict]) -> None:
    known = [r["tax"] for r in rows if r.get("tax") is not None]
    fallback = selection_stat(known, "median")
    if fallback is None:
        return
    for row in rows:
        if row.get("tax") is None:
            row["tax"] = fallback
            row["tax_source"] = "peer_median"


def attach_unlevered(peer: dict, settings: dict) -> None:
    if settings.get("unlever_tax") == "statutory":
        rate = settings.get("statutory_tax_rate")
        peer["tax"] = float(rate) if rate is not None else None
        peer["tax_source"] = "statutory"
    beta = peer.get("levered")
    de = peer.get("de")
    tax = peer.get("tax")
    if beta is None or de is None or tax is None:
        peer["unlevered"] = None
        return
    peer["unlevered"] = unlever(beta, de, tax)


def page_bits(page) -> dict:
    about = _field(page, "about") or ""
    return {
        "name": _field(page, "name"),
        "about": about,
        "about_excerpt": about[:800],
        "sector": _field(page, "sector"),
        "industry_label": _field(page, "industry"),
        "market_cap_cr": _field(page, "market_cap"),
        "basis": _field(page, "basis"),
    }


def coverage_end(payload: dict | None) -> date | None:
    if not isinstance(payload, dict):
        return None
    block = payload.get("coverage") if isinstance(payload.get("coverage"), dict) else payload
    prices = block.get("prices") if isinstance(block, dict) else None
    raw = prices.get("max_d") if isinstance(prices, dict) else None
    if raw is None:
        raw = payload.get("prices_end") or payload.get("max_d")
    return ymd(raw)


def ymd(raw) -> date | None:
    if raw is None:
        return None
    if isinstance(raw, datetime):
        return raw.date()
    if isinstance(raw, date):
        return raw
    if isinstance(raw, (int, float)) and not isinstance(raw, bool):
        number = int(raw)
        if number > 19000101:
            try:
                return date(number // 10000, (number // 100) % 100, number % 100)
            except ValueError:
                return None
    text = str(raw).strip()[:10]
    for fmt in ("%Y-%m-%d", "%Y%m%d"):
        try:
            return datetime.strptime(text, fmt).date()
        except ValueError:
            continue
    return None


def clean_ticker(value) -> str:
    if value is None:
        return ""
    if isinstance(value, float) and math.isnan(value):
        return ""
    text = str(value).strip().upper()
    if text.endswith(".0") and text[:-2].isdigit():
        return ""
    if ":" in text:
        text = text.split(":")[-1]
    return re.sub(r"[^A-Z0-9&]", "", text)


def read_peer_export(path: Path, aliases: dict | None = None) -> list[dict] | None:
    """Rows from a peer export, or None when the file is not one."""
    aliases = aliases if aliases is not None else (load_yaml("market/peer_export_columns").get("fields") or {})
    frame = _frame(path)
    if frame is None or frame.empty:
        return None
    columns = _match_columns(list(frame.columns), aliases)
    if "ticker" not in columns or not ({"levered_beta", "de", "total_debt"} & set(columns)):
        return None
    rows = []
    for record in frame.to_dict(orient="records"):
        item = {}
        for field, column in columns.items():
            item[field] = _plain(record.get(column))
        item["ticker_clean"] = clean_ticker(item.get("ticker"))
        rows.append(item)
    return rows


def closest_window(basis: str | None, settings: dict, indexes: list[str]) -> tuple[int, str]:
    years = int(settings["default_window_years"])
    text = str(basis or "")
    found = re.search(r"\b([235])\s*(?:y|yr|year)", text, re.I)
    if found:
        years = int(found.group(1))
    index = settings.get("default_index") or "Nifty 500"
    for name in indexes:
        if name and name.casefold() in text.casefold():
            index = name
            break
    return years, index


def _frame(path: Path):
    suffix = path.suffix.lower()
    if suffix in {".xlsx", ".xlsm", ".xls"}:
        return pd.read_excel(path)
    if suffix == ".csv":
        return pd.read_csv(path)
    return None


def _match_columns(headers, aliases: dict) -> dict[str, str]:
    normalised = {_header_key(header): header for header in headers}
    found = {}
    for field, names in (aliases or {}).items():
        for alias in names:
            key = _header_key(alias)
            if key in normalised:
                found[field] = normalised[key]
                break
    return found


def _header_key(text) -> str:
    return re.sub(r"[^a-z0-9/+]+", " ", str(text).strip().lower()).strip()


def _plain(value):
    if value is None:
        return None
    try:
        if pd.isna(value):
            return None
    except TypeError:
        pass
    return value


def _row(table: dict | None, names: tuple[str, ...]) -> dict | None:
    wanted = {name.casefold() for name in names}
    for key, values in (table or {}).items():
        if str(key).strip().casefold() in wanted and isinstance(values, dict):
            return values
    return None


def _tables(page) -> dict:
    if isinstance(page, dict):
        return page.get("tables") or {}
    return getattr(page, "tables", None) or {}


def _field(page, name, default=None):
    if isinstance(page, dict):
        return page.get(name, default)
    return getattr(page, name, default)


def _month_end(year: int, month: int) -> date:
    if month == 12:
        return date(year, 12, 31)
    return date(year, month + 1, 1).replace(day=1) - _one_day()


def _one_day():
    from datetime import timedelta
    return timedelta(days=1)


def _as_date(value) -> date:
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    if hasattr(value, "date") and not isinstance(value, str):
        return value.date()
    return datetime.strptime(str(value)[:10], "%Y-%m-%d").date()


def _unique(items: list[str]) -> list[str]:
    seen = []
    for item in items:
        if item not in seen:
            seen.append(item)
    return seen
