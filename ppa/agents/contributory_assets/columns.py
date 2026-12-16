"""Match employee-file headers to fields. Normalised text first, then rapidfuzz at 90 or above."""
from __future__ import annotations

import re

from rapidfuzz import fuzz

from ppa import config
from ppa.intake.mapper import normalise_label

PAY_FIELDS = ("annual_pay", "monthly_pay", "pay")
PERSON_FIELDS = ("designation", "grade")
# Sent to a model only as a column letter. Values in these columns are never included.
REDACTED_FIELDS = ("employee_id",)


def synonyms() -> dict[str, list[str]]:
    raw = config.load_yaml("workforce_columns")
    out: dict[str, list[str]] = {}
    for field, words in raw.items():
        if isinstance(words, list):
            out[field] = [str(w) for w in words if str(w).strip()]
    return out


def _score(header: str, synonym: str) -> float | None:
    if header == synonym:
        return 100.0
    if synonym in header:
        return 96.0 + min(len(synonym), 30) / 100.0
    if len(header) >= 4 and header in synonym:
        return 93.0
    ratio = float(fuzz.ratio(header, synonym))
    if ratio >= 90:
        return ratio
    return None


def score_header(header: str, words: dict[str, list[str]] | None = None) -> tuple[str, float] | None:
    """Best field for one header cell, or None when nothing clears the bar."""
    h = normalise_label(header or "")
    if not h or re.fullmatch(r"\d+", h):
        return None
    best: tuple[str, float] | None = None
    for field, syns in (words if words is not None else synonyms()).items():
        for word in syns:
            n = normalise_label(word)
            if not n:
                continue
            s = _score(h, n)
            if s is not None and (best is None or s > best[1]):
                best = (field, s)
    return best


def match_headers(headers: list[str], words: dict[str, list[str]] | None = None) -> dict[str, int]:
    """field -> column index. Each field and each column is used at most once; higher scores win."""
    words = words if words is not None else synonyms()
    cands: list[tuple[float, int, str]] = []
    for i, header in enumerate(headers):
        hit = score_header(header, words)
        if hit:
            cands.append((hit[1], i, hit[0]))
    cands.sort(key=lambda t: (-t[0], t[1]))
    used_fields: set[str] = set()
    used_cols: set[int] = set()
    out: dict[str, int] = {}
    for _score_n, col, field in cands:
        if field in used_fields or col in used_cols:
            continue
        used_fields.add(field)
        used_cols.add(col)
        out[field] = col
    return out


def header_is_usable(matched: dict[str, int]) -> bool:
    """A designation or grade column and a pay column. Otherwise the model is asked."""
    return any(f in matched for f in PERSON_FIELDS) and any(f in matched for f in PAY_FIELDS)


def redacted_columns(matched: dict[str, int]) -> set[int]:
    """Columns whose values must not be sent to a model (identifiers)."""
    return {matched[f] for f in REDACTED_FIELDS if f in matched}


def basis_from_header(header: str) -> str | None:
    """annual / monthly from the pay column's own words. Monthly wins over CTC when both are written."""
    n = normalise_label(header or "")
    if re.search(r"\b(monthly|per month)\b", n):
        return "monthly"
    if re.search(r"\b(annual|per annum|ctc|cost to company)\b", n) or re.search(r"\bp a\b", n):
        return "annual"
    return None
