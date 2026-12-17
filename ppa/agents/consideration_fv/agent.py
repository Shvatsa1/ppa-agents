"""Consideration at fair value (spec 08).

Part A maps the SPA reader's components onto GT's consideration inputs and discounts
holdbacks and deferred payments. Part B structures the earn-out and values it by
Monte Carlo. The class is built; the registry still lists the agent as planned until
integration adds it (the wave-2 branch does not edit the registry).
"""
from __future__ import annotations

from datetime import date

from ppa.agents.base import Agent, AgentResult, RunContext
from ppa.agents.consideration_fv.model_read import read_assembled
from ppa.agents.consideration_fv.parsing import parse_date
from ppa.agents.consideration_fv.part_a import (
    AGENT, RATE_FORMAT, _cell, _val, answer, build_part_a, load_settings,
)
from ppa.agents.consideration_fv.part_b import build_part_b
from ppa.state.models import DealState, Question
from ppa.excel import cells as tc

# Consideration!H36 = H11:H16 + H24:H28 + H31:H34. H17 (working-capital true-up) is outside it.
_EARN_H = tuple(tc.cell(f"cfv.{n}_pv") for n in ("g1_y1", "deferred", "g1_y2", "g1_y3", "g1_catch_up",
                                                  "g2_y1", "g2_y2", "g2_y3", "g2_catch_up"))
_KD_CELLS = tuple(tc.cell(f"cfv.kd_tenor{i}") for i in (1, 2, 3))


class ConsiderationFvAgent(Agent):
    name = AGENT
    title = "Earn-out & Consideration FV"
    phase = 2
    built = True
    reads = ["consideration", "deal.valuation_date", "deal.base_unit", "deal.currency",
             "financials", "comparables", "wacc", "files"]
    writes = ["consideration_fv"]
    required = []

    def run(self, state: DealState, ctx: RunContext) -> AgentResult:
        from ppa.state.dates import effective_valuation_date
        date_text, provisional = effective_valuation_date(state)
        missing_date = date_text is None
        settings = load_settings()
        kd_rates = _answered_rates(state)
        part_a = build_part_a(state, kd_rates, _rf_rates(state), settings, ust_hint(date_text))
        model = read_assembled(state, ctx)
        # The payment discount uses the consultant's cost of debt once it has been answered.
        kd_for_sim = [row["value"] for row in part_a["acquirer_kd"]]
        part_b = build_part_b(state, ctx, settings, kd_for_sim, model)

        rows = list(part_a["rows"]) + list(part_b["rows"])
        for rate, cell in zip(part_a["acquirer_kd"], _KD_CELLS):
            if rate.get("value") is not None and rate.get("status") in ("filled", "overridden"):
                rows.append(_cell("acquirer_kd", "Inputs_v2", cell, rate, RATE_FORMAT))

        cells = {f"{r['sheet']}!{r['cell']}": r for r in rows}
        total = _h36(rows)
        base = state.deal.base_unit or "INR_mn"
        compared = _compare_h36(total, model.get("h36"))
        total_val = _val(
            round(total, 6), status="filled", set_by=self.name, unit=base,
            reasoning=_total_reasoning(compared), confidence="high")
        # Keyed by sheet and cell. A list of rows has no id after a reload, so an
        # overridden row would be appended again on every re-run. The status that
        # the merge locks lives on the nested value, not on the row.
        payload = {
            "cells": cells,
            "mapping": cells,
            "fixed_payment_rate": part_a["fixed_payment_rate"],
            "acquirer_kd": part_a["acquirer_kd"],
            "tranches": [_public_tranche(t) for t in part_b["tranches"]],
            "simulation": part_b["simulation"],
            "total_fair_value": total_val,
            # specs.py names this `total`. Same figure, so a reader of either key sees it.
            "total": total_val,
            "checks": [compared],
        }
        questions = part_a["questions"] + part_b["questions"]
        notes = part_a["notes"] + part_b["notes"]
        if missing_date:
            notes.append("Valuation date is missing; date-dependent discounts remain open.")
            if not any(q.field_path == "deal.valuation_date" and not q.answer for q in state.questions):
                questions.append(Question(id="deal:valuation_date", agent=self.name,
                                          field_path="deal.valuation_date", blocking=True,
                                          text="A valuation date is needed to value consideration."))
        if provisional:
            notes.append(f"The valuation date {date_text} is provisional.")
        if compared["status"] == "fail":
            notes.append(compared["message"])
        return AgentResult(updates={"consideration_fv": payload}, questions=questions, notes=notes)


def _answered_rates(state) -> list[float | None]:
    """Passed in so Part A can discount before it re-reads the same answer. Never a guess."""
    return [None, None, None]


def _rf_rates(state) -> list[float | None]:
    text = answer(state, f"{AGENT}:rf_rates")
    if not text:
        return [None, None, None]
    from ppa.agents.consideration_fv.parsing import parse_rate_trio
    parsed = parse_rate_trio(text)
    return parsed if parsed else [None, None, None]


def ust_hint(valuation_iso: str | None) -> str:
    when = parse_date(valuation_iso)
    if when is None:
        return ""
    try:
        from ppa.market.pack import rate_series
    except ImportError:
        return ""
    bits = []
    for label, series in (("1-year", "DGS1"), ("2-year", "DGS2"), ("3-year", "DGS3")):
        try:
            value = _yield_on(rate_series(series), when)
        except Exception:
            return ""
        if value is not None:
            bits.append(f"{label} {value:g}%")
    if not bits:
        return ""
    return "US Treasury yields on or before the valuation date: " + ", ".join(bits) + "."


def _yield_on(series, when: date) -> float | None:
    try:
        import pandas as pd
        cut = series[series.index <= pd.Timestamp(when)]
    except Exception:
        return None
    for value in reversed(list(getattr(cut, "tolist", lambda: [])())):
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            return float(value)
    return None


def _h36(rows: list[dict]) -> float:
    """Python equivalent of Consideration!H36 after this export.

    A holdback whose factor is not yet written is taken at the template's placeholder factor of 1,
    which is what H36 will do until the rate arrives. The working-capital true-up (C85 / H17) is omitted.
    """
    got = {(r["sheet"], r["cell"]): r["value"]["value"] for r in rows
           if (r.get("value") or {}).get("status") in ("filled", "overridden")
           and (r.get("value") or {}).get("value") is not None}

    def n(sheet, cell, default=None):
        return got.get((sheet, cell), default)

    total = float(n(*tc.ref("cfv.upfront")) or 0.0)
    for i in (1, 2):
        amt = n(*tc.ref(f"cfv.holdback{i}"))
        if amt is not None:
            total += float(amt) * float(n(*tc.ref(f"cfv.holdback{i}_factor"), 1.0))
    for name in ("cfv.other_closing1", "cfv.other_closing2"):
        amt = n(*tc.ref(name))
        if amt is not None:
            total += float(amt)
    for cell in _EARN_H:
        amt = n("Consideration", cell)
        if amt is not None:
            total += float(amt)
    return total


def _compare_h36(python_total: float, read_back) -> dict:
    if read_back is None:
        return {"id": "h36", "status": "not_calculated",
                "python": python_total, "read_back": None,
                "message": "Consideration!H36 has no calculated value to compare."}
    gap = abs(float(python_total) - float(read_back))
    ok = gap <= 0.01 or gap <= 1e-4 * max(1.0, abs(float(read_back)))
    return {"id": "h36", "status": "pass" if ok else "fail",
            "python": python_total, "read_back": float(read_back),
            "message": f"Python total {python_total:.4f} against Consideration!H36 {float(read_back):.4f}."}


def _total_reasoning(check: dict) -> str:
    base = ("Python equivalent of Consideration!H36: upfront, holdbacks at their present-value "
            "factors, other amounts paid at closing, deferred consideration and earn-out fair values. "
            "The working-capital true-up is not included.")
    if check["status"] == "pass":
        return base + " " + check["message"]
    if check["status"] == "fail":
        return base + " The read-back does not match. " + check["message"]
    return base + " The model has not been calculated, so H36 was not read back."


def _public_tranche(tranche: dict) -> dict:
    out = dict(tranche)
    for key in ("period_end", "payment_date"):
        if isinstance(out.get(key), date):
            out[key] = out[key].isoformat()
    return out
