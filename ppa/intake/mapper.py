"""Source line label -> canonical FSA line item.

Order (KICKOFF Step 4.3): client mapping memory -> synonyms.yaml -> rapidfuzz (>= 90) -> model.
Deterministic passes run first; only leftovers go to the model, in one batch per table.
"""
from __future__ import annotations

import re
from collections import Counter
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path

import yaml
from rapidfuzz import fuzz, process

from ppa import config
from ppa.intake import fsa

IGNORE = "ignore"


def normalise_label(label: str) -> str:
    t = label.lower().strip()
    t = re.sub(r"\(\s*(?:refer\s+)?note\s*[\w.]+\s*\)|\bnote\s*\d+[\w.]*", " ", t)
    t = re.sub(r"^\s*(?:\(?[ivxlc]+\)|\(?[a-z]\)|\d+(?:\.\d+)*[.)]?|[-•*])\s+", "", t)   # numbering
    t = re.sub(r"^(?:less|add)\s*[:\-]\s*", "", t)
    # a rate quoted in the name ("tax @ 25%", "interest (9.5%)") does not change what the line is
    t = re.sub(r"(?:@|\bat\b)\s*\d+(?:\.\d+)?\s*%|\(\s*@?\s*\d+(?:\.\d+)?\s*%\s*\)", " ", t)
    t = t.replace("&", " and ")
    t = re.sub(r"[^a-z0-9 ]+", " ", t)
    return re.sub(r"\s+", " ", t).strip()


@lru_cache(maxsize=1)
def synonym_index() -> dict[str, str]:
    idx: dict[str, str] = {}
    counts = Counter(normalise_label(li.label) for li in fsa.catalog())
    for li in fsa.catalog():
        if counts[normalise_label(li.label)] == 1:   # GT repeats some labels (e.g. "Lease liabilities")
            idx[normalise_label(li.label)] = li.id
        idx[normalise_label(li.id.replace("_", " "))] = li.id
    for item_id, words in (config.load_yaml("synonyms").get("synonyms") or {}).items():
        for w in words or []:
            idx.setdefault(normalise_label(str(w)), item_id)
    return idx


def client_memory_path(client: str) -> Path | None:
    if not client:
        return None
    safe = re.sub(r"[^a-z0-9_-]+", "-", client.lower()).strip("-")
    return config.LOCAL_DIR / "clients" / safe / "mappings.yaml" if safe else None


def load_client_memory(client: str) -> dict[str, str]:
    p = client_memory_path(client)
    if p and p.exists():
        return {normalise_label(k): v for k, v in (yaml.safe_load(p.read_text(encoding="utf-8")) or {}).items()}
    return {}


def save_client_memory(client: str, additions: dict[str, str]) -> None:
    p = client_memory_path(client)
    if not p or not additions:
        return
    p.parent.mkdir(parents=True, exist_ok=True)
    current = yaml.safe_load(p.read_text(encoding="utf-8")) if p.exists() else {}
    current = current or {}
    current.update(additions)
    p.write_text(yaml.safe_dump(dict(sorted(current.items())), allow_unicode=True), encoding="utf-8")


@dataclass
class Match:
    fsa_id: str | None
    method: str
    confidence: str
    reasoning: str = ""


def schedule_section(text: str | None, statement: str | None = None) -> str | None:
    s = normalise_label(text or "")
    if statement == "bs":
        if "non current" in s or "long term" in s: return "non_current_assets" if "asset" in s else "non_current_liabilities"
        if "current" in s or "short term" in s: return "current_assets" if "asset" in s else "current_liabilities"
        if "equity" in s or "shareholder" in s: return "equity"
    if statement == "pnl":
        if "tax" in s: return "tax"
        if "finance" in s or "interest" in s: return "finance"
        if "employee" in s or "expense" in s: return "operating_expenses"
        if "income" in s or "revenue" in s: return "income"
        if "profit" in s: return "profit"
    return None


def schedule_items(statement: str | None = None, section: str | None = None) -> list[dict]:
    items = config.load_yaml("schedule_iii").get("items") or []
    return [x for x in items if (statement is None or x.get("statement") == statement)
            and (section is None or x.get("section") == section)]


_SWAPS = (("long_term_", "short_term_"), ("non_current_", "current_"), ("_non_current", "_current"))


def _same_side(fsa_id: str | None, section_key: str | None) -> str | None:
    """A label matched without its heading ("Term loans") goes to the line on the heading's side of the balance
    sheet: under current liabilities, short-term borrowings. With no line on that side, undecided (None)."""
    by = fsa.by_id()
    line = by.get(fsa_id) if fsa_id else None
    if line is None or line.statement != "bs" or not section_key or line.section == section_key:
        return fsa_id
    if section_key.replace("non_", "") != line.section.replace("non_", ""):
        return fsa_id                                  # a heading on the other side (assets vs liabilities)
    for a, b in _SWAPS:
        for x, y in ((a, b), (b, a)):
            other = fsa_id.replace(x, y, 1)
            if other != fsa_id and other in by and by[other].section == section_key:
                return other
    return None


def deterministic_match(label: str, statement_hint: str | None, memory: dict[str, str],
                        section: str | None = None) -> Match | None:
    """Exact client memory / synonym match, then fuzzy. Returns None when undecided."""
    norm = normalise_label(label)
    if not norm:
        return None
    if norm in memory:
        return Match(memory[norm], "client_memory", "high", "Saved answer for this client.")
    allowed = {li.id for li in fsa.catalog() if statement_hint in (None, "projections", li.statement) or li.memo}
    idx = synonym_index()
    section_key = schedule_section(section, statement_hint)
    hit = _same_side(idx.get(norm), section_key)
    if hit and hit in allowed:
        return Match(hit, "synonym", "high", "")
    for item in schedule_items(statement_hint, section_key):
        names = [item.get("label", ""), *(item.get("aliases") or [])]
        if norm in {normalise_label(x) for x in names} and item.get("fsa_id") in allowed:
            return Match(item["fsa_id"], "schedule_iii", "medium",
                         f"Schedule III line '{item['label']}' maps to '{fsa.by_id()[item['fsa_id']].label}'.")
    choices = {k: v for k, v in idx.items() if v in allowed}
    if choices:
        best = process.extractOne(norm, list(choices), scorer=fuzz.token_sort_ratio)
        if best and best[1] >= 90:
            fid = choices[best[0]]
            return Match(fid, "fuzzy", "medium", f"Close match ({best[1]:.0f}%) to '{best[0]}'.")
    return None
