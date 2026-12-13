"""Header words for an order-book sheet. config/order_book_columns.yaml, with a local override."""
from __future__ import annotations

import re

from ppa.config import load_yaml

_KEYS = ("customer", "sow", "type", "start", "end", "amount_open", "amount", "total_labels", "type_keep")


def synonyms() -> dict[str, list[str]]:
    raw = load_yaml("order_book_columns") or {}
    return {k: [str(x) for x in (raw.get(k) or [])] for k in _KEYS}


def norm_label(text) -> str:
    return re.sub(r"[^a-z0-9]+", " ", str(text or "").lower()).strip()


def matches(text, names: list[str]) -> bool:
    """True when `text` is one of `names`, or contains it as its own word or phrase."""
    header = norm_label(text)
    if not header:
        return False
    for name in names:
        syn = norm_label(name)
        if not syn:
            continue
        if header == syn:
            return True
        if len(syn) < 3:
            continue
        if re.search(rf"(^| ){re.escape(syn)}( |$)", header):
            return True
    return False


def is_total_label(text, labels: list[str]) -> bool:
    """The row label is a total line, not a customer whose name begins with the same word."""
    header = norm_label(text)
    if not header:
        return False
    return header in {norm_label(x) for x in labels if norm_label(x)}


def type_kept(text, keep: list[str]) -> bool:
    """A blank type stays. Any other type stays only when it is one of the keep words."""
    header = norm_label(text)
    if not header:
        return True
    for name in keep:
        syn = norm_label(name)
        if syn and (header == syn or re.search(rf"(^| ){re.escape(syn)}( |$)", header)):
            return True
    return False
