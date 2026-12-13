"""Append bhavcopy and index-close files after the pack's last date. Resume-safe."""
from __future__ import annotations

import csv
import io
import json
import zipfile
from datetime import date, timedelta
from pathlib import Path

from ppa.market.actions import classify_factor, nearest_simple_ratio, today_adjusted
from ppa.market.dates import from_d, to_d
from ppa.market.httpclient import FetchError, NSE_HEADERS, Throttle, client, get_bytes, warm_nse
from ppa.market.paths import open_db
from ppa.market.rawstore import save_raw
from ppa.market.stitch import alias_table, stitching_map

BHAV = "https://nsearchives.nseindia.com/content/cm/BhavCopy_NSE_CM_0_0_0_{ymd}_F_0000.csv.zip"
INDEX_CLOSE = "https://nsearchives.nseindia.com/content/indices/ind_close_all_{dmy}.csv"
SERIES_OK = {"EQ", "BE", "BZ"}


def update_pack(pack: Path, until: date | None = None, *, fetch=None) -> dict:
    until = until or date.today()
    db = pack / "pack.sqlite"
    if not db.is_file():
        raise FileNotFoundError(db)
    own_fetch = fetch is None
    http = client() if own_fetch else None
    throttle = Throttle()
    if own_fetch:
        warm_nse(http, throttle)

        def fetch(url: str) -> bytes:
            return get_bytes(http, url, throttle, NSE_HEADERS)

    try:
        with open_db(db, readonly=False) as conn:
            last_price = conn.execute("SELECT MAX(d) FROM prices").fetchone()[0]
            last_index = conn.execute("SELECT MAX(d) FROM indices").fetchone()[0]
            names = {row[0] for row in conn.execute("SELECT DISTINCT index_name FROM indices")}
            holidays = _load_holidays(conn)
            price_days = _weekdays_after(from_d(last_price), until) if last_price else []
            index_days = _weekdays_after(from_d(last_index), until) if last_index else []
            added_prices = 0
            added_indices = 0
            for day in price_days:
                if day in holidays or _have(conn, "prices", day):
                    continue
                url = BHAV.format(ymd=f"{day:%Y%m%d}")
                try:
                    content = fetch(url)
                except FetchError as exc:
                    if exc.status == 404:
                        holidays.add(day)
                        continue
                    raise
                save_raw(pack / "raw" / "bhavcopy", f"BhavCopy_{day:%Y%m%d}", content, url, "zip")
                added = _apply_bhav(conn, content, day)
                added_prices += added
                conn.commit()
                print(f"bhav {day.isoformat()} rows={added}", flush=True)
            for day in index_days:
                if day in holidays or _have(conn, "indices", day):
                    continue
                url = INDEX_CLOSE.format(dmy=f"{day:%d%m%Y}")
                try:
                    content = fetch(url)
                except FetchError as exc:
                    if exc.status == 404:
                        holidays.add(day)
                        continue
                    raise
                save_raw(pack / "raw" / "indices", f"ind_close_all_{day:%d%m%Y}", content, url, "csv")
                rows = parse_index_close(content)
                mapping = stitching_map(names | {name for name, _ in rows}, alias_table())
                added = apply_index_rows(conn, rows, day, mapping)
                added_indices += added
                conn.commit()
                print(f"index {day.isoformat()} rows={added}", flush=True)
            _store_holidays(conn, holidays)
            conn.commit()
        _refresh_manifest(pack, db)
        return {"prices_rows": added_prices, "index_rows": added_indices, "holidays": sorted(to_d(d) for d in holidays)}
    finally:
        if http is not None:
            http.close()


def parse_bhav(content: bytes) -> list[dict]:
    text = _zip_or_text(content)
    header = text.splitlines()[0] if text.splitlines() else ""
    if "TckrSymb" not in header and "SYMBOL" not in header.upper():
        raise ValueError("bhavcopy has no symbol column")
    rows = []
    for record in csv.DictReader(io.StringIO(text)):
        cleaned = {(k or "").strip(): (v or "").strip() for k, v in record.items()}
        series = cleaned.get("SctySrs") or cleaned.get("SctySrs ") or cleaned.get("SERIES")
        if series not in SERIES_OK:
            continue
        symbol = cleaned.get("TckrSymb") or cleaned.get("SYMBOL")
        close = _float(cleaned.get("ClsPric") or cleaned.get("CLOSE"))
        prev = _float(cleaned.get("PrvsClsgPric") or cleaned.get("PREVCLOSE"))
        if not symbol or close is None:
            continue
        rows.append({"symbol": symbol, "close": close, "prev_close": prev})
    return rows


def parse_index_close(content: bytes) -> list[tuple[str, float]]:
    text = content.decode("utf-8-sig", errors="replace")
    out = []
    for record in csv.DictReader(io.StringIO(text)):
        cleaned = {(k or "").strip().casefold(): (v or "").strip() for k, v in record.items()}
        name = cleaned.get("index name") or cleaned.get("index")
        close = _float(cleaned.get("closing index value") or cleaned.get("close"))
        if name and close is not None:
            out.append((name, close))
    return out


def _apply_bhav(conn, content: bytes, day: date) -> int:
    ymd = to_d(day)
    count = 0
    for row in parse_bhav(content):
        prior = conn.execute(
            "SELECT close_adj, close_raw FROM prices WHERE symbol = ? AND d < ? ORDER BY d DESC LIMIT 1",
            (row["symbol"], ymd),
        ).fetchone()
        prior_adj = prior_raw = None
        if prior:
            prior_adj, prior_raw = prior
        action = classify_factor(row["prev_close"], prior_raw)
        if action is not None:
            factor, status = action
            conn.execute(
                "UPDATE prices SET close_adj = close_adj * ? WHERE symbol = ? AND d < ?",
                (factor, row["symbol"], ymd),
            )
            conn.execute(
                """
                INSERT INTO corporate_actions (symbol, ex_date, raw_ratio, snapped_factor, status, ex_d)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (row["symbol"], day.isoformat(), factor, nearest_simple_ratio(factor), status, ymd),
            )
        adjusted = today_adjusted(prior_adj, prior_raw, row["close"])
        conn.execute(
            "INSERT OR REPLACE INTO prices (symbol, d, close_adj, close_raw, masked) VALUES (?, ?, ?, ?, 0)",
            (row["symbol"], ymd, adjusted, row["close"]),
        )
        _touch_security(conn, row["symbol"], ymd)
        count += 1
    return count


def apply_index_rows(conn, rows: list[tuple[str, float]], day: date, mapping: dict[str, str]) -> int:
    ymd = to_d(day)
    count = 0
    for name, close in rows:
        canonical = mapping.get(name, name)
        existing = conn.execute(
            "SELECT close FROM indices WHERE index_name = ? AND d = ?",
            (canonical, ymd),
        ).fetchone()
        if existing is not None and name != canonical:
            continue
        conn.execute(
            "INSERT OR REPLACE INTO indices (index_name, d, close) VALUES (?, ?, ?)",
            (canonical, ymd, close),
        )
        count += 1
    return count


def _touch_security(conn, symbol: str, ymd: int) -> None:
    row = conn.execute("SELECT first_d, last_d FROM securities WHERE symbol = ?", (symbol,)).fetchone()
    if row is None:
        conn.execute(
            "INSERT INTO securities (symbol, first_d, last_d, source) VALUES (?, ?, ?, 'bhavcopy')",
            (symbol, ymd, ymd),
        )
        return
    first, last = row
    conn.execute(
        "UPDATE securities SET first_d = ?, last_d = ? WHERE symbol = ?",
        (min(first or ymd, ymd), max(last or ymd, ymd), symbol),
    )


def _weekdays_after(last: date, until: date) -> list[date]:
    day = last + timedelta(days=1)
    out = []
    while day <= until:
        if day.weekday() < 5:
            out.append(day)
        day += timedelta(days=1)
    return out


def _have(conn, table: str, day: date) -> bool:
    if table not in {"prices", "indices"}:
        raise ValueError(table)
    row = conn.execute(f"SELECT 1 FROM {table} WHERE d = ? LIMIT 1", (to_d(day),)).fetchone()
    return row is not None


def _load_holidays(conn) -> set[date]:
    row = conn.execute("SELECT value FROM meta WHERE key = 'holidays'").fetchone()
    if not row or not row[0]:
        return set()
    return {from_d(int(value)) for value in json.loads(row[0])}


def _store_holidays(conn, holidays: set[date]) -> None:
    payload = json.dumps(sorted(to_d(day) for day in holidays))
    conn.execute("INSERT OR REPLACE INTO meta (key, value) VALUES ('holidays', ?)", (payload,))


def _refresh_manifest(pack: Path, db: Path) -> None:
    path = pack / "manifest.json"
    manifest = json.loads(path.read_text(encoding="utf-8")) if path.is_file() else {}
    with open_db(db, readonly=True) as conn:
        price = conn.execute("SELECT COUNT(*), MIN(d), MAX(d) FROM prices").fetchone()
        index = conn.execute("SELECT COUNT(*), MIN(d), MAX(d) FROM indices").fetchone()
    coverage = manifest.get("coverage") or {}
    coverage["prices"] = {**(coverage.get("prices") or {}), "rows": price[0], "min_d": price[1], "max_d": price[2]}
    coverage["indices"] = {**(coverage.get("indices") or {}), "rows": index[0], "min_d": index[1], "max_d": index[2]}
    manifest["coverage"] = coverage
    manifest["pack_bytes"] = db.stat().st_size
    path.write_text(json.dumps(manifest, indent=2), encoding="utf-8")


def _zip_or_text(content: bytes) -> str:
    if content[:2] == b"PK":
        with zipfile.ZipFile(io.BytesIO(content)) as archive:
            name = archive.namelist()[0]
            return archive.read(name).decode("utf-8-sig", errors="replace")
    return content.decode("utf-8-sig", errors="replace")


def _float(value: str | None) -> float | None:
    if value is None or value == "":
        return None
    try:
        return float(value.replace(",", ""))
    except ValueError:
        return None
