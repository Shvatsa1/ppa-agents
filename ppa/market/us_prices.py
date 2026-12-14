"""US share prices and index levels.

Yahoo Finance's chart API is unofficial. Its terms of use have to be cleared
before Grant Thornton relies on it. `ChartSource` is the swap point: a Capital
IQ export implements the same two methods and the weekly reader does not change.
Stooq is not a source.

Federal Reserve Economic Data (FRED) is the official source for the S&P 500
(`SP500`) and the Nasdaq Composite (`NASDAQCOM`). Yahoo symbols (`^GSPC`,
`^IXIC`, `^RUT`, `^DJI`) are the fallback, and the only source for an index
FRED does not publish. Every series records which source it came from.

The chart `close` is split-adjusted (a bar dated before a later split is not
the price traded that day). The dividend-adjusted close is stored beside it
and is not used for returns. Returns use `close`, which matches the India
pack: splits and bonuses, not dividends. Market value of equity uses that
same close on the as-of date.

Weekly returns use the Friday rule in `ppa.market.beta`: the week's close is
the last session on or before that Friday, and the return is simple. A masked
day is a NaN in the series and drops that stock's week. Pass either market's
closes to `weekly_returns`; the slope is `weekly_beta`, not a model.

Raw responses are saved under the pack directory before they are parsed, and a
rerun reads the saved file instead of fetching again.
"""
from __future__ import annotations

import json
import time
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Mapping, Protocol
from urllib.parse import parse_qs, quote, unquote, urlsplit

import pandas as pd

from ppa.config import load_yaml
from ppa.market.beta import _bad_price, _fridays, _weekly_closes, trading_as_of, weekly_beta, window_start
from ppa.market.httpclient import BROWSER, FetchError, Throttle, client, get_bytes
from ppa.market.paths import pack_dir
from ppa.market.rawstore import save_raw

_MISSING = {"", ".", "na", "n/a"}


class MarketDataError(Exception):
    """The source did not return a usable series. No level was filled in."""

    def __init__(self, message: str, *, url: str | None = None, status: int | None = None):
        self.url = url
        self.status = status
        super().__init__(message)


class ChartSource(Protocol):
    """Fetch and parse one price history. A Capital IQ export can replace Yahoo."""

    source_name: str

    def fetch_raw(self, symbol: str, start: date, end: date, interval: str) -> tuple[str, bytes, str]:
        """Return `(url, body, format)` . The caller saves `body` before `parse`."""

    def parse(self, content: bytes, symbol: str, url: str) -> "PriceSeries": ...


def load_us_config() -> dict:
    data = load_yaml("market/us")
    if not data or "indices" not in data:
        raise MarketDataError("config/market/us.yaml is missing or has no indices")
    return data


def resolve_index(name: str, cfg: dict | None = None) -> dict:
    """Map a FRED id, a Yahoo symbol or a label onto one index row."""
    cfg = cfg or load_us_config()
    key = name.strip()
    indices = cfg["indices"]
    if key in indices:
        return {"id": key, **indices[key]}
    for index_id, row in indices.items():
        yahoo = str(row.get("yahoo") or "")
        label = str(row.get("label") or "")
        fred = str(row.get("fred") or "")
        if key.upper() == index_id.upper() or key == yahoo or key.upper() == label.upper():
            return {"id": index_id, **row}
        if fred and key.upper() == fred.upper():
            return {"id": index_id, **row}
        if yahoo and key.upper() == yahoo.lstrip("^").upper():
            return {"id": index_id, **row}
    if key.startswith("^"):
        return {"id": key.lstrip("^"), "fred": None, "yahoo": key, "label": key}
    raise MarketDataError(f"unknown index {name}")


def history_start(as_of: date, years: int, cfg: dict | None = None) -> date:
    """First day to download so a Friday window of `years` has its opening close."""
    cfg = cfg or load_us_config()
    pad = int(cfg.get("history_pad_days") or 10)
    return window_start(as_of, years) - timedelta(days=pad)


def yahoo_chart_url(symbol: str, start: date, end: date, interval: str, cfg: dict | None = None) -> str:
    cfg = cfg or load_us_config()
    template = cfg["yahoo"]["chart_url"]
    period1 = _utc_midnight(start)
    period2 = _utc_midnight(end + timedelta(days=1))
    encoded = quote(symbol, safe="")
    base = template.format(symbol=encoded)
    return f"{base}?period1={period1}&period2={period2}&interval={interval}&includeAdjustedClose=true"


def fred_csv_url(series_id: str, cfg: dict | None = None) -> str:
    cfg = cfg or load_us_config()
    return cfg["fred"]["url"].format(series=series_id)


def _utc_midnight(day: date) -> int:
    return int(datetime(day.year, day.month, day.day, tzinfo=timezone.utc).timestamp())


@dataclass
class PriceBar:
    day: date
    close: float | None
    adj_close: float | None


@dataclass
class PriceSeries:
    symbol: str
    source: str
    source_id: str
    url: str
    path: str
    cached: bool
    bars: list[PriceBar] = field(default_factory=list)

    def as_series(self, field: str, start: date | None = None, end: date | None = None) -> pd.Series:
        """Daily levels for `field` (`close` or `adj_close`). Missing days are omitted, not stored as zero."""
        use = field
        if field == "adj_close" and not any(bar.adj_close is not None for bar in self.bars):
            use = "close"
        values: dict[date, float] = {}
        for bar in self.bars:
            if start is not None and bar.day < start:
                continue
            if end is not None and bar.day > end:
                continue
            raw = bar.adj_close if use == "adj_close" else bar.close
            if raw is None:
                continue
            values[bar.day] = float(raw)
        if not values:
            return pd.Series(dtype="float64")
        days = sorted(values)
        return pd.Series([values[day] for day in days], index=days, dtype="float64")


def parse_yahoo_chart(content: bytes, symbol: str, url: str) -> PriceSeries:
    """Chart JSON into bars. A null close is a missing session, not a zero."""
    try:
        payload = json.loads(content.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise MarketDataError(f"Yahoo chart for {symbol} was not JSON", url=url) from exc
    chart = payload.get("chart") or {}
    error = chart.get("error")
    result = chart.get("result")
    if error or not result:
        detail = ""
        if isinstance(error, dict):
            detail = str(error.get("description") or error.get("code") or "")
        raise MarketDataError(f"Yahoo chart for {symbol} returned no prices{': ' + detail if detail else ''}", url=url)
    row = result[0] or {}
    stamps = row.get("timestamp") or []
    indicators = row.get("indicators") or {}
    quote = (indicators.get("quote") or [{}])[0] or {}
    adj_block = (indicators.get("adjclose") or [{}])[0] or {}
    closes = quote.get("close") or []
    adjusted = adj_block.get("adjclose") or []
    bars: list[PriceBar] = []
    for i, stamp in enumerate(stamps):
        close = _num(closes[i] if i < len(closes) else None)
        adj = _num(adjusted[i] if i < len(adjusted) else None)
        if close is None and adj is None:
            continue
        day = datetime.fromtimestamp(int(stamp), timezone.utc).date()
        bars.append(PriceBar(day, close, adj))
    bars.sort(key=lambda bar: bar.day)
    if not bars:
        raise MarketDataError(f"Yahoo chart for {symbol} had no closes", url=url)
    return PriceSeries(symbol, "yahoo", f"yahoo:{symbol}", url, "", False, bars)


def parse_fred_csv(content: bytes, series_id: str, url: str) -> PriceSeries:
    """FRED `fredgraph.csv`. A `.` observation is a missing day, not a zero."""
    try:
        text = content.decode("utf-8-sig")
    except UnicodeDecodeError as exc:
        raise MarketDataError(f"FRED {series_id} was not text", url=url) from exc
    lines = [line for line in text.splitlines() if line.strip()]
    if len(lines) < 2 or "," not in lines[0]:
        raise MarketDataError(f"FRED {series_id} was not a csv", url=url)
    headers = [cell.strip() for cell in lines[0].split(",")]
    date_at = next((i for i, name in enumerate(headers) if name.lower() in ("observation_date", "date")), None)
    if date_at is None:
        raise MarketDataError(f"FRED {series_id} has no date column", url=url)
    value_at = next((i for i in range(len(headers)) if i != date_at), None)
    if value_at is None:
        raise MarketDataError(f"FRED {series_id} has no value column", url=url)
    bars: list[PriceBar] = []
    for line in lines[1:]:
        cells = line.split(",")
        if len(cells) <= max(date_at, value_at):
            continue
        raw = cells[value_at].strip()
        if raw.lower() in _MISSING:
            continue
        try:
            level = float(raw)
            day = date.fromisoformat(cells[date_at].strip()[:10])
        except ValueError:
            continue
        bars.append(PriceBar(day, level, None))
    bars.sort(key=lambda bar: bar.day)
    if not bars:
        raise MarketDataError(f"FRED {series_id} had no observations", url=url)
    return PriceSeries(series_id, "fred", f"fred:{series_id}", url, "", False, bars)


def _num(value) -> float | None:
    if value is None:
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if number != number:
        return None
    return number


class YahooChartSource:
    """Yahoo chart API. Requests are paced by the shared throttle (one a second, inside the two-a-second cap) and retried with backoff."""

    source_name = "yahoo"

    def __init__(self, interval: str | None = None):
        self._cfg = load_us_config()
        self.interval = interval or self._cfg["yahoo"].get("interval") or "1d"
        self._http = None
        self._throttle = Throttle()

    def __enter__(self):
        self._http = client()
        return self

    def __exit__(self, *_args):
        self.close()

    def close(self) -> None:
        if self._http is not None:
            self._http.close()
            self._http = None

    def fetch_raw(self, symbol: str, start: date, end: date, interval: str | None = None) -> tuple[str, bytes, str]:
        interval = interval or self.interval
        url = yahoo_chart_url(symbol, start, end, interval, self._cfg)
        headers = {"User-Agent": BROWSER, "Accept": "application/json"}
        body = _retry_get(self._ensure(), url, self._throttle, headers, int(self._cfg["yahoo"].get("retries") or 4))
        return url, body, "json"

    def parse(self, content: bytes, symbol: str, url: str) -> PriceSeries:
        return parse_yahoo_chart(content, symbol, url)

    def _ensure(self):
        if self._http is None:
            self._http = client()
        return self._http


class FredCsvSource:
    """FRED `fredgraph.csv` for one series. The file is the full history."""

    source_name = "fred"

    def __init__(self):
        self._cfg = load_us_config()
        self._http = None
        self._throttle = Throttle()

    def __enter__(self):
        self._http = client()
        return self

    def __exit__(self, *_args):
        self.close()

    def close(self) -> None:
        if self._http is not None:
            self._http.close()
            self._http = None

    def fetch_raw(self, series_id: str) -> tuple[str, bytes, str]:
        url = fred_csv_url(series_id, self._cfg)
        body = _retry_get(self._ensure(), url, self._throttle, {"Accept": "text/csv,*/*"}, 4)
        return url, body, "csv"

    def _ensure(self):
        if self._http is None:
            self._http = client()
        return self._http


def _retry_get(http, url: str, throttle: Throttle, headers: dict, attempts: int) -> bytes:
    """Retry a refused or dropped request. A 404 is final. The response body is not put in the message."""
    delay = 1.0
    last: FetchError | None = None
    for attempt in range(attempts):
        try:
            return get_bytes(http, url, throttle, headers)
        except FetchError as exc:
            last = exc
            if exc.status not in (None, 429, 500, 502, 503, 504):
                # The response text is not attached: a refusal can echo the User-Agent.
                raise MarketDataError(f"download failed ({exc.status})", url=url, status=exc.status)
            if attempt == attempts - 1:
                break
            time.sleep(delay)
            delay *= 2
    status = last.status if last else None
    raise MarketDataError(f"download failed ({status})", url=url, status=status)


def prices_root(pack: Path | None = None) -> Path:
    return (pack or pack_dir()) / "us"


def _safe_name(symbol: str) -> str:
    cleaned = "".join(ch if ch.isalnum() else "_" for ch in symbol.lstrip("^"))
    return cleaned or "series"


def _metas(directory: Path) -> list[tuple[Path, dict]]:
    if not directory.is_dir():
        return []
    found = []
    for meta_path in directory.glob("*.meta.json"):
        data_path = Path(str(meta_path)[: -len(".meta.json")])
        if not data_path.is_file():
            continue
        try:
            meta = json.loads(meta_path.read_text(encoding="utf-8"))
        except json.JSONDecodeError:
            continue
        found.append((data_path, meta))
    found.sort(key=lambda item: item[1].get("fetched_at_utc") or "", reverse=True)
    return found


def _yahoo_bounds(url: str) -> tuple[str, str, int, int] | None:
    parts = urlsplit(url)
    host = parts.hostname or ""
    if "finance.yahoo.com" not in host or "/chart/" not in parts.path:
        return None
    symbol = unquote(parts.path.rstrip("/").split("/")[-1])
    query = parse_qs(parts.query)
    try:
        period1 = int(query["period1"][0])
        period2 = int(query["period2"][0])
    except (KeyError, ValueError, IndexError):
        return None
    interval = (query.get("interval") or ["1d"])[0]
    return symbol, interval, period1, period2


def _find_yahoo_cache(directory: Path, symbol: str, start: date, end: date, interval: str) -> tuple[Path, str] | None:
    want1 = _utc_midnight(start)
    want2 = _utc_midnight(end + timedelta(days=1))
    for path, meta in _metas(directory):
        bounds = _yahoo_bounds(str(meta.get("url") or ""))
        if bounds is None:
            continue
        cached_symbol, cached_interval, period1, period2 = bounds
        if cached_symbol != symbol or cached_interval != interval:
            continue
        if period1 <= want1 and period2 >= want2:
            return path, str(meta["url"])
    return None


def _find_fred_cache(directory: Path, series_id: str, start: date, end: date) -> tuple[Path, str] | None:
    url = fred_csv_url(series_id)
    for path, meta in _metas(directory):
        if meta.get("url") != url:
            continue
        try:
            series = parse_fred_csv(path.read_bytes(), series_id, url)
        except MarketDataError:
            continue
        if not series.bars:
            continue
        last = series.bars[-1].day
        first = series.bars[0].day
        if first <= start and last >= end - timedelta(days=7):
            return path, url
    return None


def load_yahoo(symbol: str, start: date, end: date, *, pack: Path | None = None,
               source: ChartSource | None = None, interval: str | None = None,
               directory: Path | None = None) -> PriceSeries:
    """Daily (or weekly) chart bars. A saved response that covers the window is not fetched again."""
    cfg = load_us_config()
    interval = interval or cfg["yahoo"].get("interval") or "1d"
    directory = directory or (prices_root(pack) / "prices" / _safe_name(symbol))
    cached = _find_yahoo_cache(directory, symbol, start, end, interval)
    parser = source.parse if source is not None else parse_yahoo_chart
    if cached is not None:
        path, url = cached
        try:
            series = parser(path.read_bytes(), symbol, url)
        except MarketDataError:
            pass
        else:
            series.path = str(path)
            series.cached = True
            series.source = "yahoo"
            series.source_id = f"yahoo:{symbol}"
            return series
    own = source is None
    source = source or YahooChartSource(interval)
    try:
        url, body, fmt = source.fetch_raw(symbol, start, end, interval)
        path = save_raw(directory, f"yahoo_{interval}", body, url, fmt)
    finally:
        if own and hasattr(source, "close"):
            source.close()
    series = parser(body, symbol, url)
    series.path = str(path)
    series.cached = False
    series.source = "yahoo"
    series.source_id = f"yahoo:{symbol}"
    return series


def load_fred(series_id: str, start: date, end: date, *, pack: Path | None = None,
              source: FredCsvSource | None = None) -> PriceSeries:
    """FRED daily levels. The saved csv is the full history; a file that reaches `end` is reused."""
    directory = prices_root(pack) / "indices" / _safe_name(series_id)
    cached = _find_fred_cache(directory, series_id, start, end)
    if cached is not None:
        path, url = cached
        series = parse_fred_csv(path.read_bytes(), series_id, url)
        series.path = str(path)
        series.cached = True
        return series
    own = source is None
    source = source or FredCsvSource()
    try:
        url, body, fmt = source.fetch_raw(series_id)
        path = save_raw(directory, f"fred_{series_id}", body, url, fmt)
    finally:
        if own:
            source.close()
    series = parse_fred_csv(body, series_id, url)
    series.path = str(path)
    series.cached = False
    return series


def load_index(name: str, start: date, end: date, *, pack: Path | None = None,
               yahoo: ChartSource | None = None, fred: FredCsvSource | None = None) -> PriceSeries:
    """FRED when the index has a series, otherwise Yahoo. A FRED failure falls back and says so."""
    row = resolve_index(name)
    fred_id = row.get("fred") or None
    yahoo_symbol = row.get("yahoo") or None
    if fred_id:
        try:
            series = load_fred(fred_id, start, end, pack=pack, source=fred)
            series.symbol = row["id"]
            return series
        except MarketDataError:
            if not yahoo_symbol:
                raise
    if not yahoo_symbol:
        raise MarketDataError(f"index {name} has no source")
    folder = prices_root(pack) / "indices" / _safe_name(row["id"])
    series = load_yahoo(yahoo_symbol, start, end, pack=pack, source=yahoo, interval="1d", directory=folder)
    series.symbol = row["id"]
    return series


def share_series(symbol: str, start: date, end: date, *, pack: Path | None = None,
                 source: ChartSource | None = None) -> PriceSeries:
    return load_yahoo(symbol, start, end, pack=pack, source=source, interval="1d")


def close_on(series: pd.Series, as_of: date) -> tuple[date, float] | None:
    """Last close on or before `as_of`. The date is the session, which may be before `as_of`."""
    day = trading_as_of(series, as_of)
    if day is None:
        return None
    value = series.loc[day]
    if hasattr(value, "iloc"):
        value = value.iloc[-1]
    if _bad_price(value):
        return None
    return day, float(value)


@dataclass
class WeekRow:
    week_end: date
    prev_week_end: date
    values: dict[str, float | None]


@dataclass
class WeeklyReturns:
    """Simple Friday-to-Friday returns. `index_name` is one of the keys in each row."""

    as_of: date
    years: int
    start: date
    index_name: str
    rows: list[WeekRow]

    def as_dict(self) -> dict:
        return {
            "as_of": self.as_of.isoformat(),
            "years": self.years,
            "start": self.start.isoformat(),
            "index": self.index_name,
            "weeks": [
                {
                    "week_end": row.week_end.isoformat(),
                    "prev_week_end": row.prev_week_end.isoformat(),
                    **row.values,
                }
                for row in self.rows
            ],
        }


def weekly_returns(symbols: Mapping[str, pd.Series], index: pd.Series, as_of: date, years: int, *,
                   index_name: str = "index") -> WeeklyReturns:
    """Friday simple returns for any market's closes.

    Stock weeks with a masked (NaN) day are dropped. The index week is not.
    A return is present only when both Fridays have a positive close. The
    slope of these returns is `weekly_beta`, which applies the same rule.
    """
    as_of = _as_date(as_of)
    start = window_start(as_of, years)
    stock_weeks = {name: _weekly_closes(series, start, as_of, drop_masked=True) for name, series in symbols.items()}
    index_weeks = _weekly_closes(index, start, as_of, drop_masked=False)
    rows: list[WeekRow] = []
    fridays = _fridays(start, as_of)
    for prev, cur in zip(fridays, fridays[1:]):
        if (cur - prev).days != 7:
            continue
        values: dict[str, float | None] = {index_name: _simple(index_weeks.get(prev), index_weeks.get(cur))}
        for name, weeks in stock_weeks.items():
            values[name] = _simple(weeks.get(prev), weeks.get(cur))
        rows.append(WeekRow(cur, prev, values))
    return WeeklyReturns(as_of, years, start, index_name, rows)


def _simple(earlier, later) -> float | None:
    if _bad_price(earlier) or _bad_price(later):
        return None
    return float(later) / float(earlier) - 1.0


def _as_date(value: date) -> date:
    if isinstance(value, datetime):
        return value.date()
    return value


def read_weekly(symbols: list[str], index: str, as_of: date, years: int, *,
                pack: Path | None = None, field: str | None = None) -> tuple[WeeklyReturns, dict]:
    """Download or read cached daily closes, then `weekly_returns` for one lookback."""
    cfg = load_us_config()
    field = field or cfg.get("returns_field") or "close"
    start = history_start(as_of, years, cfg)
    index_px = load_index(index, start, as_of, pack=pack)
    shares = {symbol: share_series(symbol, start, as_of, pack=pack) for symbol in symbols}
    result = weekly_returns(
        {symbol: series.as_series(field, start, as_of) for symbol, series in shares.items()},
        index_px.as_series("close", start, as_of),
        as_of,
        years,
        index_name=index_px.symbol,
    )
    sources = {
        "index": _source_note(index_px),
        "symbols": {symbol: _source_note(series) for symbol, series in shares.items()},
        "returns_field": field,
    }
    return result, sources


def weekly_betas(symbols: list[str], index: str, as_of: date, years: list[int] | None = None, *,
                 pack: Path | None = None, include_returns: bool = True) -> dict:
    """2-, 3- and 5-year weekly betas. The slope is `weekly_beta`."""
    cfg = load_us_config()
    years = [int(y) for y in (years or cfg.get("lookbacks_years") or [2, 3, 5])]
    if not years:
        raise MarketDataError("no beta lookbacks configured")
    field = cfg.get("returns_field") or "close"
    horizon = max(years)
    start = history_start(as_of, horizon, cfg)
    index_px = load_index(index, start, as_of, pack=pack)
    index_levels = index_px.as_series("close", start, as_of)
    out_symbols = []
    held: dict[str, PriceSeries] = {}
    for symbol in symbols:
        series = share_series(symbol, start, as_of, pack=pack)
        held[symbol] = series
        levels = series.as_series(field, start, as_of)
        windows = {}
        for span in years:
            windows[str(span)] = weekly_beta(levels, index_levels, as_of, span).as_dict()
        out_symbols.append({
            "symbol": symbol,
            "price_source": series.source_id,
            "path": series.path,
            "cached": series.cached,
            "returns_field": field,
            "windows": windows,
        })
    report = {
        "as_of": as_of.isoformat(),
        "index": index_px.symbol,
        "index_source": index_px.source_id,
        "index_path": index_px.path,
        "index_cached": index_px.cached,
        "returns_field": field,
        "symbols": out_symbols,
    }
    if include_returns:
        returns, _sources = _returns_from_loaded(held, index_px, as_of, horizon, field)
        report["weekly_returns"] = returns.as_dict()
    return report


def _returns_from_loaded(shares: dict[str, PriceSeries], index_px: PriceSeries, as_of: date,
                         years: int, field: str) -> tuple[WeeklyReturns, dict]:
    start = history_start(as_of, years)
    result = weekly_returns(
        {symbol: series.as_series(field, start, as_of) for symbol, series in shares.items()},
        index_px.as_series("close", start, as_of),
        as_of,
        years,
        index_name=index_px.symbol,
    )
    return result, {}


def _source_note(series: PriceSeries) -> dict:
    return {"source": series.source_id, "url": series.url, "path": series.path, "cached": series.cached}


def index_overlap(name: str, *, days: int = 10, end: date | None = None, pack: Path | None = None) -> dict:
    """Last `days` dates present in both FRED and the Yahoo index. Reports the difference; does not adjust either."""
    cfg = load_us_config()
    row = resolve_index(name, cfg)
    if not row.get("fred") or not row.get("yahoo"):
        raise MarketDataError(f"{name} is not published by both FRED and Yahoo")
    end = end or date.today()
    start = end - timedelta(days=max(days * 3, 40))
    fred = load_fred(row["fred"], start, end, pack=pack)
    yahoo = load_yahoo(row["yahoo"], start, end, pack=pack, interval="1d")
    tol = float(cfg.get("index_match_abs") or 0.02)
    return overlapping_closes(fred.as_series("close", start, end), yahoo.as_series("close", start, end), days, tol,
                              fred.source_id, yahoo.source_id)


def overlapping_closes(fred: pd.Series, yahoo: pd.Series, days: int, tolerance: float,
                       fred_source: str, yahoo_source: str) -> dict:
    fred_days = {_as_date(day): float(fred.loc[day]) for day in fred.index if not _bad_price(fred.loc[day])}
    yahoo_days = {_as_date(day): float(yahoo.loc[day]) for day in yahoo.index if not _bad_price(yahoo.loc[day])}
    # A duplicate index makes `.loc` return a Series. The loaders already keep one close per day.
    common = sorted(set(fred_days) & set(yahoo_days))
    picked = common[-days:]
    rows = []
    for day in picked:
        left = fred_days[day]
        right = yahoo_days[day]
        diff = right - left
        rows.append({
            "date": day.isoformat(),
            "fred": left,
            "yahoo": right,
            "diff": diff,
            "match": abs(diff) <= tolerance,
        })
    return {
        "fred_source": fred_source,
        "yahoo_source": yahoo_source,
        "tolerance": tolerance,
        "days": rows,
        "all_match": bool(rows) and all(row["match"] for row in rows),
    }
