"""Read NSE equity-list and index-constituent files into security fields."""
from __future__ import annotations

import csv
import re
from pathlib import Path


def read_reference_table(path: Path) -> list[dict]:
    raw = path.read_bytes()
    text = raw.decode("utf-8-sig", errors="replace")
    if "symbol" not in text.casefold() and "isin" not in text.casefold():
        text = raw.decode("cp1252", errors="replace")
    lines = text.splitlines()
    header_at = None
    for i, line in enumerate(lines[:40]):
        if re.search(r"symbol", line, re.I):
            header_at = i
            break
    if header_at is None:
        raise ValueError(f"{path.name} has no Symbol column")
    out = []
    for row in csv.DictReader(lines[header_at:]):
        cleaned = {(k or "").strip().casefold(): (v or "").strip() for k, v in row.items()}
        symbol = _pick(cleaned, "symbol")
        if not symbol:
            continue
        out.append({
            "symbol": symbol.upper(),
            "name": _pick(cleaned, "name of company", "company name", "name"),
            "isin": _pick(cleaned, "isin number", "isin code", "isin"),
            "industry": _pick(cleaned, "industry"),
            "basic_industry": _pick(cleaned, "basic industry"),
        })
    return out


def _pick(row: dict, *names: str) -> str | None:
    for name in names:
        value = row.get(name)
        if value:
            return value
    return None
