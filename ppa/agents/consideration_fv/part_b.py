"""Part B: structure the earn-out, then value the tranches the template can hold (spec 08 B1–B5).

Targets, dates and caps are written only after the consultant confirms the payoff table.
Fair values are written only after that and after the revenue volatility is confirmed.
"""
from __future__ import annotations

import json
from datetime import date
from pathlib import Path

from ppa.agents.consideration_fv.parsing import (
    nearest_tenor, parse_date, parse_money, parse_one_rate, quotes_verified, years_between,
)
from ppa.agents.consideration_fv.part_a import (
    AGENT, AMOUNT_FORMAT, DATE_FORMAT, answer, _cell, _val,
)
from ppa.agents.consideration_fv.schema import PayoffTable
from ppa.excel.contributions import excel_serial
from ppa.intake import doc_text
from ppa.state.models import Question
from ppa.valuation.earnout_mc import simulate

PROMPT = Path(__file__).with_name("prompt.md")

# (date cell, fair-value cell) on Consideration.
_SLOTS = {
    (1, 1): ("D24", "H24"), (1, 2): ("D26", "H26"), (1, 3): ("D27", "H27"), (1, "catch_up"): ("D28", "H28"),
    (2, 1): ("D31", "H31"), (2, 2): ("D32", "H32"), (2, 3): ("D33", "H33"), (2, "catch_up"): ("D34", "H34"),
}
_TARGET = {("revenue", 1): "C128", ("revenue", 2): "C129", ("revenue", 3): "C130",
           ("ebitda", 1): "C131", ("ebitda", 2): "C132", ("ebitda", 3): "C133"}
_MAX = {1: "C134", 2: "C135"}
_END = {1: "F7", 2: "G7", 3: "H7"}


def build_part_b(state, ctx, settings: dict, kd_rates: list[float | None], model: dict) -> dict:
    questions: list[Question] = []
    notes: list[str] = []
    rows: list[dict] = []
    empty = {"rows": rows, "questions": questions, "notes": notes, "tranches": [],
             "simulation": None, "earnout_values": {}}
    if not _has_earnout(state):
        return empty

    corpus = _corpus(state, ctx)
    raw, failed = _structure(state, ctx, corpus, notes)
    if failed:
        questions.append(Question(
            id=f"{AGENT}:payoff_model", agent=AGENT, field_path="consideration.earn_out_terms",
            blocking=True,
            text="The earn-out exhibit could not be structured. The fair values are not written."))
        return _attach_fixed_cost({**empty, "questions": questions, "notes": notes}, state)
    if not raw:
        questions.append(Question(
            id=f"{AGENT}:payoff_model", agent=AGENT, field_path="consideration.earn_out_terms",
            blocking=True,
            text="No earn-out tranche was read from the exhibit. The fair values are not written."))
        return _attach_fixed_cost({**empty, "questions": questions, "notes": notes}, state)

    tranches = [_interpret(t, corpus, state) for t in raw]
    unit_q = _unit_question(tranches)
    if unit_q is not None:
        questions.append(unit_q)
    _assign_years(tranches)
    _mark_extras(tranches)
    questions.append(_table_question(tranches))
    for t in tranches:
        if t["rule"] == "other" or not t["parsable"]:
            questions.append(Question(
                id=f"{AGENT}:tranche:{t['tranche_id']}", agent=AGENT,
                field_path="consideration_fv.tranches", blocking=False,
                text=f"Tranche {t['tranche_id']} is not valued: {t['why']}."))

    confirmed = _confirmed(state, f"{AGENT}:payoff_table")
    if not confirmed:
        for t in tranches:
            t["status"] = "suggested"
        notes.append("Earn-out cells wait until the payoff table is confirmed.")
        return _attach_fixed_cost(
            {**empty, "rows": rows, "questions": questions, "notes": notes, "tranches": tranches}, state)

    for t in tranches:
        t["status"] = "filled" if t["parsable"] and t["rule"] != "other" else "needs_answer"
        t["set_by"] = "user:analyst"
    rows.extend(_b2_rows(tranches, state, questions, notes))

    vol = parse_one_rate(answer(state, f"{AGENT}:volatility") or "")
    if vol is None:
        questions.append(_volatility_question(state))
        notes.append("Earn-out fair values wait until the revenue volatility is confirmed.")
        return _attach_fixed_cost(
            {**empty, "rows": rows, "questions": questions, "notes": notes, "tranches": tranches}, state)

    sim, earnout_values, sim_notes = _value(tranches, state, settings, kd_rates, model, vol, questions, notes)
    notes.extend(sim_notes)
    rows.extend(_fv_rows(earnout_values, tranches))
    return _attach_fixed_cost(
        {"rows": rows, "questions": questions, "notes": notes, "tranches": tranches,
         "simulation": sim, "earnout_values": earnout_values}, state)


def _attach_fixed_cost(payload: dict, state) -> dict:
    rows, questions = _fixed_cost(state)
    payload["rows"] = rows + list(payload.get("rows") or [])
    payload["questions"] = questions + list(payload.get("questions") or [])
    return payload


def _fixed_cost(state) -> tuple[list[dict], list[Question]]:
    from ppa.agents.consideration_fv.volatility import fixed_cost_share
    ans = answer(state, f"{AGENT}:fixed_cost")
    rate = parse_one_rate(ans) if ans else None
    if rate is not None:
        return [_cell(
            "fixed_cost", "Inputs_v2", "C125",
            _val(rate, status="overridden", set_by="user:analyst", unit="decimal",
                 reasoning=f"Fixed cost as a share of revenue, from the answer: {ans}."),
            "0.00%")], []
    share, period = fixed_cost_share(state.financials)
    hint = ""
    if share is not None:
        hint = (f" Employee and rent costs were {share:.2%} of revenue in {period}, an indication only.")
    return [], [Question(
        id=f"{AGENT}:fixed_cost", agent=AGENT, field_path="consideration_fv.simulation",
        blocking=False,
        text="Fixed cost as a share of revenue (0.40 is 40%)." + hint)]


def _has_earnout(state) -> bool:
    if state.consideration.earn_out_terms:
        return True
    return any(getattr(i, "type", None) == "contingent_earnout" or
               (isinstance(i, dict) and i.get("type") == "contingent_earnout")
               for i in state.consideration.items)


def _confirmed(state, qid: str) -> bool:
    text = answer(state, qid)
    return bool(text) and text.strip().lower() not in ("no", "exclude", "reject")


def _corpus(state, ctx) -> str:
    parts: list[str] = []
    upload = Path(getattr(ctx, "upload_dir", "") or "")
    wanted: set[int] = set()
    names: list[str] = []
    if state.consideration.source_file:
        names.append(state.consideration.source_file)
    for term in state.consideration.earn_out_terms or []:
        if not isinstance(term, dict):
            continue
        src = term.get("source") or {}
        if src.get("file"):
            names.append(src["file"])
        if src.get("page"):
            wanted.add(int(src["page"]))
        for value in term.values():
            if isinstance(value, str):
                parts.append(value)
    for name in dict.fromkeys(names):
        path = _find_upload(upload, name)
        if path is None:
            continue
        try:
            pages = doc_text.pages_of(path, allow_ocr=False)
        except Exception:
            continue
        if wanted:
            pages = [(n, t) for n, t in pages if n in wanted or (n - 1) in wanted or (n + 1) in wanted]
        parts.append("\n".join(t for _, t in pages))
    return "\n".join(parts)[:20000]


def _find_upload(upload: Path, name: str) -> Path | None:
    if not upload or not upload.is_dir():
        return None
    direct = upload / name
    if direct.is_file():
        return direct
    for path in upload.rglob(name):
        if path.is_file():
            return path
    return None


def _structure(state, ctx, corpus: str, notes: list[str]):
    llm = getattr(ctx, "llm", None)
    if llm is None:
        notes.append("No model is configured, so the earn-out was not structured.")
        return [], True
    from ppa.llm.provider import LLMError, LLMRequest
    terms = json.dumps(state.consideration.earn_out_terms or [], default=str)[:8000]
    user = ("Earn-out terms already extracted:\n" + terms + "\n\nExhibit text:\n" + (corpus or "(none)"))
    try:
        res = llm.complete(LLMRequest(
            agent=AGENT, purpose="structure earn-out payoff", role="judgement",
            system_prompt_file=PROMPT, user_content=user, schema=PayoffTable,
            cwd=ctx.llm_dir(AGENT, "payoff")))
    except LLMError as exc:
        notes.append(f"Payoff structuring failed: {exc}")
        return [], True
    data = res.data if isinstance(res.data, PayoffTable) else PayoffTable.model_validate(res.data)
    return list(data.tranches), False


def _interpret(raw, corpus: str, state) -> dict:
    base = state.deal.base_unit or "INR_mn"
    currency = state.deal.currency or "INR"
    stated = None
    cur = state.consideration.currency
    if cur is not None:
        stated = cur.value if hasattr(cur, "value") else cur.get("value")
    quotes = [q.model_dump() for q in raw.quotes]
    ok = quotes_verified(quotes, corpus)
    money = {
        "target": parse_money(raw.target_text, currency, base, stated),
        "threshold": parse_money(raw.threshold_text, currency, base, stated) if raw.threshold_text else None,
        "maximum": parse_money(raw.max_amount_text, currency, base, stated),
    }
    period_end = parse_date(raw.period_end_text)
    payment = parse_date(raw.payment_date_text)
    why = []
    if raw.payout_rule == "other":
        why.append("the payout rule is not one the simulation can run")
    if not money["maximum"]["ok"] or money["maximum"]["fx"] or money["maximum"]["value"] is None:
        why.append("the maximum could not be read in the deal currency")
    if payment is None:
        why.append("the payment date could not be read")
    needs_metric = raw.metric != "none" and raw.payout_rule not in ("fixed", "other")
    if needs_metric and (not money["target"]["ok"] or money["target"]["fx"] or money["target"]["value"] is None):
        why.append("the target could not be read in the deal currency")
    if raw.kind != "catch_up" and needs_metric and period_end is None:
        why.append("the period end could not be read")
    if not ok:
        why.append("a quote was not found in the exhibit")
    threshold = money["threshold"]["value"] if money["threshold"] and money["threshold"]["ok"] and not money["threshold"]["fx"] else None
    return {
        "tranche_id": raw.tranche_id or "tranche",
        "seller_group": int(raw.seller_group),
        "kind": raw.kind,
        "metric": raw.metric,
        "rule": raw.payout_rule,
        "target": money["target"]["value"] if money["target"]["ok"] and not money["target"]["fx"] else None,
        "threshold": threshold,
        "maximum": money["maximum"]["value"] if money["maximum"]["ok"] and not money["maximum"]["fx"] else None,
        "period_end": period_end,
        "payment_date": payment,
        "quotes": quotes,
        "quotes_ok": ok,
        "parsable": not why or why == ["a quote was not found in the exhibit"],
        "why": "; ".join(why) if why else "",
        "target_text": raw.target_text,
        "threshold_text": raw.threshold_text,
        "max_amount_text": raw.max_amount_text,
        "payout_rule_text": raw.payout_rule_text,
        "confidence": "high" if ok else "low",
        "bare": any(item.get("bare") for item in money.values() if isinstance(item, dict)),
    }


def _unit_question(tranches: list[dict]) -> Question | None:
    """A bare number was scaled as major units. The cell is filled; the question stays open."""
    if not any(t.get("bare") for t in tranches):
        return None
    where = "the earn-out exhibit"
    for tranche in tranches:
        for quote in tranche.get("quotes") or []:
            name = quote.get("file") if isinstance(quote, dict) else None
            if name:
                where = name
                break
    return Question(
        id=f"{AGENT}:unit", agent=AGENT, field_path="consideration_fv.tranches", blocking=False,
        text=f"What unit are the figures in {where} in? No unit caption was found.")


def _assign_years(tranches: list[dict]) -> None:
    ends = sorted({t["period_end"] for t in tranches if t.get("period_end") and t["kind"] != "catch_up"})
    year_of = {d: i + 1 for i, d in enumerate(ends)}
    for t in tranches:
        t["year"] = None if t["kind"] == "catch_up" else year_of.get(t.get("period_end"))


def _mark_extras(tranches: list[dict]) -> None:
    seen = set()
    for t in tranches:
        slot = "catch_up" if t["kind"] == "catch_up" else t.get("year")
        fits = t["seller_group"] in (1, 2) and (slot == "catch_up" or slot in (1, 2, 3))
        key = (t["seller_group"], slot, t["metric"])
        t["extra"] = (not fits) or key in seen
        if fits:
            seen.add(key)


def _table_question(tranches: list[dict]) -> Question:
    lines = []
    for t in tranches:
        lines.append(
            f"{t['tranche_id']}: group {t['seller_group']}, {t['kind']}, {t['metric']}, "
            f"period end {t['period_end'] or 'unread'}, payment {t['payment_date'] or 'unread'}, "
            f"target {t['target'] if t['target'] is not None else 'unread'}, "
            f"threshold {t['threshold'] if t['threshold'] is not None else 'none'}, "
            f"maximum {t['maximum'] if t['maximum'] is not None else 'unread'}, rule {t['rule']}"
            + ("" if t["quotes_ok"] else ", quote not in the exhibit")
            + ("" if not t["extra"] else ", no free row in the template")
        )
    return Question(
        id=f"{AGENT}:payoff_table", agent=AGENT, field_path="consideration_fv.tranches",
        blocking=True,
        text="Confirm this earn-out payoff table before any earn-out cell is written. " + " | ".join(lines),
        options=["Confirm"])


def _b2_rows(tranches, state, questions, notes) -> list[dict]:
    """Targets, caps, period ends and payment dates. One cell, so disagreeing tranches are asked, not averaged."""
    rows = []
    base = state.deal.base_unit or "INR_mn"
    usable = [t for t in tranches if not t["extra"] and t["parsable"] and t["rule"] != "other"]
    fold = (answer(state, f"{AGENT}:extra_tranches") or "").strip().lower()
    extras = [t for t in tranches if t["extra"]]
    if extras and fold != "sum":
        questions.append(Question(
            id=f"{AGENT}:extra_tranches", agent=AGENT, field_path="consideration_fv.tranches",
            blocking=True,
            text="More tranches than the template holds (" + ", ".join(t["tranche_id"] for t in extras)
                 + "). Reply 'sum' to add them into the nearest year, or 'exclude' to leave them out."))
    elif extras and fold == "sum":
        for t in extras:
            t["seller_group"] = t["seller_group"] if t["seller_group"] in (1, 2) else 1
            t["year"] = 3 if t["kind"] != "catch_up" else None
            t["extra"] = False
            if t["parsable"] and t["rule"] != "other":
                usable.append(t)
        notes.append("Extra tranches are summed into year 3 of their seller group.")

    def _one(values, sheet, cell, unit, what):
        clean = [v for v in values if v is not None]
        if not clean:
            return
        if any(v != clean[0] for v in clean):
            questions.append(Question(
                id=f"{AGENT}:conflict:{sheet}:{cell}", agent=AGENT, field_path="consideration_fv.tranches",
                blocking=False,
                text=f"{what} disagrees across tranches ({clean}). The cell is left blank."))
            return
        rows.append(_cell(
            what, sheet, cell,
            _val(clean[0], status="filled", set_by="user:analyst", unit=unit,
                 reasoning=f"Confirmed payoff table. {what}."),
            DATE_FORMAT if unit == "serial" else AMOUNT_FORMAT))

    for metric, year in _TARGET:
        _one([t["target"] for t in usable if t["metric"] == metric and t.get("year") == year],
             "Inputs_v2", _TARGET[(metric, year)], base, f"target {metric} year {year}")
    for group, cell in _MAX.items():
        caps = [t["maximum"] for t in usable if t["seller_group"] == group and t["kind"] != "catch_up"]
        _one(caps, "Inputs_v2", cell, base, f"maximum per year, seller group {group}")
    for year, cell in _END.items():
        ends = [excel_serial(t["period_end"]) for t in usable if t.get("year") == year and t.get("period_end")]
        _one(ends, "Operational Leverage", cell, "serial", f"earn-out year {year} period end")
    for (group, slot), (date_cell, _) in _SLOTS.items():
        dates = []
        for t in usable:
            key = "catch_up" if t["kind"] == "catch_up" else t.get("year")
            if t["seller_group"] == group and key == slot and t.get("payment_date"):
                dates.append(excel_serial(t["payment_date"]))
        _one(dates, "Consideration", date_cell, "serial", f"payment date group {group} {slot}")
    return rows


def _volatility_question(state) -> Question:
    from ppa.agents.consideration_fv.volatility import fixed_cost_share, peer_indications
    from ppa.state.dates import effective_valuation_date
    valuation = parse_date(effective_valuation_date(state)[0])
    ind = peer_indications(state, valuation)
    bits = []
    if ind["revenue_growth"] is not None:
        bits.append(f"median annualised volatility of peers' revenue growth {ind['revenue_growth']:.2%}")
    if ind["asset"] is not None:
        bits.append(f"median asset volatility {ind['asset']:.2%}")
    if ind["note"]:
        bits.append(ind["note"])
    share, period = fixed_cost_share(state.financials)
    if share is not None:
        bits.append(f"employee and rent costs were {share:.2%} of revenue in {period}, an indication only")
    shown = (" Indications, not a proposal: " + "; ".join(bits) + ".") if bits else ""
    return Question(
        id=f"{AGENT}:volatility", agent=AGENT, field_path="consideration_fv.simulation",
        blocking=True,
        text="Revenue volatility for the earn-out simulation, as a decimal (0.25 is 25%)." + shown)


def _value(tranches, state, settings, kd_rates, model, sigma_revenue, questions, notes):
    from ppa.state.dates import effective_valuation_date
    valuation = parse_date(effective_valuation_date(state)[0])
    if valuation is None:
        return None, {}, ["Earn-out not valued: valuation date is missing."]
    factor = _leverage_factor(model)
    sigma_ebitda = sigma_revenue * factor if factor is not None else None
    if sigma_ebitda is None and any(t["metric"] == "ebitda" and not t["extra"] for t in tranches):
        notes.append("EBITDA volatility needs the operating-leverage factor from the calculated model "
                     "(Operational Leverage H28 and H29). Those EBITDA tranches are not valued.")
    legs = []
    by_id = {}
    kd_source = model.get("kd") or []
    if not any(v is not None for v in kd_source):
        kd_source = list(kd_rates)
    usable = [t for t in tranches if not t["extra"] and t["parsable"] and t["rule"] != "other"
              and t.get("maximum") is not None and t.get("payment_date")]
    annual_caps = {}
    cum_target = {}
    cum_threshold = {}
    for t in usable:
        if t["kind"] == "catch_up":
            continue
        annual_caps.setdefault(t["seller_group"], 0.0)
        annual_caps[t["seller_group"]] += t["maximum"]
        if t.get("target") is not None:
            cum_target[t["seller_group"]] = cum_target.get(t["seller_group"], 0.0) + t["target"]
        if t.get("threshold") is not None:
            cum_threshold[t["seller_group"]] = cum_threshold.get(t["seller_group"], 0.0) + t["threshold"]
    for t in usable:
        if t["metric"] == "ebitda" and sigma_ebitda is None and t["rule"] != "fixed":
            continue
        years = years_between(valuation, t["payment_date"], settings["day_count"])
        kd, tenor = nearest_tenor(kd_source, years)
        rf, _ = nearest_tenor(model.get("rf") or [None, None, None], years)
        if kd is None:
            notes.append(f"{t['tranche_id']} not valued: no acquirer cost of debt for the payment.")
            continue
        leg = {
            "tranche_id": t["tranche_id"], "seller_group": t["seller_group"], "kind": t["kind"],
            "metric": t["metric"], "year": t.get("year"), "rule": t["rule"],
            "threshold": t.get("threshold"), "target": t.get("target"), "maximum": t["maximum"],
            "years_to_payment": years, "kd": kd, "rf_bound": rf,
            "annual_caps": annual_caps.get(t["seller_group"]),
            "cum_target": cum_target.get(t["seller_group"]),
            "cum_threshold": cum_threshold.get(t["seller_group"]),
        }
        t["tenor"] = tenor
        legs.append(leg)
        by_id[t["tranche_id"]] = t
    if not legs:
        return None, {}, notes
    ends = _year_ends(usable)
    t_mid = _midpoints(valuation, ends, settings["day_count"])
    forecast = _forecast(model, t_mid)
    sim = simulate(
        legs, forecast, t_mid,
        {"revenue": sigma_revenue, "ebitda": sigma_ebitda or 0.0},
        settings["rho"], settings["paths"], settings["seed"], settings["paths_retry"], settings["se_limit"])
    if sim.get("note"):
        notes.append(sim["note"])
    cap = state.consideration.contingent_max
    contractual = cap.value if cap is not None and hasattr(cap, "value") else (cap or {}).get("value") if isinstance(cap, dict) else None
    valued = {i: row for i, row in sim["results"].items() if row.get("valued") and row.get("fv") is not None}
    total_fv = sum(row["fv"] for row in valued.values())
    if contractual is not None and total_fv > float(contractual) + 1e-6:
        notes.append(f"Simulated earn-out {total_fv:.4f} exceeds the contractual maximum {contractual}. Not written.")
        for row in sim["results"].values():
            row["valued"] = False
            row["reason"] = "total exceeds the contractual maximum"
        valued = {}
    # A cell is written only when every tranche that maps to it was valued.
    by_cell: dict[str, list] = {}
    for tranche_id, tranche in by_id.items():
        cell = _fv_cell(tranche)
        if cell:
            by_cell.setdefault(cell, []).append(tranche_id)
    earnout_values = {}
    for cell, ids in by_cell.items():
        rows_ok = [sim["results"].get(i) or {} for i in ids]
        if rows_ok and all(r.get("valued") for r in rows_ok):
            earnout_values[cell] = sum(r["fv"] for r in rows_ok)
        elif ids:
            notes.append(f"Consideration!{cell} not written: a tranche mapped to it failed its check.")
    sim_out = {
        "paths": sim["paths"], "seed": sim["seed"], "retried": sim["retried"],
        "sigma_revenue": sigma_revenue, "sigma_ebitda": sigma_ebitda, "rho": settings["rho"],
        "rates_used": {"kd": list(kd_source), "rf": model.get("rf"), "k_revenue": model.get("k_revenue"),
                       "k_ebitda": model.get("k_ebitda"), "model": model.get("source")},
        "results": {i: {"fv": r.get("fv"), "se": r.get("se"), "valued": r.get("valued"),
                        "reason": r.get("reason")} for i, r in sim["results"].items()},
    }
    return sim_out, earnout_values, notes


def _leverage_factor(model: dict) -> float | None:
    fixed, ebitda = model.get("pv_fixed"), model.get("pv_ebitda")
    if fixed is None or ebitda in (None, 0):
        return None
    return 1.0 + float(fixed) / float(ebitda)


def _year_ends(tranches) -> list[date]:
    by_year: dict[int, date] = {}
    for t in tranches:
        if t.get("year") in (1, 2, 3) and t.get("period_end"):
            by_year.setdefault(t["year"], t["period_end"])
    if not by_year:
        return []
    last = max(by_year)
    # Fill gaps with the previous end plus 365 days only when a later year exists and an earlier one does not.
    # A missing year stays absent: its forecast column is unused.
    return [by_year[y] for y in range(1, last + 1) if y in by_year]


def _midpoints(valuation: date, ends: list[date], day_count: float) -> list[float]:
    if not ends:
        return [0.5]
    prev = valuation
    mids = []
    for end in ends:
        mids.append(0.5 * (years_between(valuation, prev, day_count) + years_between(valuation, end, day_count)))
        prev = end
    return mids


def _forecast(model: dict, t_mid: list[float]) -> dict:
    n = len(t_mid)

    def take(key_f, key_k):
        f = list(model.get(key_f) or [])
        k = list(model.get(key_k) or [])
        rf = list(model.get("rf") or [])
        return {
            "f": [(f[i] if i < len(f) else None) for i in range(n)],
            "k": [(k[i] if i < len(k) else None) for i in range(n)],
            "rf": [(rf[i] if i < len(rf) else None) for i in range(n)],
        }
    return {"revenue": take("revenue", "k_revenue"), "ebitda": take("ebitda", "k_ebitda")}


def _fv_cell(tranche: dict) -> str | None:
    slot = "catch_up" if tranche["kind"] == "catch_up" else tranche.get("year")
    pair = _SLOTS.get((tranche["seller_group"], slot))
    return pair[1] if pair else None


def _fv_rows(values: dict[str, float], tranches) -> list[dict]:
    rows = []
    base_unit = None
    for cell, fv in values.items():
        ids = [t["tranche_id"] for t in tranches if _fv_cell(t) == cell]
        rows.append(_cell(
            "earnout:" + "+".join(ids), "Consideration", cell,
            _val(round(fv, 6), status="filled", set_by=AGENT, unit=base_unit,
                 reasoning="Monte Carlo fair value of " + ", ".join(ids)
                           + ". Mean payoff discounted at the acquirer's cost of debt. "
                           "Checked against 0 and the maximum discounted at the risk-free rate."),
            AMOUNT_FORMAT))
    return rows
