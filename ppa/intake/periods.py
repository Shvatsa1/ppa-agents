"""Period labels -> GT convention: FY<yy><A|E>, Indian fiscal year ending 31 March by default.

    "FY23", "FY 2022-23", "2022-23", "Mar-23", "31-Mar-2023", datetime(2023,3,31)  -> FY23
    "FY25E", "FY2025P", "FY26 Projected", "Budget FY25", "Plan 2026"               -> FY25E ...
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import date, datetime

EST_WORDS = re.compile(r"\b(projected|projections?|proj|forecasts?|fcst|budget|plan|estimate[ds]?|est|bp|pfi|outlook)\b", re.I)
ACT_WORDS = re.compile(r"\b(actuals?|audited|reported|provisional|unaudited)\b", re.I)
MONTHS = {m: i for i, m in enumerate(["jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep",
                                      "oct", "nov", "dec"], 1)}


@dataclass(frozen=True)
class Period:
    fy: int                      # fiscal year end, e.g. 2023
    kind: str | None             # "A", "E" or None (unknown)

    def label(self, default_kind: str = "A") -> str:
        return f"FY{self.fy % 100:02d}{self.kind or default_kind}"


def _fy_from_date(d: date, fye_month: int = 3) -> int:
    return d.year if d.month <= fye_month else d.year + 1


def _yy(y: int) -> int:
    return y if y > 1900 else 2000 + y


def parse_period(value, fye_month: int = 3) -> Period | None:
    if isinstance(value, (datetime, date)):
        d = value.date() if isinstance(value, datetime) else value
        return Period(_fy_from_date(d, fye_month), None) if 1990 < d.year < 2100 else None
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        v = int(value)
        return Period(v, None) if float(value) == v and 1990 < v < 2100 else None
    if not isinstance(value, str):
        return None
    t = value.strip()
    if t.startswith("I:"):
        return None
    if not t or len(t) > 40:
        return None
    kind = None
    if EST_WORDS.search(t):
        kind = "E"
    elif ACT_WORDS.search(t):
        kind = "A"
    low = t.lower()

    # FY 2022-23 / 2022-23 / FY22-23 / 2022/23
    m = re.search(r"(?:fy\s*'?)?(\d{2}|\d{4})\s*[-/–]\s*(\d{2}|\d{4})\b", low)
    if m:
        a, b = _yy(int(m.group(1))), int(m.group(2))
        b = _yy(b) if b >= 100 else (a // 100) * 100 + b
        if b == a + 1:
            return Period(b, kind or _suffix_kind(low, m.end()))
    # FY23, FY2023, FY 23E, FY'24P
    m = re.search(r"\bfy\s*'?(\d{4}|\d{2})\s*([aefpb])?\b", low)
    if m:
        return Period(_yy(int(m.group(1))), kind or _kind_letter(m.group(2)) or _suffix_kind(low, m.end()))
    # March 31, 2025 / Mar 31 2025 (month, day, year)
    m = re.search(r"\b(jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)[a-z]*\.?\s+(\d{1,2})(?:st|nd|rd|th)?\s*,?\s*(\d{4})\b", low)
    if m and 1 <= int(m.group(2)) <= 31:
        d = date(int(m.group(3)), MONTHS[m.group(1)], 1)
        return Period(_fy_from_date(d, fye_month), kind or _suffix_kind(low, m.end()))
    # Mar-23, March 2023, 31-Mar-2023, 31 Mar 23, 31st March, 2025
    # a 2-digit number followed by a 4-digit year is the day ("March 31 2025" read in pieces), not the year
    m = re.search(r"(?:\d{1,2}[\s\-./])?(jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)[a-z]*[\s\-.'/,]*(\d{4}|\d{2})\b(?!\s*,?\s*(?:19|20)\d{2})", low)
    if m:
        d = date(_yy(int(m.group(2))), MONTHS[m.group(1)], 1)
        return Period(_fy_from_date(d, fye_month), kind or _suffix_kind(low, m.end()))
    # 31.03.2023 / 31/03/2023
    m = re.search(r"\b(\d{1,2})[./-](\d{1,2})[./-](\d{4})\b", low)
    if m and 1 <= int(m.group(2)) <= 12:
        d = date(int(m.group(3)), int(m.group(2)), 1)
        return Period(_fy_from_date(d, fye_month), kind)
    # 2023 / 2023E / CY2023
    m = re.fullmatch(r"(?:cy\s*)?(\d{4})\s*([aefp])?", low.replace("(", "").replace(")", "").strip())
    if m and 1990 < int(m.group(1)) < 2100:
        return Period(int(m.group(1)), kind or _kind_letter(m.group(2)))
    return None


def _kind_letter(ch: str | None) -> str | None:
    if not ch:
        return None
    return "A" if ch == "a" else "E"


def _suffix_kind(low: str, pos: int) -> str | None:
    m = re.match(r"\s*\(?([aefp])\)?\b", low[pos:])
    return _kind_letter(m.group(1)) if m else None
