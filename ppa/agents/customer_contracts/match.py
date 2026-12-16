"""Match an order-book customer to the customer list, after that list's own merges."""
from __future__ import annotations

from rapidfuzz import fuzz, process

from ppa.intake.names import compact, normalise


def canonical_names(customer_relationships: dict | None) -> list[str]:
    """One name per customer after merges. A merged row contributes the name it was merged into."""
    found: list[str] = []
    seen: set[str] = set()
    for row in (customer_relationships or {}).get("customers") or []:
        name = str(row.get("merge_into") or row.get("name") or "").strip()
        key = normalise(name)
        if key and key not in seen:
            seen.add(key)
            found.append(name)
    return found


def match_customer(raw: str, names: list[str]) -> tuple[str | None, float | None]:
    """Normalised name, then a fuzzy score of at least 90. Returns (matched name, score)."""
    key = normalise(raw)
    if not key or not names:
        return None, None
    folded = compact(key)
    for name in names:
        other = normalise(name)
        if other == key or compact(other) == folded:
            return name, 100.0
    choice_keys = [normalise(name) for name in names]
    best = process.extractOne(key, choice_keys, scorer=fuzz.token_sort_ratio)
    if best and best[1] >= 90:
        return names[best[2]], float(best[1])
    return None, float(best[1]) if best else None
