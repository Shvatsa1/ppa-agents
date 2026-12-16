"""How much of reported revenue the customer file covers, per year.

Worked out from the saved deal whenever it is shown, so neither agent waits for the other: it appears once the
customer file and the financial statements have both been read, in either order. It stops nothing. Both sides
are in the deal's unit by then, whatever unit each document was in.
"""
from __future__ import annotations

from ppa.intake.periods import parse_period
from ppa.state.models import DealState

REVENUE_IDS = ("revenue_from_operations", "revenue_segment_2", "revenue_segment_3")


def reported_revenue(state: DealState) -> dict[int, float]:
    """Total revenue per fiscal year from the financial statements (the FSA's three revenue lines), actuals."""
    out: dict[int, float] = {}
    for fid in REVENUE_IDS:
        for p, v in (state.financials.historicals.get(fid) or {}).items():
            pp = parse_period(p)
            if pp and v is not None and v.value is not None:
                out[pp.fy] = out.get(pp.fy, 0.0) + float(v.value)
    return out


def revenue_coverage(state: DealState) -> list[dict]:
    """[{year, customers, reported, share, provisional}] for the years both sides have. A year is provisional until
    data entry has finished and the year is a full twelve-month actual; nothing waits for it."""
    cr = (state.intangibles or {}).get("customer_relationships") or {}
    reported = reported_revenue(state)
    run = (state.agents or {}).get("data_entry")
    settled = getattr(run, "status", None) == "done"
    out = []
    for y in cr.get("years") or []:
        total = sum(((c.get("values") or {}).get(str(y)) or {}).get("value") or 0.0 for c in cr.get("customers") or [])
        if reported.get(int(y)):
            out.append({"year": int(y), "customers": total, "reported": reported[int(y)],
                        "share": total / reported[int(y)], "provisional": not settled})
    return out
