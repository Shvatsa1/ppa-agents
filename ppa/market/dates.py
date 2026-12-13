"""Integer dates as yyyymmdd. Excel is not involved; this is the pack's own key."""
from __future__ import annotations

from datetime import date, datetime


def to_d(value: date) -> int:
    return value.year * 10000 + value.month * 100 + value.day


def from_d(value: int) -> date:
    year, month_day = divmod(int(value), 10000)
    month, day = divmod(month_day, 100)
    return date(year, month, day)


def parse_d(text: str) -> int:
    """Accept `2011-01-03`, `2011-01-03T09:15:00`, `2014-06-02 00:00:00`, or `02-06-2014`."""
    raw = text.strip()
    if len(raw) >= 10 and raw[4] == "-" and raw[7] == "-":
        return int(raw[0:4] + raw[5:7] + raw[8:10])
    if len(raw) >= 10 and raw[2] == "-" and raw[5] == "-":
        return int(raw[6:10] + raw[3:5] + raw[0:2])
    raise ValueError(f"unrecognised date: {text!r}")


def parse_date(text: str) -> date:
    return from_d(parse_d(text))


def stamp(value: date | datetime | None = None) -> str:
    when = value or datetime.now()
    if isinstance(when, datetime):
        when = when.date()
    return when.strftime("%Y%m%d")
