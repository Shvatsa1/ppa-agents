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


def deterministic_match(label: str, statement_hint: str | None, memory: dict[str, str]) -> Match | None:
    """Exact client memory / synonym match, then fuzzy. Returns None when undecided."""
    norm = normalise_label(label)
    if not norm:
        return None
    if norm in memory:
        return Match(memory[norm], "client_memory", "high", "Saved answer for this client.")
    allowed = {li.id for li in fsa.catalog() if statement_hint in (None, "projections", li.statement)}
    idx = synonym_index()
    hit = idx.get(norm)
    if hit and hit in allowed:
        return Match(hit, "synonym", "high", f"Known synonym of '{fsa.by_id()[hit].label}'.")
    choices = {k: v for k, v in idx.items() if v in allowed}
    if choices:
        best = process.extractOne(norm, list(choices), scorer=fuzz.token_sort_ratio)
        if best and best[1] >= 90:
            fid = choices[best[0]]
            return Match(fid, "fuzzy", "medium", f"Close match ({best[1]:.0f}%) to '{best[0]}'.")
    return None
