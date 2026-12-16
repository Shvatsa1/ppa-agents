"""Assembly & Checks: the checks that cross sheets and agents, run last, in code only (no model call).

Each check reads the saved deal and says, in one line, what does not line up and on which sheet. Nothing here
stops a download or another agent: every finding is shown on its sheet for the analyst to look at.

  * years: full years of statements found in the files, carried into Master Data, and on the FSA sheets
  * statements up to the valuation date (or the nearest close after it)
  * each FSA year's balance sheet balances
  * projections follow the last actual year without a gap
  * a discount rate in the deal's currency: a US-built rate needs the inflation differential; a payment in
    another currency needs a rate for that currency
  * the inputs the model cannot run without: valuation date, tax rate
"""
from __future__ import annotations

import re
from datetime import date

from ppa.agents.base import Agent, AgentResult, RunContext
from ppa.intake import fsa
from ppa.state.models import DealState

BALANCE_TOL = 0.005          # a balance sheet within half a percent of its total balances (rounding)


def _fy(p: str) -> int | None:
    m = re.fullmatch(r"FY(\d{2})[AE]", p or "")
    return 2000 + int(m.group(1)) if m else None


class AssemblyAgent(Agent):
    name = "assembly"
    reads = ["consideration_fv", "consideration", "fair_value", "intangibles", "dcf", "wacc", "identification",
             "financials"]
    writes = ["assembly"]
    required: list[str] = []              # the checks run on whatever is there

    def run(self, state: DealState, ctx: RunContext) -> AgentResult:
        out: list[dict] = []

        def flag(cid: str, sheet: str, message: str) -> None:
            out.append({"id": cid, "sheet": sheet, "status": "warn", "message": message})

        fin = state.financials
        # ---- years
        found = sorted({y for rec in fin.statement_tables or [] if rec.get("kind") in ("pnl", "bs")
                        for p in rec.get("periods", []) if (y := _fy(p)) and p.endswith("A")})
        master = sorted({y for r in fin.master_rows or [] if r.get("role") == "input"
                         for p in (r.get("values") or {}) if (y := _fy(p)) and p.endswith("A")})
        on_fsa = sorted({y for p in fin.periods_actual or [] if (y := _fy(p))})
        if missing := [y for y in found if y not in master]:
            flag("years:master", "Master Data", f"FY{', FY'.join(str(y)[-2:] for y in missing)} found in the "
                 "statements but not in Master Data.")
        if missing := [y for y in master if y not in on_fsa]:
            flag("years:fsa", "FSA-PL", f"FY{', FY'.join(str(y)[-2:] for y in missing)} in Master Data but not "
                 "on the FSA sheets.")
        if found and len(found) < 3:
            flag("years:count", "FSA-PL", f"{len(found)} full year(s) of statements.")

        # ---- statements up to the valuation date
        from ppa.state.dates import effective_valuation_date
        vd_text, _ = effective_valuation_date(state)
        try:
            vd = date.fromisoformat(str(vd_text)[:10]) if vd_text else None
        except ValueError:
            vd = None
        if vd is None:
            flag("valuation_date", "Inputs_v2", "No valuation date.")
        else:
            month, day = (state.deal.fiscal_year_end or "03-31").split("-")
            dates = []
            for rec in fin.statement_tables or []:
                for p in rec.get("periods", []):
                    if (y := _fy(p)) and p.endswith("A"):
                        dates.append(date(y, int(month), int(day)))
                    elif re.fullmatch(r"I:\d{4}-\d{2}-\d{2}", p):
                        dates.append(date.fromisoformat(p[2:]))
            if dates and max(dates) < vd:
                flag("statements:valuation_date", "FSA -BS",
                     f"Statements end {max(dates).isoformat()}, before the valuation date {vd.isoformat()}.")

        # ---- the balance sheet balances, each FSA year
        for p in fin.periods_actual or []:
            vals = {fid: float(v.value) for fid, line in (fin.historicals or {}).items()
                    if (v := (line or {}).get(p)) is not None and v.value is not None}
            if not vals:
                continue
            sub = fsa.compute_subtotals(vals)
            a, b = sub.get("total_assets") or 0.0, sub.get("total_equity_and_liabilities") or 0.0
            if a and abs(a - b) > BALANCE_TOL * max(abs(a), abs(b)):
                flag(f"balance:{p}", "FSA -BS", f"FY{p[2:4]} balance sheet differs by {a - b:,.1f}.")

        # ---- projections follow the actuals
        act = [y for p in fin.periods_actual or [] if (y := _fy(p))]
        est = [y for p in fin.periods_estimate or [] if (y := _fy(p))]
        if act and est and min(est) != max(act) + 1:
            flag("projections:gap", "FSA-PL", f"Projections start FY{str(min(est))[-2:]}; actuals end "
                 f"FY{str(max(act))[-2:]}.")

        # ---- the projected balance sheet: GT's DCF takes capex from the change in projected fixed assets
        by_id = fsa.by_id()
        if est and not any(by_id.get(fid) is not None and by_id[fid].statement == "bs"
                           and any(v is not None and v.value for v in (line or {}).values())
                           for fid, line in (fin.projections or {}).items()):
            flag("projections:bs", "FSA -BS", "No projected balance sheet; capex and working capital in the DCF "
                 "have nothing to use.")

        # ---- currency of the discount rate
        cur = (state.deal.currency or (state.deal.base_unit or "INR").split("_")[0]).upper()
        wacc = state.wacc or {}
        if cur != "USD" and wacc and not wacc.get("irp"):
            flag("currency:irp", "WACC_US", f"The discount rate is built in USD; the inflation differential to "
                 f"{cur} is missing.")
        for n, it in enumerate(state.consideration.items or []):
            unit = (it.amount.unit or "") if it.amount else ""
            other = unit.split("_")[0].upper() if unit else ""
            if other and other != cur:
                flag(f"currency:payment:{n}", "Consideration",
                     f"A payment in {other}: discount it at a {other} rate, not the {cur} rate.")

        # ---- inputs the model needs
        tax = (state.dcf or {}).get("tax_rate") or {}
        if isinstance(tax, dict) and tax.get("value") is None:
            flag("tax_rate", "Inputs_v2", "No tax rate.")

        return AgentResult(updates={"assembly": {**(state.assembly or {}), "checks": out}}, questions=[], notes=[])
