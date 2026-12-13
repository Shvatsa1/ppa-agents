"""Stitch old NSE index names onto the names used now.

`CNX Nifty` becomes `Nifty 50` (the mechanical `Nifty ` + rest rule would
produce `Nifty Nifty`). Every other `CNX <rest>` becomes `Nifty <rest>` only
when that Nifty series is actually in the source. On a date where both names
have a close, the canonical close is the one kept.
"""
from __future__ import annotations

from ppa.config import load_yaml

CNX_NIFTY = "CNX Nifty"
NIFTY_50 = "Nifty 50"


def alias_table() -> dict[str, list[str]]:
    """Canonical name -> old names, from config/market/indices.yaml."""
    loaded = load_yaml("market/indices")
    raw = loaded.get("aliases") or {}
    out: dict[str, list[str]] = {}
    for canonical, aliases in raw.items():
        if isinstance(aliases, str):
            aliases = [aliases]
        out[str(canonical)] = [str(a) for a in (aliases or [])]
    return out


def sector_map() -> dict[str, str]:
    loaded = load_yaml("market/indices")
    raw = loaded.get("sectors") or {}
    return {str(k).casefold(): str(v) for k, v in raw.items()}


def sector_index(industry: str | None) -> str | None:
    """Index name for an industry label, or None when the map has no entry."""
    if not industry:
        return None
    table = sector_map()
    key = " ".join(industry.casefold().replace("&", " and ").split())
    if key in table:
        return table[key]
    anded = key.replace(" and ", " & ")
    return table.get(anded)


def stitching_map(names: set[str], aliases: dict[str, list[str]] | None = None) -> dict[str, str]:
    """Old name -> canonical name. Names that are already canonical are absent."""
    aliases = alias_table() if aliases is None else aliases
    mapping: dict[str, str] = {}
    for canonical, old_names in aliases.items():
        for old in old_names:
            if old and old != canonical:
                mapping[old] = canonical
    for name in names:
        if name in mapping or not name.startswith("CNX "):
            continue
        proposed = NIFTY_50 if name == CNX_NIFTY else "Nifty " + name[4:]
        if proposed in names and proposed != name:
            mapping[name] = proposed
    return mapping


def stitch_closes(rows: list[tuple[str, int, float]], mapping: dict[str, str]) -> tuple[list[tuple[str, int, float]], list[dict]]:
    """Merge (name, yyyymmdd, close) rows. Canonical wins when both names exist that day."""
    raw: dict[tuple[str, int], float] = {}
    for name, day, close in rows:
        raw[(name, day)] = close
    chosen: dict[tuple[str, int], float] = {}
    for (name, day), close in raw.items():
        canonical = mapping.get(name, name)
        key = (canonical, day)
        if key not in chosen or name == canonical:
            chosen[key] = close
    merged = [(name, day, close) for (name, day), close in sorted(chosen.items())]
    report = []
    for old, canonical in sorted(mapping.items()):
        old_days = {day for (name, day) in raw if name == old}
        canon_days = {day for (name, day) in raw if name == canonical}
        report.append({
            "from": old,
            "to": canonical,
            "source_rows": len(old_days),
            "dates_kept_canonical": len(old_days & canon_days),
            "dates_filled_from_source": len(old_days - canon_days),
        })
    return merged, report
