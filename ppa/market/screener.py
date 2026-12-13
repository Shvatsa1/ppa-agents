"""Screener pages used for peer balance sheets. Raw HTML and JSON are saved before parsing.

Values are in INR crore, as Screener prints them. A missing cell is absent, never zero.
"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from datetime import date
from urllib.parse import quote, urlencode, urljoin, urlsplit

from bs4 import BeautifulSoup

from ppa.market.httpclient import BROWSER, FetchError, Throttle, client, get_bytes
from ppa.market.paths import pack_dir
from ppa.market.rawstore import write_new

SCREENER = "https://www.screener.in"
TABLES = ("profit-loss", "balance-sheet", "quarters", "cash-flow")
_NUMBER = re.compile(r"[+-]?\d[\d,]*\.?\d*")


@dataclass
class CompanyPage:
    symbol: str
    name: str | None
    warehouse_id: str | None
    about: str | None
    sector: str | None
    industry: str | None
    industry_url: str | None
    market_cap: float | None
    face_value: float | None
    current_price: float | None
    tables: dict[str, dict[str, dict[str, float]]]
    basis: str
    unit: str = "INR crore"
    parse_notes: list[str] = field(default_factory=list)


@dataclass
class ListedCompany:
    name: str
    symbol: str | None
    market_cap: float | None


def company(symbol: str, consolidated: bool = True) -> CompanyPage:
    symbol = symbol.strip().upper()
    notes: list[str] = []
    if consolidated:
        url = f"{SCREENER}/company/{symbol}/consolidated/"
        try:
            page = _load(symbol, url, "consolidated")
        except FetchError as exc:
            if exc.status != 404:
                raise
            notes.append("consolidated page was not found")
            page = None
        if page is not None and page.tables.get("balance-sheet"):
            return page
        if page is not None:
            notes.extend(page.parse_notes)
            notes.append("consolidated page has no balance sheet")
    standalone = _load(symbol, f"{SCREENER}/company/{symbol}/", "standalone")
    standalone.parse_notes = notes + standalone.parse_notes
    return standalone


def borrowings_breakdown(company_page: CompanyPage, period: str) -> dict[str, float] | None:
    """Borrowings schedule for one balance-sheet period. None when Screener refuses."""
    if not company_page.warehouse_id:
        return None
    query = urlencode({
        "parent": "Borrowings",
        "section": "balance-sheet",
        "consolidated": "true" if company_page.basis == "consolidated" else "",
    })
    url = f"{SCREENER}/api/company/{company_page.warehouse_id}/schedules/?{query}"
    try:
        payload = json.loads(fetch_raw(url, symbol=company_page.symbol))
    except (FetchError, ValueError, json.JSONDecodeError):
        return None
    if not isinstance(payload, dict):
        return None
    out: dict[str, float] = {}
    for label, values in payload.items():
        if not isinstance(values, dict):
            continue
        number = parse_number(str(values.get(period, "")))
        if number is None:
            continue
        out[str(label).strip()] = number
    return out or None


def industry_peers(company_page: CompanyPage) -> list[ListedCompany]:
    if not company_page.industry_url:
        return []
    soup = BeautifulSoup(fetch_raw(company_page.industry_url), "html.parser")
    peers = []
    for link in soup.select("table a[href*='/company/']"):
        href = link.get("href") or ""
        peers.append(ListedCompany(
            name=link.get_text(" ", strip=True),
            symbol=_symbol_from_path(href),
            market_cap=_market_cap_near(link),
        ))
    return peers


def search(query: str) -> list[dict]:
    url = f"{SCREENER}/api/company/search/?q={quote(query)}"
    try:
        payload = json.loads(fetch_raw(url))
    except (FetchError, ValueError, json.JSONDecodeError):
        return []
    items = payload if isinstance(payload, list) else []
    if isinstance(payload, dict):
        items = payload.get("results") or payload.get("companies") or []
    out = []
    for item in items:
        if not isinstance(item, dict):
            continue
        href = str(item.get("url") or "")
        out.append({
            "name": item.get("name"),
            "url": urljoin(SCREENER, href) if href else None,
            "symbol": _symbol_from_path(href),
        })
    return out


def fetch_raw(url: str, *, symbol: str | None = None) -> bytes:
    """Return today's cached bytes, or download, save, and return them."""
    folder, page, ext = _cache_parts(url, symbol)
    directory = pack_dir() / "screener" / folder
    today = date.today().strftime("%Y%m%d")
    cached = _cached(directory, today, page, ext)
    if cached is not None:
        return cached
    content = _download(url)
    write_new(directory, f"{today}_{page}", content, url, ext)
    return content


def parse_number(value: str) -> float | None:
    text = value.strip().replace("−", "-").replace("–", "-").replace("₹", "")
    text = text.replace(",", "").replace("%", "")
    text = re.sub(r"\s*Cr\.?", "", text, flags=re.I).strip()
    if text in {"", "-", "—"}:
        return None
    match = _NUMBER.fullmatch(text)
    if not match:
        return None
    return float(match.group(0))


def _load(symbol: str, url: str, basis: str) -> CompanyPage:
    soup = BeautifulSoup(fetch_raw(url, symbol=symbol), "html.parser")
    return _parse_company(soup, symbol, basis)


def _parse_company(soup: BeautifulSoup, symbol: str, basis: str) -> CompanyPage:
    notes: list[str] = []
    tables = {}
    for key in TABLES:
        parsed = _table(soup, key)
        tables[key] = parsed
        if not parsed:
            notes.append(f"{key} table not found")
    ratios = _ratios(soup)
    links = soup.select("#company-info a[href*='/market/'], .company-links a[href*='/market/']")
    sector = links[0].get_text(" ", strip=True) if links else None
    industry = links[-1].get_text(" ", strip=True) if links else None
    industry_url = urljoin(SCREENER, links[-1].get("href")) if links else None
    holder = soup.select_one("[data-company-id]")
    heading = soup.find("h1")
    about_node = soup.select_one(".company-profile")
    if not links:
        notes.append("industry breadcrumb not found")
    return CompanyPage(
        symbol=symbol,
        name=heading.get_text(" ", strip=True) if heading else None,
        warehouse_id=holder.get("data-company-id") if holder else None,
        about=about_node.get_text(" ", strip=True) if about_node else None,
        sector=sector,
        industry=industry,
        industry_url=industry_url,
        market_cap=_ratio(ratios, "market cap"),
        face_value=_ratio(ratios, "face value"),
        current_price=_ratio(ratios, "current price"),
        tables=tables,
        basis=basis,
        parse_notes=notes,
    )


def _table(soup: BeautifulSoup, element_id: str) -> dict[str, dict[str, float]]:
    section = soup.select_one(f"#{element_id}")
    if section is None:
        return {}
    table = section.find("table")
    if table is None:
        return {}
    rows = []
    for tr in table.find_all("tr"):
        cells = [cell.get_text(" ", strip=True) for cell in tr.find_all(["th", "td"], recursive=False)]
        if any(cells):
            rows.append(cells)
    if len(rows) < 2:
        return {}
    headers = rows[0][1:]
    parsed: dict[str, dict[str, float]] = {}
    for row in rows[1:]:
        label = row[0].rstrip(" +").strip() if row else ""
        if not label:
            continue
        values: dict[str, float] = {}
        for header, cell in zip(headers, row[1:]):
            number = parse_number(cell)
            if header and number is not None:
                values[header] = number
        if values:
            parsed[label] = values
    return parsed


def _ratios(soup: BeautifulSoup) -> dict[str, str]:
    found = {}
    for li in soup.select("#top-ratios li"):
        name = li.select_one(".name")
        number = li.select_one(".number")
        if name and number:
            found[name.get_text(" ", strip=True).casefold()] = number.get_text(" ", strip=True)
    return found


def _ratio(found: dict[str, str], label: str) -> float | None:
    return parse_number(found[label]) if label in found else None


def _market_cap_near(link) -> float | None:
    row = link.find_parent("tr")
    if row is None:
        return None
    cells = [cell.get_text(" ", strip=True) for cell in row.find_all("td")]
    for cell in reversed(cells):
        number = parse_number(cell)
        if number is not None:
            return number
    return None


def _symbol_from_path(href: str) -> str | None:
    parts = [part for part in urlsplit(href).path.split("/") if part]
    if len(parts) >= 2 and parts[0] == "company":
        return parts[1].upper()
    return None


def _cache_parts(url: str, symbol: str | None) -> tuple[str, str, str]:
    parsed = urlsplit(url)
    parts = [part for part in parsed.path.split("/") if part]
    if symbol:
        folder = symbol.upper()
    elif len(parts) >= 2 and parts[0] == "company":
        folder = parts[1].upper()
    elif "search" in parsed.path:
        folder = "_search"
    elif parsed.path.startswith("/market/"):
        folder = "_market"
    else:
        folder = "_other"
    if "schedules" in parsed.path:
        page = "schedules"
        ext = "json"
    elif "search" in parsed.path:
        page = "search"
        ext = "json"
    elif parsed.path.startswith("/market/"):
        page = re.sub(r"[^A-Za-z0-9]+", "_", parsed.path.strip("/"))[:80] or "market"
        ext = "html"
    elif "consolidated" in parts:
        page = "consolidated"
        ext = "html"
    else:
        page = "standalone"
        ext = "html"
    return folder, page, ext


def _cached(directory, today: str, page: str, ext: str) -> bytes | None:
    if not directory.is_dir():
        return None
    matches = sorted(
        path for path in directory.glob(f"{today}_{page}*.{ext}")
        if not path.name.endswith(".meta.json")
    )
    if not matches:
        return None
    return matches[0].read_bytes()


def _download(url: str) -> bytes:
    with client() as http:
        return get_bytes(http, url, Throttle(), {"User-Agent": BROWSER, "Accept": "text/html"})
