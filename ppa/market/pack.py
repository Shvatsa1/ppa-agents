"""Read API for the local market-data pack (spec 02).

Wave 1 checks that the pack is installed and raises PackMissing with its path when it is not.
The bodies that read prices, indices and rates are spec 02.
"""
from __future__ import annotations

from datetime import date
from pathlib import Path

from ppa import config


class PackMissing(FileNotFoundError):
    def __init__(self, path: Path):
        self.path = path
        super().__init__(f"market data package not installed: {path}")


def pack_dir() -> Path:
    raw = config.setting("MARKET_PACK_DIR")
    return Path(raw) if raw else config.DATA_DIR / "market"


def _require() -> Path:
    path = pack_dir()
    if not (path / "manifest.json").is_file() and not (path / "pack.sqlite").is_file():
        raise PackMissing(path)
    return path


def closes(symbol: str, start: date, end: date, adjusted: bool = True):
    _require()
    raise NotImplementedError("closes is spec 02")


def index_closes(name: str, start: date, end: date):
    _require()
    raise NotImplementedError("index_closes is spec 02")


def available_indices() -> list[str]:
    _require()
    raise NotImplementedError("available_indices is spec 02")


def security(symbol: str) -> dict | None:
    _require()
    raise NotImplementedError("security is spec 02")


def shares_outstanding(symbol: str, on: date) -> tuple[float, str] | None:
    _require()
    raise NotImplementedError("shares_outstanding is spec 02")


def coverage() -> dict:
    _require()
    raise NotImplementedError("coverage is spec 02")


def rate_series(series: str):
    _require()
    raise NotImplementedError("rate_series is spec 02")
