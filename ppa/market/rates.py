"""Readers for the rate files spec 02 stores under the market pack.

Spec 02 downloads them. This module only parses. FRED yields are also read through
`ppa.market.pack.rate_series` when that function is implemented; until then the latest
raw file in `rates/` is parsed here. Downloads do not live in this module.
"""
from __future__ import annotations

import csv
import io
import re
from datetime import date, datetime
from pathlib import Path

import pandas as pd

_MISSING = {"", ".", "na", "n/a", "nd", "-"}
_MONTHS = {
    "jan": 1, "january": 1, "feb": 2, "february": 2, "mar": 3, "march": 3,
    "apr": 4, "april": 4, "may": 5, "jun": 6, "june": 6, "jul": 7, "july": 7,
    "aug": 8, "august": 8, "sep": 9, "sept": 9, "september": 9,
    "oct": 10, "october": 10, "nov": 11, "november": 11, "dec": 12, "december": 12,
}
_PREFIXES = ("damodaran_ctryprem_", "damodaran_histimpl_", "imf_weo_")


def open_pack() -> Path:
    """Pack root. Raises PackMissing with the path when the pack is not installed."""
    from ppa.market.pack import PackMissing, pack_dir
    path = pack_dir()
    if not (path / "manifest.json").is_file() and not (path / "pack.sqlite").is_file():
        raise PackMissing(path)
    return path


def parse_edition(stem: str) -> date | None:
    """Publication date from a rate-file stem. A year alone is 1 January of that year.
    A two-digit year alone (`24`) is 1 January 20YY."""
    s = stem.lower()
    for prefix in _PREFIXES:
        if s.startswith(prefix):
            s = s[len(prefix):]
            break
    month = next((n for name, n in _MONTHS.items() if re.search(rf"(?<![a-z]){name}(?![a-z])", s)), None)
    m = re.search(r"(20\d{2})[-_.]?(\d{2})(?:[-_.](\d{2}))?", s)
    if m and month is None:
        year, mo = int(m.group(1)), int(m.group(2))
        day = int(m.group(3) or 1)
        if 1 <= mo <= 12:
            try:
                return date(year, mo, day)
            except ValueError:
                return date(year, mo, 1)
    year_m = re.search(r"(20\d{2})", s)
    if year_m and month:
        return date(int(year_m.group(1)), month, 1)
    if year_m and month is None and not m:
        return date(int(year_m.group(1)), 1, 1)
    bare = re.fullmatch(r"(\d{2})", s.strip("_-. "))
    if bare:
        yy = int(bare.group(1))
        return date(2000 + yy if yy < 80 else 1900 + yy, 1, 1)
    return None


def edition_on_or_before(paths: list[Path], as_of: date) -> Path | None:
    """Latest file whose edition date is on or before `as_of`. Undated files are skipped."""
    dated = []
    for path in paths:
        edition = parse_edition(path.stem)
        if edition is not None and edition <= as_of:
            dated.append((edition, path))
    if not dated:
        return None
    return max(dated)[1]


def parse_fred_csv(text: str) -> pd.Series:
    """FRED graph csv. Index is `date`. '.' and blanks are missing, not zero."""
    rows = list(csv.reader(io.StringIO(text.lstrip("\ufeff"))))
    start = 0
    for i, row in enumerate(rows):
        if row and row[0].strip().lower() in ("date", "observation_date"):
            start = i
            break
    dates: list[date] = []
    values: list[float] = []
    for row in rows[start + 1:]:
        if not row or not str(row[0]).strip():
            continue
        try:
            observed = datetime.strptime(str(row[0]).strip()[:10], "%Y-%m-%d").date()
        except ValueError:
            continue
        raw = row[1].strip() if len(row) > 1 else ""
        if raw.lower() in _MISSING:
            value = float("nan")
        else:
            try:
                value = float(raw.replace(",", ""))
            except ValueError:
                value = float("nan")
        dates.append(observed)
        values.append(value)
    return pd.Series(values, index=dates, dtype="float64")


def _normalize_series(data: pd.Series) -> pd.Series:
    idx = []
    for value in data.index:
        if isinstance(value, datetime):
            idx.append(value.date())
        elif isinstance(value, date):
            idx.append(value)
        else:
            idx.append(datetime.strptime(str(value)[:10], "%Y-%m-%d").date())
    out = pd.to_numeric(pd.Series(list(data.values), index=idx), errors="coerce")
    out = out.sort_index()
    out = out[~out.index.duplicated(keep="last")]
    return out


def last_on_or_before(series: pd.Series, as_of: date) -> tuple[date, float] | None:
    """Last non-missing observation on or before `as_of`."""
    if series is None or len(series) == 0:
        return None
    clean = series.dropna()
    found = [(d, float(v)) for d, v in clean.items() if d <= as_of]
    if not found:
        return None
    return max(found)


def _latest_file(folder: Path, prefix: str) -> Path | None:
    if not folder.is_dir():
        return None
    paths = [p for p in folder.iterdir() if p.is_file() and p.name.lower().startswith(prefix.lower())
             and p.suffix.lower() in (".csv", ".txt")]
    if not paths:
        return None

    def key(path: Path):
        edition = parse_edition(path.stem) or date.min
        return (edition, path.stat().st_mtime)

    return max(paths, key=key)


def load_fred(series: str, root: Path | None = None) -> tuple[pd.Series, str]:
    """`(series, source name)`. Uses `rate_series` when it returns data; otherwise the latest raw file."""
    from ppa.market import pack
    if root is None:
        root = open_pack()
    try:
        data = pack.rate_series(series)
    except NotImplementedError:
        data = None
    if data is not None:
        return _normalize_series(data), series
    path = _latest_file(root / "rates", series + "_") or _latest_file(root / "rates", series)
    if path is None:
        raise FileNotFoundError(series)
    return parse_fred_csv(path.read_text(encoding="utf-8-sig", errors="replace")), path.name


def _rows_xlsx(path: Path) -> list[tuple[list, list]]:
    from openpyxl import load_workbook
    wb = load_workbook(path, data_only=True, read_only=True)
    out: list[tuple[list, list]] = []
    try:
        for ws in wb.worksheets:
            for row in ws.iter_rows():
                values = [c.value for c in row]
                formats = [c.number_format or "" for c in row]
                if any(v is not None and str(v).strip() for v in values):
                    out.append((values, formats))
    finally:
        wb.close()
    return out


def _rows_xls(path: Path) -> list[tuple[list, list]]:
    import xlrd
    book = xlrd.open_workbook(str(path))
    out: list[tuple[list, list]] = []
    for sheet in book.sheets():
        for r in range(sheet.nrows):
            values, formats = [], []
            for c in range(sheet.ncols):
                cell = sheet.cell(r, c)
                values.append(cell.value if cell.ctype else None)
                formats.append("")
            if any(v is not None and str(v).strip() for v in values):
                out.append((values, formats))
    return out


def _table_rows(path: Path) -> list[tuple[list, list]]:
    if path.suffix.lower() == ".xls":
        return _rows_xls(path)
    return _rows_xlsx(path)


def _header(value) -> str:
    return re.sub(r"\s+", " ", str(value or "")).strip().lower()


def as_decimal(value, number_format: str = "") -> float | None:
    """A Damodaran percent-or-decimal cell as a decimal. 2.22 and 2.22% both become 0.0222.
    A value already between -1 and 1 is kept, unless the cell format is a percent (openpyxl
    has already divided it)."""
    if value is None:
        return None
    original = str(value).strip()
    if original.lower() in _MISSING:
        return None
    percent_mark = "%" in original or "%" in (number_format or "")
    text = original.replace("%", "").replace(",", "").strip()
    try:
        number = float(text)
    except ValueError:
        return None
    if percent_mark and "%" in original:
        return number / 100.0
    if percent_mark and "%" not in original:
        return number
    if abs(number) > 1:
        return number / 100.0
    return number


def parse_damodaran_crp(path: Path, column: str) -> dict[str, float]:
    """Country name, lower-cased, to the named premium as a decimal."""
    want = _header(column)
    rows = _table_rows(path)
    header_at = None
    col = None
    country_col = 0
    for i, (values, _) in enumerate(rows[:40]):
        heads = [_header(v) for v in values]
        if "country" not in heads and not any(h.startswith("country") for h in heads):
            continue
        country_col = next(n for n, h in enumerate(heads) if h == "country" or h.startswith("country"))
        exact = [n for n, h in enumerate(heads) if h == want]
        fuzzy = [n for n, h in enumerate(heads) if want and want in h]
        found = exact or fuzzy
        if found:
            header_at, col = i, found[0]
            break
    if header_at is None or col is None:
        return {}
    raw: list[tuple[str, float, str]] = []
    for values, formats in rows[header_at + 1:]:
        if country_col >= len(values) or col >= len(values):
            continue
        name = _header(values[country_col]).rstrip("*").strip()
        if not name or name in ("country", "total"):
            continue
        fmt = formats[col] if col < len(formats) else ""
        number = _raw_number(values[col])
        if number is None:
            continue
        text = str(values[col])
        if "%" in text:
            kind = "text"
        elif "%" in (fmt or ""):
            kind = "excel"
        else:
            kind = "plain"
        raw.append((name, number, kind))
    return _scale_premiums(raw)


def _raw_number(value) -> float | None:
    if value is None:
        return None
    text = str(value).strip().replace("%", "").replace(",", "")
    if text.lower() in _MISSING:
        return None
    try:
        return float(text)
    except ValueError:
        return None


def _scale_premiums(raw: list[tuple[str, float, str]]) -> dict[str, float]:
    """`text` percents (the '%' was stripped off the number) are divided by 100.
    `excel` percents are already decimals. A plain column with any value above 1 is in percent points."""
    if not raw:
        return {}
    plain = [number for _, number, kind in raw if kind == "plain"]
    divide_plain = any(abs(number) > 1 for number in plain)
    out = {}
    for name, number, kind in raw:
        if kind == "text" or (kind == "plain" and divide_plain):
            out[name] = number / 100.0
        else:
            out[name] = number
    return out


def lookup_country(table: dict[str, float], country: str) -> float | None:
    key = _header(country)
    if key in table:
        return table[key]
    aliases = {
        "united states": ("united states", "united states of america", "usa", "us"),
        "united kingdom": ("united kingdom", "uk", "u.k."),
        "india": ("india",),
        "australia": ("australia",),
    }
    for names in aliases.values():
        if key in names:
            for name in names:
                if name in table:
                    return table[name]
    return None


def parse_imf_weo(path: Path) -> dict[str, dict[int, float]]:
    """ISO code (2- and 3-letter, when both are known) to year to PCPIPCH in percent.
    Streams the file; only the inflation rows are kept."""
    out: dict[str, dict[int, float]] = {}
    with path.open(encoding="utf-8-sig", errors="replace", newline="") as fh:
        sample = fh.readline()
        fh.seek(0)
        dialect = csv.excel_tab if "\t" in sample else csv.excel
        reader = csv.reader(fh, dialect)
        header = None
        iso_i = code_i = None
        year_cols: list[tuple[int, int]] = []
        for row in reader:
            if header is None:
                heads = [_header(c) for c in row]
                if not any("weo subject code" in h or h == "subject code" or "pcpipch" in h for h in heads):
                    if "iso" not in heads and "weo country code" not in heads:
                        continue
                header = heads
                iso_i = next((i for i, h in enumerate(heads) if h == "iso" or h.startswith("iso")), None)
                code_i = next((i for i, h in enumerate(heads) if "subject code" in h), None)
                for i, h in enumerate(heads):
                    m = re.match(r"(19|20)\d{2}", h)
                    if m:
                        year_cols.append((i, int(m.group(0))))
                continue
            if code_i is None or iso_i is None:
                break
            if code_i >= len(row) or _header(row[code_i]) not in ("pcpipch",):
                continue
            iso = str(row[iso_i]).strip().upper()
            if not iso:
                continue
            series: dict[int, float] = {}
            for i, year in year_cols:
                if i >= len(row):
                    continue
                number = as_percent(row[i])
                if number is not None:
                    series[year] = number
            if series:
                out.setdefault(iso, {}).update(series)
    return out


def as_percent(value) -> float | None:
    """An IMF inflation cell, already in percent (2.1 means 2.1%)."""
    if value is None:
        return None
    text = str(value).strip().replace(",", "")
    if text.lower() in _MISSING:
        return None
    try:
        return float(text)
    except ValueError:
        return None


def parse_implied_erp(path: Path, as_of: date) -> tuple[str, float] | None:
    """Damodaran implied ERP for the latest period on or before `as_of`, in percent.
    Returns `(period label, percent)` or None when the file has no such column."""
    rows = _table_rows(path)
    header_at = year_col = prem_col = None
    for i, (values, _) in enumerate(rows[:30]):
        heads = [_header(v) for v in values]
        years = [n for n, h in enumerate(heads) if h in ("year", "date", "month")]
        prems = [n for n, h in enumerate(heads) if "implied" in h and ("premium" in h or "erp" in h)]
        if not prems:
            prems = [n for n, h in enumerate(heads) if h in ("erp", "implied premium", "implied erp")]
        if years and prems:
            header_at, year_col, prem_col = i, years[0], prems[0]
            break
    if header_at is None:
        return None
    best: tuple[date, str, float] | None = None
    for values, formats in rows[header_at + 1:]:
        if year_col >= len(values) or prem_col >= len(values):
            continue
        period = _period_cell(values[year_col])
        if period is None or period[0] > as_of:
            continue
        number = _erp_percent(values[prem_col], formats[prem_col] if prem_col < len(formats) else "")
        if number is None:
            continue
        if best is None or period[0] > best[0]:
            best = (period[0], period[1], number)
    if best is None:
        return None
    return best[1], best[2]


def _period_cell(value) -> tuple[date, str] | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.date(), value.date().isoformat()
    if isinstance(value, date):
        return value, value.isoformat()
    text = str(value).strip()
    if re.fullmatch(r"\d{4}", text):
        year = int(text)
        return date(year, 12, 31), text
    if re.fullmatch(r"\d{4}\.\d+", text):
        year = int(float(text))
        return date(year, 12, 31), str(year)
    for fmt in ("%Y-%m-%d", "%Y-%m", "%b-%Y", "%B %Y"):
        try:
            parsed = datetime.strptime(text[:10] if fmt == "%Y-%m-%d" else text, fmt)
            return parsed.date(), text
        except ValueError:
            continue
    return None


def _erp_percent(value, number_format: str) -> float | None:
    """Implied ERP as percent points (4.5 means 4.5%). A decimal below 1, or an Excel percent, is scaled."""
    if value is None:
        return None
    text = str(value).strip().replace(",", "")
    if text.lower() in _MISSING:
        return None
    try:
        number = float(text.replace("%", ""))
    except ValueError:
        return None
    if "%" in text:
        return number
    if "%" in (number_format or ""):
        return number * 100.0
    if abs(number) <= 1:
        return number * 100.0
    return number


def files_named(root: Path, prefix: str) -> list[Path]:
    folder = root / "rates"
    if not folder.is_dir():
        return []
    return [p for p in folder.iterdir() if p.is_file() and p.name.lower().startswith(prefix.lower())]
