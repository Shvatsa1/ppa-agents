"""Download rate files, and read the files the market pack stores.

Downloads save the bytes before any parsing. The readers below only parse those files.
"""
from __future__ import annotations

import csv
import io
import re
from dataclasses import dataclass, field
from datetime import date, datetime
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit

import pandas as pd

from ppa.market.build import apply_reference
from ppa.market.httpclient import FetchError, NSE_HEADERS, Throttle, client, get_bytes, warm_nse
from ppa.market.rawstore import save_raw

FRED = "https://fred.stlouisfed.org/graph/fredgraph.csv?id={series}"
YIELD_SERIES = ("DGS20", "DGS1", "DGS2", "DGS3")
CTRYPREM = "https://pages.stern.nyu.edu/~adamodar/pc/datasets/ctryprem.xlsx"
CTRYPREM_ARCHIVE = "https://pages.stern.nyu.edu/~adamodar/pc/archives/ctryprem{yy}.xlsx"
HISTIMPL = "https://pages.stern.nyu.edu/~adamodar/pc/datasets/histimpl.xls"
EQUITY_LIST = "https://nsearchives.nseindia.com/content/equities/EQUITY_L.csv"
CONSTITUENTS = (
    ("ind_niftytotalmarket_list", "https://niftyindices.com/IndexConstituent/ind_niftytotalmarket_list.csv"),
    ("ind_niftymicrocap250_list", "https://niftyindices.com/IndexConstituent/ind_niftymicrocap250_list.csv"),
    ("ind_nifty500list", "https://niftyindices.com/IndexConstituent/ind_nifty500list.csv"),
)


@dataclass
class FetchReport:
    saved: list[str] = field(default_factory=list)
    skipped: list[str] = field(default_factory=list)
    failed: list[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return not self.failed


def fetch_rates(pack: Path, *, series: str | None = None, from_file: Path | None = None,
                weo_url: str | None = None, weo_edition: str = "latest",
                archive_years: range | None = None) -> FetchReport:
    report = FetchReport()
    rates = pack / "rates"
    if from_file is not None:
        if not series and not weo_url:
            raise SystemExit("pass --series with --from-file, or --weo-url with a download")
        stem, fmt = _manual_stem(series, from_file, weo_edition if series == "IMF_WEO" else None)
        path = save_raw(rates, stem, from_file.read_bytes(), from_file.resolve().as_uri(), fmt)
        report.saved.append(str(path))
        return report

    wanted = (series,) if series else YIELD_SERIES
    if series == "IMF_WEO":
        wanted = ()
    with client() as http:
        throttle = Throttle()
        for name in wanted:
            if name in YIELD_SERIES:
                _try(report, http, throttle, FRED.format(series=name), rates, name, "csv", required=True)
        if series in (None, "ctryprem"):
            _try(report, http, throttle, CTRYPREM, rates, "damodaran_ctryprem_current", "xlsx", required=True)
            year = datetime.now().year % 100
            years = archive_years if archive_years is not None else range(16, year + 1)
            for yy in years:
                _try(report, http, throttle, CTRYPREM_ARCHIVE.format(yy=f"{yy:02d}"), rates,
                     f"damodaran_ctryprem_{yy:02d}", "xlsx", required=False)
        if series in (None, "histimpl"):
            _try(report, http, throttle, HISTIMPL, rates, "damodaran_histimpl", "xls", required=True)
        if weo_url:
            _fetch_weo(report, http, throttle, weo_url, rates, weo_edition)
    return report


def fetch_reference(pack: Path, *, name: str | None = None, from_file: Path | None = None) -> FetchReport:
    report = FetchReport()
    folder = pack / "reference"
    items = [("EQUITY_L", EQUITY_LIST)] + list(CONSTITUENTS)
    if name:
        items = [item for item in items if item[0] == name]
        if not items:
            raise SystemExit(f"unknown reference {name}")
    if from_file is not None:
        if not name:
            raise SystemExit("pass --name with --from-file")
        path = save_raw(folder, name, from_file.read_bytes(), from_file.resolve().as_uri(), "csv")
        report.saved.append(str(path))
    else:
        with client() as http:
            throttle = Throttle()
            warm_nse(http, throttle)
            for stem, url in items:
                headers = NSE_HEADERS if "nseindia.com" in url else {
                    "User-Agent": NSE_HEADERS["User-Agent"],
                    "Referer": "https://www.niftyindices.com/",
                    "Accept": "text/csv,*/*",
                }
                _try(report, http, throttle, url, folder, stem, "csv", required=True, headers=headers)
    if report.saved:
        apply_reference(pack)
    return report


def _manual_stem(series: str | None, source: Path, edition: str | None) -> tuple[str, str]:
    fmt = source.suffix.lstrip(".").lower() or "csv"
    if series in YIELD_SERIES:
        return series, fmt
    if series == "ctryprem":
        return "damodaran_ctryprem_current", fmt
    if series == "histimpl":
        return "damodaran_histimpl", fmt
    if series == "IMF_WEO":
        return f"imf_weo_{edition or 'latest'}", fmt
    raise SystemExit(f"unknown series {series}")


def payload_format(url: str, content: bytes) -> str:
    """Extension of a download whose URL often has none. The IMF series arrives as comma-separated text."""
    suffix = Path(urlsplit(url).path).suffix.lower().lstrip(".")
    if suffix in {"csv", "tsv", "xls", "xlsx"}:
        return suffix
    if content[:2] == b"PK":
        return "xlsx"
    if content[:8] == bytes.fromhex("d0cf11e0a1b11ae1"):
        return "xls"
    first = content.splitlines()[0] if content else b""
    if b"\t" in first:
        return "tsv"
    return "csv"


def as_tsv(content: bytes, fmt: str) -> bytes | None:
    """Tab-separated copy of a text download. Spreadsheets stay as saved; they are not rewritten."""
    if fmt == "tsv":
        return content
    if fmt != "csv":
        return None
    text = content.decode("utf-8-sig")
    reader = csv.reader(io.StringIO(text))
    buf = io.StringIO()
    csv.writer(buf, delimiter="\t", lineterminator="\n").writerows(reader)
    return buf.getvalue().encode("utf-8")


def weo_request_url(url: str) -> str:
    """The IMF data API returns 400 when a query bracket is left raw. Encode those two characters only."""
    parts = urlsplit(url)
    query = parts.query.replace("[", "%5B").replace("]", "%5D")
    return urlunsplit((parts.scheme, parts.netloc, parts.path, query, parts.fragment))


def _fetch_weo(report, http, throttle, url: str, folder: Path, edition: str) -> None:
    # The data API returns XML unless the caller asks for text. The workbook page is a different host.
    url = weo_request_url(url)
    headers = {"Accept": "text/csv, text/tab-separated-values, */*"}
    try:
        content = get_bytes(http, url, throttle, headers)
    except FetchError as exc:
        report.failed.append(f"{url} ({exc})")
        return
    if content[:1] in (b"<", b"{"):
        report.failed.append(f"{url} (not a data file)")
        return
    fmt = payload_format(url, content)
    stem = f"imf_weo_{edition}"
    path = save_raw(folder, stem, content, url, fmt)
    report.saved.append(str(path))
    if fmt == "tsv":
        return
    tsv = as_tsv(content, fmt)
    if tsv is None:
        return
    report.saved.append(str(save_raw(folder, stem, tsv, url, "tsv")))


def _try(report, http, throttle, url, folder, stem, fmt, *, required: bool, headers=None) -> None:
    try:
        content = get_bytes(http, url, throttle, headers)
    except FetchError as exc:
        line = f"{url} ({exc})"
        if required:
            report.failed.append(line)
        else:
            report.skipped.append(line)
        return
    if content[:1] in (b"<", b"{"):
        line = f"{url} (not a data file)"
        (report.failed if required else report.skipped).append(line)
        return
    path = save_raw(folder, stem, content, url, fmt)
    report.saved.append(str(path))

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
    # Archived Damodaran names are `ctryprem25`, saved as `damodaran_ctryprem_25_<fetch date>`.
    # The two digits are the edition year. The trailing stamp is when the file was saved.
    archived = re.match(r"^(\d{2})_20\d{6}(?:_.*)?$", s)
    if archived:
        yy = int(archived.group(1))
        return date(2000 + yy if yy < 80 else 1900 + yy, 1, 1)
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
    """Country name, lower-cased, to the named premium as a decimal.

    The workbook's first sheet is narrative and mentions "country" in prose.
    Each sheet is scored on its own, and the sheet with the most country rows wins.
    """
    want = _header(column)
    best: list[tuple[str, float, str]] = []
    for rows in _sheet_rows(path):
        found = _crp_table(rows, want)
        if len(found) > len(best):
            best = found
    return _scale_premiums(best)


def _sheet_rows(path: Path) -> list[list[tuple[list, list]]]:
    if path.suffix.lower() == ".xls":
        import xlrd
        book = xlrd.open_workbook(str(path))
        sheets = []
        for sheet in book.sheets():
            rows = []
            for r in range(sheet.nrows):
                values, formats = [], []
                for c in range(sheet.ncols):
                    cell = sheet.cell(r, c)
                    values.append(cell.value if cell.ctype else None)
                    formats.append("")
                if any(v is not None and str(v).strip() for v in values):
                    rows.append((values, formats))
            sheets.append(rows)
        return sheets
    from openpyxl import load_workbook
    wb = load_workbook(path, data_only=True, read_only=True)
    sheets = []
    try:
        for ws in wb.worksheets:
            rows = []
            for row in ws.iter_rows():
                values = [c.value for c in row]
                formats = [c.number_format or "" for c in row]
                if any(v is not None and str(v).strip() for v in values):
                    rows.append((values, formats))
            sheets.append(rows)
    finally:
        wb.close()
    return sheets


def _crp_table(rows: list[tuple[list, list]], want: str) -> list[tuple[str, float, str]]:
    header_at = country_col = col = None
    for i, (values, _) in enumerate(rows[:30]):
        heads = [_header(v) for v in values]
        countries = [n for n, h in enumerate(heads) if h == "country" or h == "country name"]
        if not countries:
            continue
        exact = [n for n, h in enumerate(heads) if h == want]
        short = [n for n, h in enumerate(heads) if want and want in h and len(h) <= 40]
        found = exact or short
        if not found:
            continue
        header_at, country_col, col = i, countries[0], found[0]
        break
    if header_at is None:
        return []
    raw: list[tuple[str, float, str]] = []
    for values, formats in rows[header_at + 1:]:
        if country_col >= len(values) or col >= len(values):
            continue
        name = _header(values[country_col]).rstrip("*").strip()
        if not name or name in ("country", "total", "grand total") or len(name) > 60:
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
    return raw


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
                if {"country", "indicator", "time_period", "obs_value"} <= {str(c).strip().lower() for c in row}:
                    return _parse_weo_series(row, reader)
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


def _parse_weo_series(header, reader) -> dict[str, dict[int, float]]:
    """The IMF data API's layout: one row per country, indicator and year."""
    at = {str(c).strip().lower(): i for i, c in enumerate(header)}
    out: dict[str, dict[int, float]] = {}
    for row in reader:
        if len(row) <= at["obs_value"] or row[at["indicator"]].strip().upper() != "PCPIPCH":
            continue
        number, year = as_percent(row[at["obs_value"]]), row[at["time_period"]].strip()[:4]
        if number is not None and year.isdigit():
            out.setdefault(row[at["country"]].strip().upper(), {})[int(year)] = number
    return out


def weo_edition(as_of: date) -> tuple[int, str]:
    """The last World Economic Outlook out on a date: April's comes out mid-April, October's by mid-October."""
    if (as_of.month, as_of.day) >= (10, 20):
        return as_of.year, "oct"
    if (as_of.month, as_of.day) >= (4, 25):
        return as_of.year, "apr"
    return as_of.year - 1, "oct"


def fetch_weo_edition(pack: Path, as_of: date) -> Path | None:
    """Download the IMF's archived edition for a valuation date. None when the IMF does not hold it."""
    year, month = weo_edition(as_of)
    url = (f"https://api.imf.org/external/sdmx/3.0/data/dataflow/IMF.RES/WEO_{year}_{month.upper()}_VINTAGE"
           "/~/*?c[INDICATOR]=PCPIPCH")
    report = FetchReport()
    with client() as http:
        _fetch_weo(report, http, Throttle(), url, pack / "rates", f"{year}{month}")
    return Path(report.saved[0]) if report.saved else None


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
        implied = [n for n, h in enumerate(heads) if "implied" in h and ("premium" in h or "erp" in h)]
        # Damodaran's headline premium is the FCFE one (cash yield incl. buybacks). The DDM column (dividends
        # only) runs far lower, and the risk-adjusted / smoothed variants are alternatives, not the headline.
        prems = sorted(implied, key=lambda n: _implied_rank(heads[n]))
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


def _implied_rank(head: str) -> int:
    if "fcfe" in head and not any(w in head for w in ("risk", "smooth", "adjust")):
        return 0
    if "ddm" in head or "dividend" in head:
        return 3
    if "fcfe" in head:
        return 2
    return 1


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
    """Rate files whose names start with `prefix`. Sidecars (`*.meta.json`) are not data files."""
    folder = root / "rates"
    if not folder.is_dir():
        return []
    return [p for p in folder.iterdir()
            if p.is_file() and p.name.lower().startswith(prefix.lower())
            and not p.name.lower().endswith(".meta.json")]
