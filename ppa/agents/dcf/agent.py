"""DCF linking and IRR.

Tax rates, the opening loss and other adjustments are suggested until the consultant confirms them.
The IRR is solved on the assembled workbook's own formulas. Nothing here recomputes enterprise value.
"""
from __future__ import annotations

import re
from pathlib import Path

from ppa.agents.base import Agent, AgentResult
from ppa.agents.dcf import tax
from ppa.agents.dcf.schema import TaxFindings
from ppa.agents.dcf.workbook import model_writes
from ppa.config import flag
from ppa.intake import doc_text, units
from ppa.llm.provider import LLMRequest
from ppa.state.models import Question

PROMPT = Path(__file__).resolve().parent / "prompt.md"
_CONFIRM = "Use the projected exceptional items"
_NONE = "None"


class DcfAgent(Agent):
    name = "dcf"
    title = "DCF / BEV"
    phase = 2
    built = True
    reads = ["financials", "files", "deal.valuation_date", "deal.base_unit", "consideration",
             "consideration_fv", "comparables", "wacc"]
    writes = ["dcf"]
    required = ["financials"]

    def run(self, state, ctx) -> AgentResult:
        notes: list[str] = []
        questions: list[Question] = []
        checks: list[dict] = []
        from ppa.state.dates import effective_valuation_date
        valuation_text, provisional = effective_valuation_date(state)
        if provisional:
            notes.append(f"The valuation date {valuation_text} is provisional.")
        periods = tax.projection_periods(state.financials)
        _projection_checks(periods, questions, checks)

        findings, found_notes = _findings(state, ctx)
        notes.extend(found_notes)
        candidates = _rate_candidates(state, findings)
        tax_rate, tax_question = _resolve_tax(state, candidates)
        if tax_question is not None:
            questions.append(tax_question)
        _tax_range(tax_rate, questions, checks)

        opening, loss_question, loss_notes = _resolve_loss(state, findings)
        notes.extend(loss_notes)
        if loss_question is not None:
            questions.append(loss_question)

        adjustments, adj_question, adj_notes = _resolve_adjustments(state, periods)
        notes.extend(adj_notes)
        questions.extend(_projection_unit_questions(state, adjustments))
        if adj_question is not None:
            questions.append(adj_question)
        if flag("DCF_WRITE_ADJUSTMENT_LABELS", False) and any(
                row.get("status") in ("filled", "overridden") for row in adjustments):
            notes.append("Adjustment names stay as the template labels.")

        payload = {
            "tax_findings": _public_findings(findings),
            "tax_rate": tax_rate,
            "opening_tax_loss": opening,
            "adjustments": adjustments,
            "checks": checks,
        }
        irr, irr_questions, irr_notes, book = _irr(state, ctx, payload)
        payload["irr"] = irr
        questions.extend(irr_questions)
        notes.extend(irr_notes)
        payload["readback"] = _readback(book, _solved_rate(irr))
        payload["pending_links"], link_note = _pending_links(state, ctx, payload)
        if link_note:
            notes.append(link_note)
        _wara_check(payload["readback"], notes, checks)
        payload["checks"] = checks
        return AgentResult(updates={"dcf": payload}, questions=questions, notes=notes)


def _projection_checks(periods, questions, checks) -> None:
    if not periods:
        questions.append(_q(
            "dcf:projections", "financials.projections", True,
            "There are no projection years, so the discounted cash flow has nothing to use."))
        checks.append({"id": "dcf:projections", "status": "fail", "message": "No projections"})
        return
    if len(periods) < tax.DCF_PERIODS:
        listed = ", ".join(periods)
        questions.append(_q(
            "dcf:projection_years", "financials.projections", False,
            f"There are {len(periods)} projection years ({listed}). The discounted cash flow has "
            f"7 period columns, D to J. Column I is extrapolated from column H. Confirm that this is wanted."))
        checks.append({"id": "dcf:projection_years", "status": "warn",
                       "message": f"{len(periods)} projection years, fewer than 7"})


def _findings(state, ctx) -> tuple[dict, list[str]]:
    findings = {"rates": [], "losses": [], "exposures": []}
    notes: list[str] = []
    jobs = _jobs(state, ctx)
    if not jobs:
        return findings, notes
    if ctx.llm is None:
        notes.append("Tax reports were not read (no model client).")
        return findings, notes
    base = state.deal.base_unit or "INR_mn"
    for job in jobs:
        matched = tax.select_pages(job["pages"], limit=10_000)
        chosen = matched[:25]
        if not chosen:
            continue
        if len(matched) > 25:
            notes.append(f"{job['name']}: {len(matched) - 25} further tax pages were not sent.")
        try:
            result = ctx.llm.complete(LLMRequest(
                agent="dcf", purpose=f"tax findings · {job['name']}",
                user_content=_pack(chosen), schema=TaxFindings,
                cwd=ctx.llm_dir("dcf", _safe(job["name"])), role="mapping",
                system_prompt_file=PROMPT))
        except Exception as exc:
            notes.append(f"Tax pages in {job['name']} were not read ({type(exc).__name__}).")
            continue
        stated = job.get("stated_unit") or units.detect_unit([text for _, text in chosen[:8]])
        _absorb(findings, result.data, job, stated, base, notes)
    return findings, notes


def _jobs(state, ctx) -> list[dict]:
    jobs = []
    used = set()
    for rec in state.files:
        if "tax_report" not in rec.uses:
            continue
        path = ctx.inputs.path(rec.name)
        if not path.exists():
            continue
        try:
            pages = doc_text.pages_of(path, allow_ocr=False)
        except (OSError, ValueError):
            continue
        jobs.append({"name": rec.original_name or rec.name, "pages": pages, "stated_unit": None})
        used.add(rec.name)
    for table in state.financials.tables or []:
        if (table or {}).get("classification") != "notes":
            continue
        where = str(table.get("where") or "")
        if " › " not in where:
            continue
        file_name, sheet = where.split(" › ", 1)
        if file_name in used:
            continue
        path = ctx.inputs.path(file_name)
        if not path.exists():
            continue
        text = _sheet_text(path, sheet)
        if text:
            jobs.append({"name": f"{file_name} {sheet}", "pages": [(table.get("page") or 1, text)],
                         "stated_unit": table.get("unit")})
    return jobs


def _absorb(findings, data: TaxFindings, job, stated_unit, base_unit, notes) -> None:
    pages = job["pages"]
    unverified = 0
    for rate in data.rates:
        page = tax.verify_quote(rate.quote, pages)
        verified = page is not None
        unverified += not verified
        findings["rates"].append({
            "jurisdiction": rate.jurisdiction, "rate_text": rate.rate_text, "basis": rate.basis,
            "quote": rate.quote, "page": page if verified else rate.page, "file": job["name"],
            "verified": verified, "parsed_rate": tax.parse_rate(rate.rate_text) if verified else None,
            "confidence": "high" if verified else "low",
        })
    for loss in data.losses:
        page = tax.verify_quote(loss.quote, pages)
        verified = page is not None
        unverified += not verified
        amount, why = (None, "quote not in the document")
        as_of = None
        if verified:
            amount, why = tax.parse_loss_amount(
                f"{loss.amount_text}\n{loss.quote}", stated_unit, base_unit)
            as_of = tax.parse_as_of(loss.as_of_text) or tax.parse_as_of(loss.quote)
        findings["losses"].append({
            "jurisdiction": loss.jurisdiction, "kind": loss.kind, "amount_text": loss.amount_text,
            "as_of_text": loss.as_of_text, "expiry_text": loss.expiry_text, "quote": loss.quote,
            "page": page if verified else loss.page, "file": job["name"], "verified": verified,
            "amount": amount, "as_of": as_of, "parse_note": why, "confidence": "high" if verified else "low",
        })
    listed = 0
    for exp in data.exposures:
        page = tax.verify_quote(exp.quote, pages)
        verified = page is not None
        unverified += not verified
        findings["exposures"].append({
            "issue": exp.issue, "jurisdiction": exp.jurisdiction, "period": exp.period,
            "amount_text": exp.amount_text, "risk_grade_text": exp.risk_grade_text,
            "quote": exp.quote, "page": page if verified else exp.page, "file": job["name"],
            "verified": verified, "confidence": "high" if verified else "low",
        })
        if verified and listed < 8:
            notes.append(f"Tax exposure listed, not entered in the DCF: {exp.issue} {exp.amount_text}".strip())
            listed += 1
    if unverified:
        notes.append(f"{unverified} tax quote(s) in {job['name']} were not in the document and were not used.")


def _rate_candidates(state, findings) -> list[dict]:
    out = []
    seen = set()
    for row in findings["rates"]:
        if not row.get("verified") or row.get("parsed_rate") is None:
            continue
        key = (row.get("jurisdiction") or "", row.get("basis"), round(row["parsed_rate"], 6))
        if key in seen:
            continue
        seen.add(key)
        out.append({
            "rate": row["parsed_rate"], "kind": "stated",
            "option": f"{tax.pct_text(row['parsed_rate'])} — {row.get('jurisdiction') or 'unspecified'}, {row.get('basis')}",
            "reasoning": f"Stated in {row.get('file') or 'the tax report'} ({row.get('basis')}).",
            "sources": [_source(row)],
        })
    for row in tax.effective_rates(state.financials.historicals):
        out.append({
            "rate": row["rate"], "kind": "effective",
            "option": f"{tax.pct_text(row['rate'])} — effective, {row['period']}",
            "reasoning": row["reasoning"], "sources": row["sources"],
        })
    by_jurisdiction = {}
    for row in findings["rates"]:
        if row.get("verified") and row.get("parsed_rate") is not None and row.get("jurisdiction"):
            by_jurisdiction.setdefault(row["jurisdiction"], row["parsed_rate"])
    blended = tax.blend_rate(by_jurisdiction, state.wacc)
    if blended is not None:
        out.append({
            "rate": blended, "kind": "blend",
            "option": f"{tax.pct_text(blended)} — revenue-weighted blend (shown, not selected)",
            "reasoning": "Revenue-weighted blend of the stated rates, using the billing split. Shown, not selected.",
            "sources": [],
        })
    return out


def _resolve_tax(state, candidates):
    answer = _answered(state, "dcf:tax_rate")
    if answer is not None:
        for candidate in candidates:
            if answer.strip() == candidate["option"]:
                return _val(candidate["rate"], "overridden", "Confirmed by the consultant.",
                            candidate["sources"], set_by="user:analyst"), None
        parsed = tax.parse_rate(answer)
        if parsed is None:
            return _val(None, "needs_answer", "The answer did not contain a rate."), None
        return _val(parsed, "overridden", "Typed by the consultant.", set_by="user:analyst"), None
    picked = [c for c in candidates if c["kind"] != "blend"]
    if len(picked) == 1:
        one = picked[0]
        value = _val(one["rate"], "suggested", one["reasoning"], one["sources"])
    else:
        # no single stated rate: the average effective rate (tax expense / PBT) over the historical and projected
        # years is written. It is a variable input, confirmed with the others on screen; no question is raised.
        avg = _average_effective_rate(state)
        if avg is not None:
            return _val(avg, "filled", "Average of tax expense / PBT over the historical and projected years."), None
        value = _val(None, "suggested", "Pick a corporate tax rate. Nothing is written until you do.")
    question = _q(
        "dcf:tax_rate", "dcf.tax_rate", False,
        "Which corporate income tax rate should the model use? The sheet's note is: "
        "Effective tax rate as confirmed by the management. Pick one, or type a rate.",
        options=[c["option"] for c in candidates] or None)
    return value, question


def _average_effective_rate(state) -> float | None:
    """Mean of tax / PBT across every year with a positive PBT and a tax figure, historicals and projections."""
    from ppa.intake import fsa
    fin = state.financials
    rates = []
    for grid in (fin.historicals or {}, fin.projections or {}):
        periods = {p for line in grid.values() for p in (line or {})}
        for p in periods:
            vals = {fid: float(v.value) for fid, line in grid.items()
                    if (v := (line or {}).get(p)) is not None and v.value is not None}
            subs = fsa.compute_subtotals(vals)
            pbt, tx = vals.get("pbt", subs.get("pbt")), vals.get("total_tax", subs.get("total_tax"))
            has_tax = any(k in vals for k in ("current_tax", "deferred_tax_expense", "deferred_tax_credit", "total_tax"))
            if pbt and pbt > 0 and tx is not None and has_tax:
                rates.append(tx / pbt)
    rates = [r for r in rates if 0 <= r <= 0.6]
    return round(sum(rates) / len(rates), 4) if rates else None


def _tax_range(tax_rate, questions, checks) -> None:
    rate = tax.number_of(tax_rate)
    if rate is None or 0 <= rate <= 0.40:
        return
    questions.append(_q(
        "dcf:tax_range", "dcf.tax_rate", False,
        f"The tax rate {tax.pct_text(rate)} is outside 0% to 40%."))
    checks.append({"id": "dcf:tax_range", "status": "warn", "message": "Tax rate outside 0-40%"})


def _resolve_loss(state, findings):
    answer = _answered(state, "dcf:opening_tax_loss")
    from ppa.state.dates import effective_valuation_date
    valuation = tax.parse_valuation_date(effective_valuation_date(state)[0])
    chosen, reason = tax.choose_loss(findings["losses"], valuation)
    unit = state.deal.base_unit or "INR_mn"
    notes = []
    if chosen and chosen.get("parts", 1) > 1:
        notes.append("Loss balances of more than one kind on the same date were added. The sheet has one pool.")
    if answer is not None:
        amount = tax.loss_amount_from_answer(answer)
        if amount is None:
            return _val(None, "needs_answer", "The answer did not contain an amount."), None, notes
        return _val(amount, "overridden", "Confirmed by the consultant.", set_by="user:analyst"), None, notes
    if reason == "several":
        options = []
        for row in findings["losses"]:
            if row.get("verified") and row.get("amount") is not None:
                options.append(_loss_option(row))
        value = _val(None, "suggested", "Several jurisdictions have a loss. The sheet has one pool, so none is written yet.")
        question = _q(
            "dcf:opening_tax_loss", "dcf.opening_tax_loss", False,
            f"The template has one tax-loss pool. Which opening loss should it use, in {unit}? "
            "A loss is stored as a negative number. Pick one, or type an amount.",
            options=options or None)
        return value, question, notes
    if reason == "one" and chosen is not None:
        value = _val(chosen["amount"], "suggested", _loss_reason(chosen), [_source(chosen)])
        question = _q(
            "dcf:opening_tax_loss", "dcf.opening_tax_loss", False,
            f"Opening tax loss to use, in {unit}. A loss is stored as a negative number. "
            f"The papers support {chosen['amount']:g}. Type an amount, or accept this one.",
            options=[_loss_option(chosen), "Use 0"])
        return value, question, notes
    if reason == "after":
        value = _val(None, "suggested", "The only stated loss is after the valuation date.")
    else:
        value = _val(None, "suggested", "No opening tax loss was found in the papers.")
    question = _q(
        "dcf:opening_tax_loss", "dcf.opening_tax_loss", False,
        f"What opening tax loss should the model use, in {unit}? A loss is stored as a negative number. Type 0 if there is none.")
    return value, question, notes


def _projection_unit_questions(state, adjustments) -> list[Question]:
    """Drop a foreign-currency figure. A missing unit is kept and asked about."""
    guessed = False
    foreign = None
    where = "the projections"
    for row in adjustments:
        by = row.get("by_period") or {}
        drop = [period for period, val in by.items() if val.get("unit_basis") == "fx"]
        for period, val in by.items():
            if val.get("unit_basis") == "guess":
                guessed = True
            if val.get("foreign"):
                foreign = val["foreign"]
            for src in val.get("sources") or []:
                if src.get("file"):
                    where = src["file"]
        for period in drop:
            by.pop(period, None)
    out = []
    deal = state.deal.currency or "INR"
    if guessed:
        out.append(_q(
            "dcf:projection_unit", "financials.projections", False,
            f"What unit are the figures in {where} in? No unit caption was found."))
    if foreign:
        out.append(_q(
            "dcf:projection_fx", "financials.projections", False,
            f"This amount is in {foreign}. How many {deal} is 1 {foreign}?"))
    return out


def _resolve_adjustments(state, periods):
    answer = _answered(state, "dcf:adjustments")
    base = state.deal.base_unit or "INR_mn"
    exceptional = tax.exceptional_by_period(state.financials.projections, periods, base)
    rows = []
    if exceptional:
        rows.append({"row": tax.ADJUSTMENT_ROWS[0], "label": "Exceptional items",
                     "by_period": exceptional, "status": "suggested", "origin": "exceptional_items"})
    if answer is None:
        return rows, _adjustment_question(rows), []
    folded = answer.strip().casefold()
    if folded in ("none", "no", "no adjustments") or answer.strip() == _NONE:
        for row in rows:
            row["status"] = "declined"
        return rows, None, []
    if answer.strip() == _CONFIRM and exceptional:
        rows[0]["status"] = "overridden"
        for val in rows[0]["by_period"].values():
            val["status"] = "overridden"
            val["set_by"] = "user:analyst"
        return rows, None, []
    parsed = tax.parse_adjustment_text(answer, periods)
    if parsed == "none":
        for row in rows:
            row["status"] = "declined"
        return rows, None, []
    if isinstance(parsed, dict):
        parsed["row"] = tax.ADJUSTMENT_ROWS[0]
        parsed["status"] = "overridden"
        parsed["origin"] = "consultant"
        missing = [period for period, val in parsed["by_period"].items() if not val.get("column")]
        notes = [f"No DCF column for {', '.join(missing)}."] if missing else []
        return [parsed], None, notes
    return rows, None, ["The adjustment answer was not used. Nothing was written."]


def _adjustment_question(rows) -> Question:
    if rows:
        bits = []
        for period, val in rows[0]["by_period"].items():
            bits.append(f"{period} {val['value']:g}")
        detail = ", ".join(bits)
        text = (f"These amounts would reduce EBIT if you confirm them: {detail}. "
                "Pick one, type amounts such as 'ESOP cost 12 in FY27, 10 in FY28', or say none.")
        options = [_CONFIRM, _NONE]
    else:
        text = ("Name any adjustment that should reduce EBIT, for example "
                "'ESOP cost 12 in FY27, 10 in FY28'. Answer none if there is nothing.")
        options = [_NONE]
    return _q("dcf:adjustments", "dcf.adjustments", False, text, options=options)


def _irr(state, ctx, payload):
    locked = _locked_irr(state.dcf.get("irr") if isinstance(state.dcf, dict) else None)
    try:
        book = _prepare_workbook(state, ctx, payload)
    except Exception as exc:
        pending = _irr_payload_pending([f"the model could not be assembled ({type(exc).__name__})"])
        return pending, [], [f"The model could not be assembled ({type(exc).__name__})."], None
    if locked is not None:
        if "Inputs_v2" in book.sheetnames:
            book["Inputs_v2"]["C118"].value = locked
        return state.dcf.get("irr"), [], ["The IRR already in the model was kept."], book
    from ppa.excel.solve import solve_irr
    save = ctx.outputs.path("model.xlsx") if (ctx.options or {}).get("assembled_wb") is None else (ctx.options or {}).get("goal_seek_path")
    try:
        solved = solve_irr(book, save_path=save)
    except Exception as exc:
        from ppa.excel.solve import SolveResult
        solved = SolveResult(notes=[type(exc).__name__])
    questions = _irr_questions(solved)
    notes = []
    if solved.status != "solved":
        for line in solved.notes:
            if line not in ("blank inputs feed the equity value", "no sign change"):
                notes.append(line)
    if solved.status == "solved" and solved.value is not None and solved.growth is not None:
        if solved.value < solved.growth + 0.01 or solved.value > 0.60:
            questions.append(_range_question(solved))
    return _irr_payload(solved), questions, notes, book


def _irr_questions(solved) -> list[Question]:
    if solved.status == "solved":
        return []
    if solved.missing:
        shown = solved.missing[:30]
        extra = len(solved.missing) - len(shown)
        body = ", ".join(_owned(ref) for ref in shown)
        if extra:
            body += f", and {extra} more"
        return [_q("dcf:irr_missing", "dcf.irr", False,
                   f"The IRR was not solved. These inputs are still empty: {body}.")]
    if any("not a number above zero" in line for line in solved.notes):
        return [_q("dcf:irr_price", "dcf.irr", False,
                   "The IRR was not solved. Consideration paid (DCF!C73) is not a number above zero.")]
    if any("is not a number" in line for line in solved.notes):
        return [_q("dcf:irr_growth", "dcf.irr", False,
                   "The IRR was not solved. Long-term growth (DCF!C51) is not a number.")]
    if "no sign change" in solved.notes and solved.f_low is not None and solved.f_high is not None:
        side = "above" if solved.f_low > 0 and solved.f_high > 0 else "below"
        return [_q(
            "dcf:irr_sign", "dcf.irr", False,
            f"The IRR was not solved. f({_pct(solved.low)}) = {_num(solved.f_low)} and "
            f"f({_pct(solved.high)}) = {_num(solved.f_high)}. "
            f"The price is {side} any value the plan supports.")]
    return []


def _range_question(solved) -> Question:
    if solved.value < solved.growth + 0.01:
        text = (f"The solved IRR is {tax.pct_text(solved.value)}, which is below long-term growth "
                f"plus 1% ({tax.pct_text(solved.growth + 0.01)}).")
    else:
        text = f"The solved IRR is {tax.pct_text(solved.value)}, which is above 60%."
    return _q("dcf:irr_range", "dcf.irr", False, text)


def _irr_payload(solved) -> dict:
    if solved.status == "solved" and solved.value is not None:
        value = _val(solved.value, "filled", "solved so that DCF!L73 = 0", sources=[
            {"file": "model.xlsx", "sheet": "DCF", "cell": "L73"},
            {"file": "model.xlsx", "sheet": "Inputs_v2", "cell": "C118"},
        ])
    else:
        value = _val(None, "pending", "; ".join(solved.notes) or "The IRR was not solved.")
    return {
        "value": value, "status": solved.status, "method": solved.method,
        "iterations": solved.iterations, "residual": solved.residual, "notes": list(solved.notes),
        "f_low": solved.f_low, "f_high": solved.f_high, "low": solved.low, "high": solved.high,
    }


def _irr_payload_pending(notes: list[str]) -> dict:
    from ppa.excel.solve import SolveResult
    return _irr_payload(SolveResult(notes=notes))


def _prepare_workbook(state, ctx, payload):
    preview = state.model_copy(deep=True)
    preview.dcf = payload
    given = (ctx.options or {}).get("assembled_wb")
    if given is not None:
        book = given
    else:
        book = _open_assembled(preview, ctx)
    for write in model_writes(preview):
        if (write.sheet, write.cell) == ("Inputs_v2", "C118"):
            continue
        if write.sheet in book.sheetnames:
            book[write.sheet][write.cell].value = write.value
    return book


def _open_assembled(state, ctx):
    """Spec 01 builds the model in memory. This agent does not save it."""
    from ppa.excel.model import assemble
    return assemble(state, ctx.upload_dir)


def _readback(book, solved_rate):
    if book is None:
        return {}
    from ppa.excel.calc import Calc, Unsupported, XlError
    from openpyxl.utils import coordinate_to_tuple
    calc = Calc(book)
    cells = (("c61", "DCF", "C61"), ("c62", "DCF", "C62"), ("c63", "DCF", "C63"),
             ("c70", "DCF", "C70"), ("c74", "DCF", "C74"),
             ("wacc", "WACC_US", "C29"), ("wara", "WARA", "F20"))
    out = {}
    for key, sheet, cell in cells:
        out[key] = None
        if sheet not in book.sheetnames:
            continue
        row, col = coordinate_to_tuple(cell)
        try:
            value = calc.value(sheet, row, col)
        except (Unsupported, XlError):
            continue
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            out[key] = float(value)
    irr = out.get("c74")
    if irr is None:
        irr = solved_rate
        out["c74"] = solved_rate
    wacc, wara = out.get("wacc"), out.get("wara")
    out["irr_minus_wacc"] = None if irr is None or wacc is None else irr - wacc
    out["wara_minus_irr"] = None if wara is None or irr is None else wara - irr
    return out


def _pending_links(state, ctx, payload):
    options = ctx.options or {}
    if options.get("assembled_wb") is not None or options.get("scan_pending_links") is False:
        return [], ""
    from openpyxl import load_workbook
    from ppa.excel.attrition_cr import model_template
    from ppa.excel.contributions import pending_inputs
    from ppa.excel.links import group_pending, precedent_report
    from ppa.excel.model import agent_writes, header_writes
    preview = state.model_copy(deep=True)
    preview.dcf = payload
    template = load_workbook(model_template(state, ctx.upload_dir))
    try:
        written = {(w.sheet, w.cell) for w in header_writes(preview) + agent_writes(preview)
                   if w.status in ("filled", "overridden")}
        pending = pending_inputs(template, written)
        if "Summary" not in template.sheetnames:
            return [], ""
        found, truncated = precedent_report(template, "Summary", "E37")
        grouped = group_pending(pending, found)
    finally:
        template.close()
    note = "The list of empty links stops early; the formula chain is larger than the scan." if truncated else ""
    return grouped, note


def _wara_check(readback, notes, checks) -> None:
    gap = (readback or {}).get("wara_minus_irr")
    if gap is None or abs(gap) <= 0.01:
        return
    notes.append(f"WARA and the IRR differ by {abs(gap) * 100:.1f} percentage points.")
    checks.append({"id": "dcf:wara_gap", "status": "warn", "message": "abs(WARA − IRR) is above 1%."})


def _public_findings(findings) -> dict:
    out = {"rates": list(findings["rates"]), "losses": [], "exposures": list(findings["exposures"])}
    for row in findings["losses"]:
        copy = dict(row)
        as_of = copy.get("as_of")
        if hasattr(as_of, "isoformat"):
            copy["as_of"] = as_of.isoformat()
        out["losses"].append(copy)
    return out


def _answered(state, qid: str) -> str | None:
    for question in state.questions:
        if question.id == qid and question.answer:
            return question.answer
    return None


def _locked_irr(node) -> float | None:
    if not isinstance(node, dict):
        return None
    inner = node.get("value")
    if isinstance(inner, dict) and inner.get("status") == "overridden":
        return tax.number_of(inner)
    if node.get("status") == "overridden" and "method" not in node:
        return tax.number_of(node)
    return None


def _solved_rate(irr) -> float | None:
    if not isinstance(irr, dict) or irr.get("status") != "solved":
        return None
    return tax.number_of(irr.get("value"))


def _val(value, status, reasoning, sources=None, set_by="dcf") -> dict:
    return {
        "value": value, "status": status, "set_by": set_by, "reasoning": reasoning,
        "sources": sources or [], "confidence": "low" if status in ("pending", "needs_answer") else "medium",
    }


def _source(row: dict) -> dict:
    return {
        "file": row.get("file") or "",
        "page": row.get("page"),
        "quote": (row.get("quote") or "")[:200] or None,
    }


def _loss_option(row: dict) -> str:
    when = row.get("as_of_text") or ""
    if hasattr(row.get("as_of"), "isoformat"):
        when = row["as_of"].isoformat()
    bits = [f"Use {row['amount']:g}", row.get("jurisdiction") or "", row.get("kind") or "", when]
    return " — ".join(bit for bit in bits if bit)


def _loss_reason(row: dict) -> str:
    kind = row.get("kind") or "loss"
    where = row.get("file") or "the papers"
    return f"Opening {kind} from {where}, stored as a negative number."


def _owned(ref: str) -> str:
    sheet, _, cell = ref.partition("!")
    try:
        from ppa.agents.registry import agents_by_name
        from ppa.excel.ownership import owner as cell_owner
        code = cell_owner(sheet, cell)
        agent = agents_by_name().get(code) if code else None
        who = agent.title if agent else (code or "unassigned")
    except Exception:
        who = "unassigned"
    return f"{sheet}!{cell} ({who})"


def _q(qid, path, blocking, text, options=None) -> Question:
    return Question(id=qid, agent="dcf", field_path=path, text=text, blocking=blocking, options=options)


def _pack(pages) -> str:
    return "\n\n".join(f"[p.{number}]\n{(text or '')[:6000]}" for number, text in pages)


def _safe(name: str) -> str:
    return re.sub(r"[^A-Za-z0-9._-]+", "_", name)[:40] or "tax"


def _sheet_text(path: Path, sheet: str) -> str:
    from openpyxl import load_workbook
    try:
        book = load_workbook(path, read_only=True, data_only=True)
    except OSError:
        return ""
    try:
        if sheet not in book.sheetnames:
            return ""
        parts = []
        for row in book[sheet].iter_rows(max_row=200, max_col=12, values_only=True):
            cells = [str(cell) for cell in row if cell not in (None, "")]
            if cells:
                parts.append(" | ".join(cells))
        return "\n".join(parts)[:8000]
    finally:
        book.close()


def _pct(rate) -> str:
    if rate is None:
        return "?"
    return tax.pct_text(rate)


def _num(value) -> str:
    return f"{value:,.2f}"
