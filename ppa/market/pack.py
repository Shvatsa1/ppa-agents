"""Read API for the local market pack. Agents call these; they do not open the file themselves.

Signatures in spec 02 part C stay as written. `masked_dates` is extra: a weekly beta
has to see which days were masked, and `closes` is specified as a price series only.
"""
from __future__ import annotations

import io
import json
from datetime import date
from pathlib import Path

import pandas as pd

from ppa.market.dates import from_d, to_d
from ppa.market.paths import manifest_path, open_db, pack_db, pack_dir


class PackMissing(FileNotFoundError):
    """The pack, or a file the pack was supposed to contain, is not on this machine."""

    def __init__(self, path: Path):
        self.path = Path(path)
        super().__init__(str(self.path))


def _require_db() -> Path:
    path = pack_db()
    if not path.is_file():
        raise PackMissing(path)
    return path


def _series(index: list[date], values: list[float], name: str) -> pd.Series:
    out = pd.Series(values, index=index, name=name)
    out.index.name = "date"
    return out


def closes(symbol: str, start: date, end: date, adjusted: bool = True) -> pd.Series:
    """Daily closes. Index is the date. Masked days are included; see `masked_dates`."""
    column = "close_adj" if adjusted else "close_raw"
    path = _require_db()
    with open_db(path, readonly=True) as conn:
        rows = conn.execute(
            f"SELECT d, {column} FROM prices WHERE symbol = ? AND d >= ? AND d <= ? AND {column} IS NOT NULL ORDER BY d",
            (symbol, to_d(start), to_d(end)),
        ).fetchall()
    return _series([from_d(d) for d, _ in rows], [v for _, v in rows], column)


def masked_dates(symbol: str, start: date, end: date) -> list[date]:
    """Dates whose return must not be used. A missing pack raises `PackMissing`."""
    path = _require_db()
    with open_db(path, readonly=True) as conn:
        rows = conn.execute(
            "SELECT d FROM prices WHERE symbol = ? AND d >= ? AND d <= ? AND masked = 1 ORDER BY d",
            (symbol, to_d(start), to_d(end)),
        ).fetchall()
    return [from_d(d) for (d,) in rows]


def index_closes(name: str, start: date, end: date) -> pd.Series:
    path = _require_db()
    with open_db(path, readonly=True) as conn:
        rows = conn.execute(
            "SELECT d, close FROM indices WHERE index_name = ? AND d >= ? AND d <= ? AND close IS NOT NULL ORDER BY d",
            (name, to_d(start), to_d(end)),
        ).fetchall()
    return _series([from_d(d) for d, _ in rows], [v for _, v in rows], name)


def available_indices() -> list[str]:
    path = _require_db()
    with open_db(path, readonly=True) as conn:
        rows = conn.execute("SELECT DISTINCT index_name FROM indices ORDER BY index_name").fetchall()
    return [name for (name,) in rows]


def security(symbol: str) -> dict | None:
    path = _require_db()
    with open_db(path, readonly=True) as conn:
        row = conn.execute(
            "SELECT symbol, isin, name, industry, basic_industry, first_d, last_d, source FROM securities WHERE symbol = ?",
            (symbol,),
        ).fetchone()
    if row is None:
        return None
    keys = ("symbol", "isin", "name", "industry", "basic_industry", "first_d", "last_d", "source")
    out = dict(zip(keys, row))
    for key in ("first_d", "last_d"):
        out[key] = from_d(out[key]) if out[key] is not None else None
    return out


def shares_outstanding(symbol: str, on: date) -> tuple[float, str] | None:
    """Latest period ending on or before `on`. Consolidated wins when both exist that period."""
    path = _require_db()
    with open_db(path, readonly=True) as conn:
        row = conn.execute(
            """
            SELECT shares_outstanding, source_file
            FROM shares
            WHERE symbol = ? AND period_end_d <= ? AND shares_outstanding IS NOT NULL
            ORDER BY period_end_d DESC, consolidated DESC
            LIMIT 1
            """,
            (symbol, to_d(on)),
        ).fetchone()
    if row is None:
        return None
    return float(row[0]), row[1] or ""


def coverage() -> dict:
    path = manifest_path()
    if not path.is_file():
        raise PackMissing(path)
    return json.loads(path.read_text(encoding="utf-8"))


def rate_series(series: str) -> pd.Series:
    """Latest saved raw file for a yield series such as DGS20. Missing observations are dropped."""
    folder = pack_dir() / "rates"
    if not folder.is_dir():
        raise PackMissing(folder)
    chosen = _latest_rate_file(folder, series)
    if chosen is None:
        raise PackMissing(folder / f"{series}_*.csv")
    return _parse_fred(chosen, series)


def _latest_rate_file(folder: Path, series: str) -> Path | None:
    candidates = [p for p in folder.glob(f"{series}_*.csv") if p.is_file()]
    if not candidates:
        return None

    def sort_key(path: Path) -> str:
        sidecar = Path(str(path) + ".meta.json")
        if sidecar.is_file():
            try:
                return json.loads(sidecar.read_text(encoding="utf-8")).get("fetched_at_utc") or ""
            except json.JSONDecodeError:
                return ""
        return ""

    return max(candidates, key=lambda p: (sort_key(p), p.name))


def _parse_fred(path: Path, series: str) -> pd.Series:
    text = path.read_text(encoding="utf-8-sig", errors="replace")
    if not text.strip() or text.lstrip().startswith("<"):
        raise ValueError(f"{path.name} is not a rate table")
    frame = pd.read_csv(io.StringIO(text))
    if frame.shape[1] < 2:
        raise ValueError(f"{path.name} has no value column")
    value_col = series if series in frame.columns else frame.columns[1]
    dates = pd.to_datetime(frame.iloc[:, 0], errors="coerce")
    values = pd.to_numeric(frame[value_col].replace(".", pd.NA), errors="coerce")
    keep = dates.notna() & values.notna()
    index = [d.date() for d in dates[keep]]
    return _series(index, [float(v) for v in values[keep]], series)
