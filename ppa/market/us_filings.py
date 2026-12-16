"""Debt, shares and D/E from SEC EDGAR company facts.

The User-Agent is `SEC_USER_AGENT` in `local/.env`. If it is unset, nothing is
requested. The value is a contact string and is never written into code, config
or an error message.

Total debt uses the tags in `config/market/us.yaml`, taken from the latest
10-K or 10-Q filed on or before the date. A total and its parts are never both
added. Where a filing tags long-term debt together with capital leases, that
line is used and finance leases are not added again. Commercial paper is added
when no broader short-term line already includes it; notes and loans payable
are that broader line when they are at least as large as the paper. Operating
leases are not debt. Every number keeps its tag, accession, period end and form.

Market value of equity is the share count times the unadjusted chart close
(the `close` field, not the dividend-adjusted close) on the last session on or
before the as-of date. D/E is debt divided by that equity. The division is done
here, not by a model.

Raw company-facts and ticker files are saved under the pack directory before
they are parsed. A file fetched on or after the as-of date is reused.
"""
from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import date, timedelta
from pathlib import Path

from ppa.config import setting
from ppa.market.httpclient import Throttle
from ppa.market.rawstore import save_raw
from ppa.market.us_prices import (
    MarketDataError,
    _metas,
    _retry_get,
    close_on,
    load_us_config,
    prices_root,
    share_series,
)

_FORMS = {"10-K", "10-Q", "20-F", "40-F"}
_SKIP_LEASE = ("Payment", "Undiscounted", "RightOfUse")
_OTHER_HINTS = ("CommercialPaper", "NotesPayable", "LoansPayable", "BondsPayable", "Debenture", "LineOfCredit", "Borrowing")
_OTHER_SKIP = ("Payment", "Undiscounted", "Proceeds", "Repayment", "Issuance", "FairValue", "RightOfUse")


class SecUserAgentMissing(MarketDataError):
    """SEC was not called because local/.env has no SEC_USER_AGENT."""


def sec_user_agent() -> str:
    value = setting("SEC_USER_AGENT")
    if value is None or not str(value).strip():
        raise SecUserAgentMissing(
            "SEC_USER_AGENT is not set. Add it to local/.env "
            "(the User-Agent SEC asks for, including contact details). No request was sent."
        )
    return str(value).strip()


@dataclass
class Fact:
    taxonomy: str
    tag: str
    value: float
    unit: str
    period_end: date
    filed: date
    form: str
    accession: str

    def as_dict(self) -> dict:
        return {
            "taxonomy": self.taxonomy,
            "tag": self.tag,
            "value": self.value,
            "unit": self.unit,
            "period_end": self.period_end.isoformat(),
            "filed": self.filed.isoformat(),
            "form": self.form,
            "accession": self.accession,
        }


def parse_facts(payload: dict) -> list[Fact]:
    """Instant facts only. A row with a start date is a duration and is not a balance."""
    found: list[Fact] = []
    facts = payload.get("facts") or {}
    if not isinstance(facts, dict):
        return found
    for taxonomy, concepts in facts.items():
        if not isinstance(concepts, dict):
            continue
        for tag, concept in concepts.items():
            units = (concept or {}).get("units") or {}
            if not isinstance(units, dict):
                continue
            for unit, rows in units.items():
                if not isinstance(rows, list):
                    continue
                for row in rows:
                    if not isinstance(row, dict) or row.get("start"):
                        continue
                    fact = _fact(taxonomy, tag, unit, row)
                    if fact is not None:
                        found.append(fact)
    return found


def _fact(taxonomy: str, tag: str, unit: str, row: dict) -> Fact | None:
    if not row.get("end") or row.get("val") is None or not row.get("filed") or not row.get("form"):
        return None
    if not _form_ok(str(row["form"])):
        return None
    try:
        return Fact(
            taxonomy=str(taxonomy),
            tag=str(tag),
            value=float(row["val"]),
            unit=str(unit),
            period_end=date.fromisoformat(str(row["end"])[:10]),
            filed=date.fromisoformat(str(row["filed"])[:10]),
            form=str(row["form"]),
            accession=str(row.get("accn") or ""),
        )
    except (TypeError, ValueError):
        return None


def _form_ok(form: str) -> bool:
    base = form.upper().replace("/A", "")
    return base in _FORMS


def latest_statement(facts: list[Fact], as_of: date) -> Fact | None:
    """Latest 10-K or 10-Q on or before `as_of`, judged from instant dollar facts.

    The period end is the date with the most facts on that filing, which is the
    balance-sheet column rather than a one-off subsequent event. An older filing
    is not used just because it still carries a tag the new filing dropped.
    """
    pool = [fact for fact in facts if fact.unit == "USD" and fact.period_end <= as_of and fact.filed <= as_of]
    if not pool:
        return None
    filed = max(fact.filed for fact in pool)
    on_day = [fact for fact in pool if fact.filed == filed]
    end_counts: dict[date, int] = {}
    for fact in on_day:
        end_counts[fact.period_end] = end_counts.get(fact.period_end, 0) + 1
    end = sorted(end_counts, key=lambda day: (end_counts[day], day.toordinal()))[-1]
    ended = [fact for fact in on_day if fact.period_end == end]
    counts: dict[str, int] = {}
    for fact in ended:
        counts[fact.accession] = counts.get(fact.accession, 0) + 1
    accession = sorted(counts, key=lambda name: (counts[name], name))[-1]
    for fact in ended:
        if fact.accession == accession:
            return fact
    return ended[0]


def facts_for_filing(facts: list[Fact], anchor: Fact, unit: str) -> dict[str, Fact]:
    """One fact per tag for the anchor's accession and period end."""
    chosen: dict[str, Fact] = {}
    for fact in facts:
        if fact.accession != anchor.accession or fact.period_end != anchor.period_end or fact.unit != unit:
            continue
        if fact.filed > anchor.filed:
            continue
        chosen[fact.tag] = fact
    return chosen


def select_debt(present: dict[str, Fact], cfg: dict | None = None) -> tuple[list[Fact], list[dict]]:
    """Sum a non-overlapping set. `present` is one filing's instant USD facts."""
    cfg = cfg or load_us_config()
    names = cfg.get("debt_tags") or {}
    used: list[Fact] = []
    omitted: list[dict] = []

    def take(tag: str) -> None:
        if tag in present:
            used.append(present[tag])

    def skip(tag: str, reason: str) -> None:
        if tag in present and tag not in {fact.tag for fact in used}:
            omitted.append({"tag": tag, "value": present[tag].value, "reason": reason})

    total = names.get("long_term_total") or "LongTermDebt"
    noncurrent = names.get("long_term_noncurrent") or "LongTermDebtNoncurrent"
    current = names.get("long_term_current") or "LongTermDebtCurrent"
    combined = names.get("long_term_and_lease") or "LongTermDebtAndCapitalLeaseObligations"
    combined_current = names.get("long_term_and_lease_current") or "LongTermDebtAndCapitalLeaseObligationsCurrent"
    combined_all = names.get("long_term_and_lease_including_current") or "LongTermDebtAndCapitalLeaseObligationsIncludingCurrentMaturities"
    short = names.get("short_term") or "ShortTermBorrowings"
    debt_current = names.get("debt_current") or "DebtCurrent"
    paper = names.get("commercial_paper") or "CommercialPaper"
    notes = names.get("notes_and_loans") or "NotesAndLoansPayable"
    other_short = names.get("other_short_term") or "OtherShortTermBorrowings"
    combined_names = {combined, combined_current, combined_all}

    if noncurrent in present and current in present:
        take(noncurrent)
        take(current)
        skip(total, "current and noncurrent parts already included")
        for tag in combined_names:
            skip(tag, "plain long-term parts already included")
    elif total in present:
        take(total)
        skip(noncurrent, "included in the long-term total")
        skip(current, "included in the long-term total")
        for tag in combined_names:
            skip(tag, "included in the long-term total")
    elif combined in present and combined_current in present:
        take(combined)
        take(combined_current)
        skip(combined_all, "current and noncurrent parts already included")
    elif combined_all in present:
        take(combined_all)
        skip(combined, "included in the long-term total")
        skip(combined_current, "included in the long-term total")
    elif combined in present:
        take(combined)
    elif noncurrent in present:
        take(noncurrent)
    elif current in present:
        take(current)

    used_tags = {fact.tag for fact in used}
    if short in present:
        take(short)
        skip(paper, "short-term borrowings are already included")
        skip(notes, "short-term borrowings are already included")
        skip(other_short, "short-term borrowings are already included")
        skip(debt_current, "short-term borrowings are already included; DebtCurrent often repeats the current portion")
    elif notes in present and (paper not in present or present[notes].value >= present[paper].value):
        take(notes)
        skip(paper, "notes and loans payable is at least as large and includes commercial paper")
        skip(other_short, "notes and loans payable already included")
    elif paper in present:
        take(paper)
        skip(notes, "commercial paper already included")
    elif other_short in present:
        take(other_short)
    elif debt_current in present and current not in used_tags and total not in used_tags and combined_current not in used_tags and combined_all not in used_tags:
        take(debt_current)
    else:
        skip(debt_current, "the current portion is already inside the long-term total")

    # A combined long-term line already includes capital leases. Do not add them again.
    if used_tags.isdisjoint(combined_names):
        lease_used, lease_omitted = select_finance_leases(present, cfg)
        used.extend(lease_used)
        omitted.extend(lease_omitted)
    else:
        for tag, fact in present.items():
            if tag in (cfg.get("finance_lease_tags") or {}).values() or _finance_lease_liability(tag):
                skip(tag, "capital leases are already inside the long-term line")
    return used, omitted


def select_finance_leases(present: dict[str, Fact], cfg: dict | None = None) -> tuple[list[Fact], list[dict]]:
    """Finance-lease liabilities only. Parts win over a total that repeats them."""
    cfg = cfg or load_us_config()
    configured = set((cfg.get("finance_lease_tags") or {}).values())
    tagged = {tag: fact for tag, fact in present.items() if tag in configured or _finance_lease_liability(tag)}
    if not tagged:
        return [], []
    parts = [tag for tag in tagged if tag.endswith("Current") or tag.endswith("Noncurrent")]
    omitted: list[dict] = []
    if parts:
        used = [tagged[tag] for tag in parts]
        for tag, fact in tagged.items():
            if tag not in parts:
                omitted.append({"tag": tag, "value": fact.value, "reason": "current and noncurrent finance-lease parts already included"})
        return used, omitted
    preferred = (cfg.get("finance_lease_tags") or {}).get("total") or "FinanceLeaseLiability"
    if preferred in tagged:
        chosen = preferred
    elif len(tagged) == 1:
        chosen = next(iter(tagged))
    else:
        return [], [
            {"tag": tag, "value": fact.value, "reason": "more than one finance-lease total; not summed"}
            for tag, fact in tagged.items()
        ]
    used = [tagged[chosen]]
    for tag, fact in tagged.items():
        if tag != chosen:
            omitted.append({"tag": tag, "value": fact.value, "reason": "finance-lease total already included"})
    return used, omitted


def _finance_lease_liability(tag: str) -> bool:
    if any(piece in tag for piece in _SKIP_LEASE):
        return False
    return "FinanceLease" in tag and "Liability" in tag


def other_debt_tags(present: dict[str, Fact], used: list[Fact], omitted: list[dict] | None = None) -> list[dict]:
    """Borrowings on the same filing that were not summed and not deliberately left out. Reported, not added."""
    skipped = {fact.tag for fact in used}
    skipped.update(row["tag"] for row in (omitted or []))
    found = []
    for tag, fact in sorted(present.items()):
        if tag in skipped or not _other_debt(tag):
            continue
        found.append(fact.as_dict())
    return found


def _other_debt(tag: str) -> bool:
    if any(piece in tag for piece in _OTHER_SKIP):
        return False
    if _finance_lease_liability(tag):
        return False
    return any(hint in tag for hint in _OTHER_HINTS)


def pick_shares(facts: list[Fact], as_of: date, cfg: dict | None = None) -> Fact | None:
    """Cover-page shares when tagged, otherwise the common-stock share count. Latest instant on or before `as_of`."""
    cfg = cfg or load_us_config()
    order = [str(tag) for tag in (cfg.get("shares_tags") or [])]
    for unit in ("shares", "pure"):
        for tag in order:
            pool = [
                fact for fact in facts
                if fact.tag == tag and fact.unit == unit and fact.period_end <= as_of and fact.filed <= as_of
            ]
            if pool:
                pool.sort(key=lambda fact: (fact.period_end, fact.filed))
                return pool[-1]
    return None


def pick_cash(present: dict[str, Fact], cfg: dict | None = None) -> Fact | None:
    cfg = cfg or load_us_config()
    for tag in cfg.get("cash_tags") or []:
        if tag in present:
            return present[tag]
    return None


def cik_for(ticker: str, payload: dict) -> str | None:
    want = ticker.strip().upper()
    rows = payload.values() if isinstance(payload, dict) else payload
    for row in rows:
        if not isinstance(row, dict):
            continue
        if str(row.get("ticker") or "").upper() != want:
            continue
        try:
            return f"{int(row['cik_str']):010d}"
        except (KeyError, TypeError, ValueError):
            return None
    return None


def leverage_from_facts(payload: dict, as_of: date, *, symbol: str, cik: str,
                        close: float | None, price_date: date | None, close_source: str | None,
                        cfg: dict | None = None) -> dict:
    """D/E from one company-facts payload and a close. No network and no invented inputs."""
    cfg = cfg or load_us_config()
    facts = parse_facts(payload)
    anchor = latest_statement(facts, as_of)
    present: dict[str, Fact] = {}
    filing = None
    if anchor is not None:
        present = facts_for_filing(facts, anchor, "USD")
        filing = {
            "accession": anchor.accession,
            "filed": anchor.filed.isoformat(),
            "period_end": anchor.period_end.isoformat(),
            "form": anchor.form,
        }
    used, omitted = select_debt(present, cfg) if present else ([], [])
    cash = pick_cash(present, cfg)
    shares = pick_shares(facts, as_of, cfg)
    debt = sum(fact.value for fact in used) if used else None
    equity = None
    de = None
    if shares is not None and close is not None:
        equity = shares.value * close
        if debt is not None and equity:
            de = debt / equity
    return {
        "symbol": symbol,
        "cik": cik,
        "entity": payload.get("entityName"),
        "as_of": as_of.isoformat(),
        "filing": filing,
        "debt": debt,
        "tags_summed": [fact.tag for fact in used],
        "debt_components": [fact.as_dict() for fact in used],
        "debt_omitted": omitted,
        "other_debt_tags": other_debt_tags(present, used, omitted),
        "cash": None if cash is None else cash.as_dict(),
        "shares": None if shares is None else shares.as_dict(),
        "price_date": None if price_date is None else price_date.isoformat(),
        "close": close,
        "close_source": close_source,
        "market_equity": equity,
        "de": de,
    }


class EdgarClient:
    """SEC asks for at most ten requests a second. The shared throttle waits one second."""

    def __init__(self):
        self.user_agent = sec_user_agent()
        self._cfg = load_us_config()
        self._http = None
        self._throttle = Throttle()

    def __enter__(self):
        from ppa.market.httpclient import client
        self._http = client()
        return self

    def __exit__(self, *_args):
        self.close()

    def close(self) -> None:
        if self._http is not None:
            self._http.close()
            self._http = None

    def get(self, url: str) -> bytes:
        from ppa.market.httpclient import client
        headers = {"User-Agent": self.user_agent, "Accept": "application/json"}
        attempts = int(self._cfg.get("sec", {}).get("retries") or 4)
        own = self._http is None
        http = self._http or client()
        try:
            return _retry_get(http, url, self._throttle, headers, attempts)
        finally:
            if own:
                http.close()


def _cached(directory: Path, url: str, as_of: date | None) -> Path | None:
    """Newest saved body for `url`. A facts file is stale when it was fetched before `as_of`."""
    for path, meta in _metas(directory):
        if meta.get("url") != url:
            continue
        if as_of is None:
            return path
        fetched = str(meta.get("fetched_at_utc") or "")[:10]
        try:
            if date.fromisoformat(fetched) >= as_of:
                return path
        except ValueError:
            continue
    return None


def load_json(directory: Path, stem: str, url: str, client: EdgarClient | None, *,
              as_of: date | None = None) -> tuple[dict, str, bool]:
    cached = _cached(directory, url, as_of)
    if cached is not None:
        return json.loads(cached.read_bytes().decode("utf-8")), str(cached), True
    if client is None:
        raise MarketDataError(f"no saved file for {url}")
    body = client.get(url)
    path = save_raw(directory, stem, body, url, "json")
    return json.loads(body.decode("utf-8")), str(path), False


def resolve_cik(ticker: str, *, pack: Path | None = None, client: EdgarClient | None = None) -> tuple[str, str, bool]:
    cfg = load_us_config()
    url = cfg["sec"]["tickers_url"]
    directory = prices_root(pack) / "filings" / "tickers"
    payload, path, cached = load_json(directory, "company_tickers", url, client, as_of=None)
    cik = cik_for(ticker, payload)
    if cik is None and cached and client is not None:
        body = client.get(url)
        saved = save_raw(directory, "company_tickers", body, url, "json")
        payload = json.loads(body.decode("utf-8"))
        path, cached = str(saved), False
        cik = cik_for(ticker, payload)
    if cik is None:
        raise MarketDataError(f"no CIK for {ticker}")
    return cik, path, cached


def company_facts(cik: str, as_of: date, *, pack: Path | None = None,
                  client: EdgarClient | None = None) -> tuple[dict, str, bool]:
    cfg = load_us_config()
    url = cfg["sec"]["facts_url"].format(cik=cik)
    directory = prices_root(pack) / "filings" / f"CIK{cik}"
    return load_json(directory, "companyfacts", url, client, as_of=as_of)


def company_leverage(symbol: str, as_of: date, *, pack: Path | None = None,
                     client: EdgarClient | None = None,
                     close: float | None = None, price_date: date | None = None,
                     close_source: str | None = None) -> dict:
    """Debt, shares and D/E as of `as_of`. A missing price or share count leaves D/E empty."""
    cik, tickers_path, tickers_cached = resolve_cik(symbol, pack=pack, client=client)
    payload, facts_path, facts_cached = company_facts(cik, as_of, pack=pack, client=client)
    if close is None or price_date is None:
        price_date, close, close_source = _close_for(symbol, as_of, pack)
    result = leverage_from_facts(
        payload, as_of, symbol=symbol.upper(), cik=cik,
        close=close, price_date=price_date, close_source=close_source,
    )
    result["facts_path"] = facts_path
    result["facts_cached"] = facts_cached
    result["tickers_path"] = tickers_path
    result["tickers_cached"] = tickers_cached
    return result


def _close_for(symbol: str, as_of: date, pack: Path | None) -> tuple[date | None, float | None, str | None]:
    cfg = load_us_config()
    field = cfg.get("equity_field") or "close"
    start = as_of - timedelta(days=14)
    series = share_series(symbol, start, as_of, pack=pack)
    found = close_on(series.as_series(field, start, as_of), as_of)
    if found is None:
        return None, None, series.source_id
    return found[0], found[1], series.source_id
