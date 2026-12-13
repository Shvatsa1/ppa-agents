"""Pack and Screener access for comparables.

The pack read API is spec 02. This module calls those functions and, for the few
facts they do not return (the industry list, a share count's period end, masked
days when `masked_dates` is absent), reads `pack.sqlite` directly.
"""
from __future__ import annotations

import sqlite3
from datetime import date

from ppa.agents.comparables.compute import minus_months, ymd
from ppa.market.pack import PackMissing


class ScreenerDown(Exception):
    """Screener could not be reached, or its client is not installed yet."""


class PackReader:
    def __init__(self):
        self._mod = None
        self._names = None

    def coverage(self) -> dict:
        mod = self._pack()
        try:
            return mod.coverage()
        except PackMissing:
            raise
        except NotImplementedError:
            manifest = mod.pack_dir() / "manifest.json"
            if manifest.is_file():
                import json
                return json.loads(manifest.read_text(encoding="utf-8"))
            raise PackMissing(mod.pack_dir())

    def pack_label(self) -> str:
        return str(self._pack().pack_dir() / "pack.sqlite")

    def available_indices(self) -> list[str] | None:
        try:
            return list(self._call("available_indices"))
        except PackMissing:
            return None

    def closes(self, symbol: str, start: date, end: date, adjusted: bool = True):
        return self._call("closes", symbol, start, end, adjusted)

    def index_closes(self, name: str, start: date, end: date):
        return self._call("index_closes", name, start, end)

    def masked_dates(self, symbol: str, start: date, end: date) -> list[date]:
        fn = getattr(self._pack(), "masked_dates", None)
        if fn is not None:
            try:
                return [d for d in (ymd(x) or x for x in fn(symbol, start, end)) if isinstance(d, date)]
            except (NotImplementedError, PackMissing):
                pass
        rows = self._sql(
            "SELECT d FROM prices WHERE symbol = ? AND d >= ? AND d <= ? AND masked = 1 ORDER BY d",
            (symbol, _ymd(start), _ymd(end)))
        return [day for day in (ymd(row[0]) for row in rows) if day]

    def security(self, symbol: str) -> dict | None:
        symbol = (symbol or "").strip().upper()
        if not symbol:
            return None
        try:
            row = self._pack().security(symbol)
        except (NotImplementedError, PackMissing):
            row = None
        if row:
            return row
        found = self._sql(
            "SELECT symbol, isin, name, industry, basic_industry, first_d, last_d, source "
            "FROM securities WHERE symbol = ?", (symbol,))
        return _security_row(found[0]) if found else None

    def shares(self, symbol: str, on: date) -> dict | None:
        """Share count whose period ends in the 15 months up to `on`, or None."""
        oldest = minus_months(on, 15)
        rows = self._sql(
            "SELECT shares_outstanding, period_end_d, source_file FROM shares "
            "WHERE symbol = ? AND period_end_d <= ? AND period_end_d >= ? "
            "AND shares_outstanding IS NOT NULL "
            "ORDER BY period_end_d DESC, consolidated DESC LIMIT 1",
            (symbol, _ymd(on), _ymd(oldest)))
        if rows:
            return {"shares": float(rows[0][0]), "period_end": ymd(rows[0][1]),
                    "source": rows[0][2] or "pack"}
        if self._sqlite() is not None:
            return None
        try:
            got = self._pack().shares_outstanding(symbol, on)
        except (NotImplementedError, PackMissing, TypeError):
            return None
        if not got:
            return None
        return {"shares": float(got[0]), "period_end": None, "source": got[1] or "pack"}

    def actions_between(self, symbol: str, start: date, end: date) -> bool:
        path = self._sqlite()
        if path is None or start is None:
            return False
        con = _open(path)
        try:
            cols = [row[1] for row in con.execute("PRAGMA table_info(corporate_actions)")]
            column = "ex_d" if "ex_d" in cols else "ex_date" if "ex_date" in cols else None
            if column is None:
                return False
            row = con.execute(
                f"SELECT 1 FROM corporate_actions WHERE symbol = ? AND {column} > ? AND {column} <= ? LIMIT 1",
                (symbol, _ymd(start), _ymd(end))).fetchone()
            return row is not None
        except sqlite3.Error:
            return False
        finally:
            con.close()

    def industry_values(self) -> list[str]:
        rows = self._sql(
            "SELECT industry FROM securities WHERE industry IS NOT NULL AND trim(industry) != '' "
            "UNION SELECT basic_industry FROM securities "
            "WHERE basic_industry IS NOT NULL AND trim(basic_industry) != ''")
        return sorted({row[0].strip() for row in rows if row and row[0]})

    def securities_in(self, industries: list[str], on: date) -> list[dict]:
        names = [n for n in industries if n]
        if not names:
            return []
        marks = ",".join("?" * len(names))
        rows = self._sql(
            f"SELECT symbol, name, industry, basic_industry, isin, last_d FROM securities "
            f"WHERE last_d >= ? AND (industry IN ({marks}) OR basic_industry IN ({marks}))",
            (_ymd(on), *names, *names))
        out = []
        for row in rows:
            out.append({
                "symbol": row[0], "name": row[1], "industry": row[2],
                "basic_industry": row[3], "isin": row[4], "last_d": ymd(row[5]),
            })
        return out

    def by_isin(self, isin: str) -> dict | None:
        key = (isin or "").replace(" ", "").upper()
        if len(key) < 12:
            return None
        rows = self._sql(
            "SELECT symbol, isin, name, industry, basic_industry, first_d, last_d, source "
            "FROM securities WHERE replace(upper(isin), ' ', '') = ?", (key,))
        return _security_row(rows[0]) if rows else None

    def match_name(self, name: str) -> dict | None:
        from rapidfuzz import fuzz
        target = (name or "").strip()
        if len(target) < 3:
            return None
        best = None
        best_score = 0
        second = 0
        for row in self._all_names():
            score = fuzz.token_sort_ratio(target, row.get("name") or "")
            if score > best_score:
                second = best_score
                best, best_score = row, score
            elif score > second:
                second = score
        if best is None or best_score < 90 or best_score == second:
            return None
        return best

    def _all_names(self) -> list[dict]:
        if self._names is None:
            rows = self._sql(
                "SELECT symbol, isin, name, industry, basic_industry, first_d, last_d, source "
                "FROM securities WHERE name IS NOT NULL AND trim(name) != ''")
            self._names = [_security_row(row) for row in rows]
        return self._names

    def _sql(self, statement: str, params: tuple = ()) -> list[tuple]:
        path = self._sqlite()
        if path is None:
            return []
        con = _open(path)
        try:
            return con.execute(statement, params).fetchall()
        except sqlite3.Error:
            return []
        finally:
            con.close()

    def _sqlite(self):
        path = self._pack().pack_dir() / "pack.sqlite"
        return path if path.is_file() else None

    def _call(self, name: str, *args, **kwargs):
        try:
            return getattr(self._pack(), name)(*args, **kwargs)
        except NotImplementedError as exc:
            raise PackMissing(self._pack().pack_dir()) from exc

    def _pack(self):
        if self._mod is None:
            import ppa.market.pack as mod
            self._mod = mod
        return self._mod


class LiveScreener:
    def __init__(self):
        try:
            import ppa.market.screener as mod
            self._mod = mod
        except ImportError:
            self._mod = None

    def company(self, symbol: str):
        return self._call("company", symbol)

    def borrowings_breakdown(self, page, period: str):
        try:
            return self._call("borrowings_breakdown", page, period)
        except ScreenerDown:
            return None

    def industry_peers(self, page) -> list[dict]:
        try:
            rows = self._call("industry_peers", page)
        except ScreenerDown:
            return []
        out = []
        for row in rows or []:
            if isinstance(row, dict):
                out.append(row)
            else:
                out.append({"name": getattr(row, "name", None), "symbol": getattr(row, "symbol", None),
                            "market_cap": getattr(row, "market_cap", None)})
        return out

    def search(self, query: str) -> list[dict]:
        try:
            rows = self._call("search", query)
        except ScreenerDown:
            return []
        return [row for row in (rows or []) if isinstance(row, dict)]

    def _call(self, name: str, *args):
        if self._mod is None:
            raise ScreenerDown("Screener client is not installed")
        try:
            return getattr(self._mod, name)(*args)
        except Exception as exc:
            if _down(exc):
                raise ScreenerDown(str(exc)) from exc
            raise


def _open(path):
    return sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)


def _ymd(day: date) -> int:
    return day.year * 10000 + day.month * 100 + day.day


def _security_row(row: tuple) -> dict:
    keys = ("symbol", "isin", "name", "industry", "basic_industry", "first_d", "last_d", "source")
    out = dict(zip(keys, row))
    out["first_d"] = ymd(out.get("first_d"))
    out["last_d"] = ymd(out.get("last_d"))
    return out


def _down(exc: Exception) -> bool:
    if isinstance(exc, (OSError, TimeoutError, ConnectionError)):
        return True
    name = type(exc).__name__
    return "Fetch" in name or "HTTP" in name or "Network" in name
