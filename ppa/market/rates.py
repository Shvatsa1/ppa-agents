"""Download rate and reference files. The bytes are saved before any parsing."""
from __future__ import annotations

import csv
import io
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit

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
