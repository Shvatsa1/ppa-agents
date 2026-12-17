"""Revenue streams -> GT's "Revenue Segment 1/2/3" rows, named after the client's own lines (deterministic).

GT's FSA P&L has three revenue rows whose labels are placeholders ("Revenue Segment 1" ...). Analysts
overwrite them with the target's revenue streams. Here the lines mapped to revenue (face lines, or the
note breakdown, e.g. "Sale of products" / "Rendering of services") are treated as streams:

* stream identity is the cleaned, normalised label, so the same stream lines up across years and files;
* streams are ordered by first appearance, latest actual year first;
* with more streams than free segment rows, the first ones get their own row and the rest share the last;
* a segment the analyst mapped explicitly (revenue_segment_2/3) keeps its lines and is not reused;
* a year that only has a single generic total ("Revenue from operations") while other years have a
  breakdown goes on the row that holds that total in the other years (Segment 1 when none does), and a note
  says so.

Only labels and groupings are decided here; the amounts are the client's figures, summed in Python.
"""
from __future__ import annotations

import re
from collections import Counter
from dataclasses import dataclass, field

from ppa.intake import mapper
from ppa.intake.periods import parse_period

AUTO_ID = "revenue_from_operations"
SEGMENT_IDS = [AUTO_ID, "revenue_segment_2", "revenue_segment_3"]
GENERIC = re.compile(r"^(?:total\s+)?(?:net\s+)?(?:revenue|sales|turnover|income)(?:\s+from\s+(?:operations|contracts"
                     r"(?:\s+with\s+customers)?))?(?:\s*\(net\))?$", re.I)
_NOTE_SUFFIX = re.compile(r"\s*\((?:note|schedule)\s*[\w.]+\)\s*$", re.I)
_ENUM = re.compile(r"^\s*(?:\(?[a-z]{1,4}\)|\(?\d{1,2}\)|[a-z]{1,4}\.|[-–•*])\s+", re.I)


def clean(label: str) -> str:
    """'(a) Sale of products (Note 21)' -> 'Sale of products'."""
    t = _NOTE_SUFFIX.sub("", label or "").strip()
    for _ in range(2):
        t = _ENUM.sub("", t).strip()
    return t.strip(" :*-–").strip() or (label or "").strip()


def is_generic(label: str) -> bool:
    return bool(GENERIC.match(clean(label)))


def stream_key(label: str) -> str:
    """Identity of a revenue stream across years and files: generic totals ("Turnover", "Revenue from
    operations") are one stream; revenue/income/sales/turnover count as the same word."""
    c = clean(label)
    if is_generic(c):
        return "__generic__"
    n = mapper.normalise_label(c) or c.lower()
    return re.sub(r"\b(?:revenues?|income|sales|turnover)\b", "rev", n)


def _period_order(periods) -> list[str]:
    def key(p):
        pp = parse_period(p)
        fy = pp.fy if pp else 0
        return (0 if p.endswith("A") else 1, -fy if p.endswith("A") else fy)
    return sorted(periods, key=key)


@dataclass
class SegmentPlan:
    labels: dict[str, str] = field(default_factory=dict)                       # segment id -> stream name
    values_by_segment: dict[str, dict[str, list]] = field(default_factory=dict)  # segment id -> period -> entries
    notes: list[str] = field(default_factory=list)


def assign(chosen: dict[str, list], explicit: dict[str, list[str]] | None = None) -> SegmentPlan:
    """chosen: period -> entries mapped to Revenue Segment 1, where entry[3] has a .label.
    explicit: segment id -> labels of lines the analyst mapped to that segment directly."""
    plan = SegmentPlan()
    explicit = explicit or {}
    for sid, labs in explicit.items():
        if labs:
            plan.labels[sid] = clean(Counter(labs).most_common(1)[0][0])
    slots = [AUTO_ID] + [sid for sid in SEGMENT_IDS[1:] if not explicit.get(sid)]
    if not chosen:
        return plan

    periods = _period_order(chosen)
    detailed = any(len({stream_key(e[3].label) for e in chosen[p]}) > 1 for p in periods)
    total_only = [p for p in periods if detailed and len(chosen[p]) == 1 and is_generic(chosen[p][0][3].label)]

    order: list[str] = []
    seen_labels: dict[str, Counter] = {}
    for p in periods:
        if p in total_only:
            continue
        for e in chosen[p]:
            k = stream_key(e[3].label)
            if k not in seen_labels:
                order.append(k)
                seen_labels[k] = Counter()
            seen_labels[k][clean(e[3].label)] += 1
    # the wording used in most years (a plan's bare "Revenue" doesn't replace the accounts' own name)
    names = {k: max(c.items(), key=lambda kv: (kv[1], len(kv[0])))[0] for k, c in seen_labels.items()}

    if len(order) <= len(slots):
        slot_of = {k: slots[i] for i, k in enumerate(order)}
        for k, sid in slot_of.items():
            plan.labels[sid] = names[k]
    else:
        own, rest = order[:len(slots) - 1], order[len(slots) - 1:]
        slot_of = {k: slots[i] for i, k in enumerate(own)}
        for k in rest:
            slot_of[k] = slots[-1]
        for k in own:
            plan.labels[slot_of[k]] = names[k]
        plan.labels[slots[-1]] = _shorten("Other: " + "; ".join(names[k] for k in rest))
        plan.notes.append(f"{len(order)} revenue streams found but only {len(slots)} segment row(s) are free: "
                          f"{', '.join(names[k] for k in rest)} are combined on the last segment.")

    # a year with only the client's total goes on the row that carries that total in the other years, so a row
    # holds one stream in every year; only when no year shows the total on its own does it go on Segment 1
    total_row = slot_of.get("__generic__", AUTO_ID)
    for p in periods:
        for e in chosen[p]:
            if p in total_only:
                sid = total_row
            else:
                sid = slot_of[stream_key(e[3].label)]
            plan.values_by_segment.setdefault(sid, {}).setdefault(p, []).append(e)

    if plan.labels:
        plan.notes.append("Revenue rows named after the client's revenue streams: " + "; ".join(
            f"{sid.replace('revenue_from_operations', 'Segment 1').replace('revenue_segment_', 'Segment ')} = "
            f"{plan.labels[sid]}" for sid in SEGMENT_IDS if sid in plan.labels) + ".")
    if total_only:
        plan.notes.append(f"Revenue for {', '.join(total_only)} is only available as a total; it is shown on "
                          f"the {plan.labels.get(total_row, 'Revenue Segment 1')} row for those years.")
    return plan


def _shorten(text: str, n: int = 80) -> str:
    return text if len(text) <= n else text[:n - 1].rstrip(" ;,") + "…"
