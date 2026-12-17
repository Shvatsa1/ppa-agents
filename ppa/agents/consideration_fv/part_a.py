"""Part A: contractual consideration → GT's input cells (spec 08 A1–A4).

Numbers written here are either copied from the SPA reader's amounts or discounted with
`pv_factor`. The model is not asked for a figure.
"""
from __future__ import annotations

import re
from datetime import date, datetime

from ppa.agents.consideration_fv.parsing import (
    apply_fx, as_decimal, nearest_tenor, parse_date, parse_money, parse_price_answer,
    parse_rate_trio, pv_factor, years_between,
)
from ppa.excel.contributions import excel_serial
from ppa.intake import units
from ppa.state.models import Question, SourceRef
from ppa.excel import cells as tc

AGENT = "consideration_fv"

# Working-capital true-up is written only when the document says the figure is final.
_FINAL = re.compile(r"\b(final|actual|determined|agreed|closing statement)\b", re.I)
_ESTIMATE = re.compile(r"\b(estimate|estimated|expected|target|peg|normalised|normalized|indicative)\b", re.I)
_PAYABLE = re.compile(r"\bpayable\b", re.I)
_RECEIVABLE = re.compile(r"\breceivable\b", re.I)

HOLD_AMOUNT = (tc.ref("cfv.holdback1"), tc.ref("cfv.holdback2"))
HOLD_DATE = (tc.ref("cfv.holdback1_date"), tc.ref("cfv.holdback2_date"))
HOLD_FACTOR = (tc.ref("cfv.holdback1_factor"), tc.ref("cfv.holdback2_factor"))
OTHER_CLOSING = (tc.ref("cfv.other_closing1"), tc.ref("cfv.other_closing2"))
UPFRONT = tc.ref("cfv.upfront")
CLOSING_DATE = tc.ref("cfv.closing_date")

DATE_FORMAT = "dd-mmm-yyyy"
AMOUNT_FORMAT = "#,##0.00"
FACTOR_FORMAT = "0.0000"
RATE_FORMAT = "0.00%"


def load_settings() -> dict:
    from ppa.config import load_yaml
    data = load_yaml("consideration") or {}
    basis = data.get("fixed_payment_rate") or "acquirer_kd"
    if basis not in ("acquirer_kd", "rf"):
        basis = "acquirer_kd"
    return {
        "fixed_payment_rate": basis,
        "seed": int(data.get("seed") or 20261213),
        "paths": int(data.get("paths") or 100_000),
        "paths_retry": int(data.get("paths_retry") or 400_000),
        "se_limit": float(data["se_limit"]) if data.get("se_limit") is not None else 0.01,
        "rho": float(data["revenue_ebitda_correlation"]) if data.get("revenue_ebitda_correlation") is not None else 1.0,
        "day_count": float(data.get("day_count") or 365),
    }


def answer(state, qid: str) -> str | None:
    for q in state.questions:
        if q.id == qid and q.answer and str(q.answer).strip():
            return str(q.answer).strip()
    return None


def _g(obj, key, default=None):
    if obj is None:
        return default
    if isinstance(obj, dict):
        return obj.get(key, default)
    return getattr(obj, key, default)


def _sources(amount) -> list:
    raw = _g(amount, "sources", []) or []
    out = []
    for s in raw:
        if isinstance(s, dict):
            out.append(s)
        elif isinstance(s, SourceRef):
            out.append(s.model_dump())
        elif hasattr(s, "model_dump"):
            out.append(s.model_dump())
    return out


def _val(value, *, status: str, set_by: str, unit: str | None = None, reasoning: str | None = None,
         sources: list | None = None, confidence: str = "high") -> dict:
    return {
        "value": value, "unit": unit, "currency": None, "period": None,
        "sources": sources or [], "confidence": confidence, "status": status,
        "set_by": set_by, "reasoning": reasoning,
    }


def _cell(item_ref: str, sheet: str, cell: str, value: dict, number_format: str | None = None) -> dict:
    return {
        "item_ref": item_ref, "sheet": sheet, "cell": cell,
        "value": value, "number_format": number_format,
    }


def _low(amount) -> bool:
    status = _g(amount, "status", "pending")
    conf = _g(amount, "confidence", "medium")
    return conf == "low" or status in ("suggested", "pending", "needs_answer")


def _as_date(value) -> date | None:
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    if isinstance(value, str):
        return parse_date(value[:10]) or parse_date(value)
    return None


def _quote(sources: list) -> str:
    if not sources:
        return ""
    s = sources[0]
    clause = s.get("clause")
    quote = s.get("quote") or ""
    bits = []
    if clause:
        bits.append(f"clause {clause}")
    if s.get("page"):
        bits.append(f"p.{s['page']}")
    where = f" ({', '.join(bits)})" if bits else ""
    snippet = f' "{quote}"' if quote else ""
    return where + snippet


def _excluded(text: str | None) -> bool:
    return (text or "").strip().lower() in ("no", "exclude", "reject")


def build_part_a(state, kd_rates: list[float | None], rf_rates: list[float | None],
                 settings: dict, ust_hint: str = "") -> dict:
    """Return mapping rows, questions, notes, and the pieces of Consideration!H36 this part owns.

    `kd_rates` / `rf_rates` are decimals for tenors 1, 2 and 3. None where unknown.
    """
    questions: list[Question] = []
    notes: list[str] = []
    rows: list[dict] = []
    basis = settings["fixed_payment_rate"]
    day_count = settings["day_count"]
    base = state.deal.base_unit or "INR_mn"
    currency = state.deal.currency or "INR"
    from ppa.state.dates import effective_valuation_date
    valuation = _as_date(effective_valuation_date(state)[0])
    con = state.consideration
    items = list(con.items or [])

    # A3. Always ask. The yields, when the pack has them, are shown and never written as Kd.
    kd_answer = answer(state, f"{AGENT}:acquirer_kd")
    kd_from_answer = parse_rate_trio(kd_answer) if kd_answer else None
    if kd_from_answer:
        kd_rates = kd_from_answer
    elif kd_answer:
        questions.append(Question(
            id=f"{AGENT}:acquirer_kd_reread", agent=AGENT, field_path="consideration_fv.acquirer_kd",
            blocking=False,
            text="Acquirer pre-tax cost of debt: enter three rates, for tenors of 1, 2 and 3 years."))
    acquirer_kd = []
    for i in range(3):
        rate = kd_rates[i] if i < len(kd_rates) and kd_rates[i] is not None else None
        if rate is None:
            acquirer_kd.append(_val(None, status="needs_answer", set_by=AGENT, unit="decimal",
                                    reasoning="Acquirer pre-tax cost of debt is not estimated."))
        elif kd_from_answer:
            acquirer_kd.append(_val(
                rate, status="overridden", set_by="user:analyst", unit="decimal", confidence="high",
                reasoning=f"Consultant's pre-tax cost of debt for tenor {i + 1}: {kd_answer}"))
        else:
            acquirer_kd.append(_val(rate, status="filled", set_by=AGENT, unit="decimal",
                                    reasoning="Rate supplied with the run."))
    if not kd_from_answer:
        questions.append(_kd_question(ust_hint))

    # A4. No components at all: ask the price. Do not also walk an empty item list.
    if not items:
        priced = _price_from_answer(state, base)
        rows.extend(priced)
        questions.extend(_price_question_if_needed(state, base))
        if answer(state, f"{AGENT}:price_at_closing") and not any(
                (r["sheet"], r["cell"]) == CLOSING_DATE for r in priced):
            questions.append(Question(
                id=f"{AGENT}:price_date", agent=AGENT, field_path="consideration.closing_date",
                blocking=True,
                text="Closing date for the price paid at closing. Enter it as YYYY-MM-DD."))
        pieces = {}
        upfront = next((r for r in priced if (r["sheet"], r["cell"]) == UPFRONT), None)
        if upfront and upfront["value"]["value"] is not None:
            pieces["upfront"] = upfront["value"]["value"]
        return _pack(rows, questions, notes, acquirer_kd, basis, pieces)

    rate_book = rf_rates if basis == "rf" else kd_rates
    if basis == "rf" and not any(r is not None for r in rf_rates):
        given = parse_rate_trio(answer(state, f"{AGENT}:rf_rates") or "")
        if given:
            rate_book = given
            rf_rates = given
            notes.append("Holdback discount uses the risk-free rates from the answer; the pack had none.")
        else:
            questions.append(Question(
                id=f"{AGENT}:rf_rates", agent=AGENT, field_path="consideration_fv.fixed_payment_rate",
                blocking=False,
                text="The discount basis for holdbacks is the risk-free rate, and those yields are not "
                     "available. Enter the 1-year, 2-year and 3-year risk-free rates."))

    pieces: dict[str, float] = {}
    cash_vals = []
    cash_src: list = []
    holdbacks = []
    closing_other = []
    deferred = []
    equity = []

    for i, item in enumerate(items):
        ref = f"consideration.items[{i}]"
        amount = _g(item, "amount")
        value = _g(amount, "value")
        unit = _g(amount, "unit")
        kind = _g(item, "type")
        sources = _sources(amount)
        qid = f"{AGENT}:confirm:{i}"
        ans = answer(state, qid)
        if _low(amount) and _excluded(ans):
            notes.append(f"{kind} item {i} excluded by the consultant.")
            continue
        if _low(amount) and not ans:
            questions.append(Question(
                id=qid, agent=AGENT, field_path=ref, blocking=False,
                text=f"Confirm or exclude this amount before it is written: {_g(item, 'description') or kind}"
                     f"{_quote(sources)}.",
                options=["Confirm", "Exclude"]))
            continue
        if ans and not _excluded(ans):
            typed = parse_price_answer(ans)[0]
            if typed is not None and ans.strip().lower() != "confirm":
                value = typed
                unit = base
                sources = []
            # A bare "Confirm" keeps the SPA reader's figure.

        fx_ans = answer(state, f"{AGENT}:fx:{i}")
        if unit and _currency_of(unit) not in (currency, base.split("_")[0] if base else currency):
            parsed = {"absolute": value, "fx": True, "ok": True, "currency": _currency_of(unit)}
            if fx_ans:
                rate = parse_one_safe(fx_ans)
                if rate is None:
                    questions.append(_fx_question(i, ref, unit, currency))
                    continue
                converted = apply_fx(parsed, rate, currency, base)
                if converted is None:
                    questions.append(_fx_question(i, ref, unit, currency))
                    continue
                value, unit = converted, base
                sources = []
            else:
                questions.append(_fx_question(i, ref, unit, currency))
                continue
        value, unit = _to_base(value, unit, base)
        if value is None:
            questions.append(Question(
                id=f"{AGENT}:amount:{i}", agent=AGENT, field_path=ref, blocking=False,
                text=f"What is the amount ({base}) for {_g(item, 'description') or kind}{_quote(sources)}?"))
            continue

        status = "overridden" if ans and ans.strip().lower() != "confirm" else (
            "overridden" if fx_ans else "filled")
        set_by = "user:analyst" if status == "overridden" else AGENT
        reasoning = _g(amount, "reasoning") or f"From the SPA reader ({kind})."
        if status == "overridden":
            reasoning = f"Consultant's answer: {ans or fx_ans}"
        entry = {
            "index": i, "ref": ref, "kind": kind, "value": value, "unit": unit or base,
            "sources": sources, "status": status, "set_by": set_by, "reasoning": reasoning,
            "due": _as_date(_g(_g(item, "due_date"), "value")) or parse_date(_g(item, "timing")),
            "description": _g(item, "description") or kind,
            "timing": (_g(item, "timing") or "") ,
        }
        if kind == "cash_at_close":
            cash_vals.append(entry)
            cash_src.extend(sources)
        elif kind == "escrow_holdback":
            holdbacks.append(entry)
        elif kind == "equity_issued":
            equity.append(entry)
        elif kind == "deferred":
            deferred.append(entry)
        elif kind == "contingent_earnout":
            continue
        elif _paid_at_closing(entry):
            closing_other.append(entry)
        else:
            # A future-dated "other" or seller note follows the deferred rule.
            deferred.append(entry)

    if cash_vals:
        total_cash = round(sum(e["value"] for e in cash_vals), 6)
        conf = "high"
        status = "overridden" if any(e["status"] == "overridden" for e in cash_vals) else "filled"
        rows.append(_cell(
            "consideration.items[cash_at_close]", *UPFRONT,
            _val(total_cash, status=status, set_by=AGENT if status == "filled" else "user:analyst",
                 unit=base, sources=cash_src, confidence=conf,
                 reasoning="Python sum of cash at close: " + " + ".join(
                     f"{e['value']:g}" for e in cash_vals) + "."),
            AMOUNT_FORMAT))
        pieces["upfront"] = total_cash

    holdbacks.sort(key=lambda e: (e["due"] is None, e["due"] or date.max, e["index"]))
    if len(holdbacks) > 2:
        extra = ", ".join(f"{e['value']:g} due {e['due'] or 'unknown date'}" for e in holdbacks[2:])
        questions.append(Question(
            id=f"{AGENT}:extra_holdbacks", agent=AGENT, field_path="consideration.items",
            blocking=False,
            text=f"The template holds two holdbacks. These are not written: {extra}.",
            options=["Exclude the extra holdbacks"]))
        if _excluded(answer(state, f"{AGENT}:extra_holdbacks")) or answer(state, f"{AGENT}:extra_holdbacks"):
            notes.append("Extra holdbacks left out of the two template rows.")
        else:
            notes.append("Only the first two holdbacks by payment date are mapped; the rest wait on the question.")
    for slot, entry in enumerate(holdbacks[:2]):
        sheet, cell = HOLD_AMOUNT[slot]
        rows.append(_cell(entry["ref"], sheet, cell, _money(entry), AMOUNT_FORMAT))
        if entry["due"] and valuation:
            dsheet, dcell = HOLD_DATE[slot]
            rows.append(_cell(entry["ref"] + ".due", dsheet, dcell, _date_val(entry), DATE_FORMAT))
            factor, why = _discount(entry["due"], valuation, rate_book, basis, day_count)
            if factor is None:
                notes.append(f"Holdback {slot + 1} present-value factor not written: {why}")
            else:
                fsheet, fcell = HOLD_FACTOR[slot]
                rows.append(_cell(
                    entry["ref"] + ".pv_factor", fsheet, fcell,
                    _val(round(factor, 6), status="filled", set_by=AGENT, unit="factor",
                         reasoning=why, confidence="high"),
                    FACTOR_FORMAT))
                pieces[f"holdback_{slot + 1}"] = entry["value"] * factor
        elif not entry["due"]:
            questions.append(Question(
                id=f"{AGENT}:holdback_date:{entry['index']}", agent=AGENT,
                field_path=entry["ref"], blocking=False,
                text=f"Holdback payment date is missing for {entry['description']}. Enter it as YYYY-MM-DD."))

    if equity:
        for entry in equity:
            questions.append(Question(
                id=f"{AGENT}:equity:{entry['index']}", agent=AGENT, field_path=entry["ref"],
                blocking=False,
                text="Equity issued needs a value per share before it can be included in consideration. "
                     f"Enter the price per share in {currency}, or the total value in {base}."))
            ans = answer(state, f"{AGENT}:equity:{entry['index']}")
            if not ans:
                continue
            total = _equity_total(ans, state, base, currency)
            if total is None:
                notes.append("Equity answer could not be read as a price or a total.")
                continue
            closing_other.append({**entry, "value": total, "unit": base, "status": "overridden",
                                  "set_by": "user:analyst", "sources": [],
                                  "reasoning": f"Consultant's value for the shares: {ans}"})

    if len(closing_other) > 2:
        extra = ", ".join(f"{e['value']:g}" for e in closing_other[2:])
        questions.append(Question(
            id=f"{AGENT}:extra_closing", agent=AGENT, field_path="consideration.items",
            blocking=False,
            text=f"The template holds two other amounts paid at closing. Not written: {extra}."))
        notes.append("Only two other closing amounts are mapped.")
    for slot, entry in enumerate(closing_other[:2]):
        sheet, cell = OTHER_CLOSING[slot]
        rows.append(_cell(entry["ref"], sheet, cell, _money(entry), AMOUNT_FORMAT))
        pieces[f"other_{slot + 1}"] = entry["value"]

    deferred.sort(key=lambda e: (e["due"] is None, e["due"] or date.max, e["index"]))
    if len(deferred) > 1:
        questions.append(Question(
            id=f"{AGENT}:extra_deferred", agent=AGENT, field_path="consideration.items",
            blocking=True,
            text="More than one deferred payment was found. Reply 'sum' to add their present values "
                 "into the single deferred row, or 'first' to keep only the earliest."))
        choice = (answer(state, f"{AGENT}:extra_deferred") or "").strip().lower()
        if choice not in ("sum", "first"):
            notes.append("Deferred consideration not written until the extra payments are resolved.")
            deferred = []
        elif choice == "first":
            deferred = deferred[:1]
    if len(deferred) == 1 or (len(deferred) > 1 and (answer(state, f"{AGENT}:extra_deferred") or "").lower() == "sum"):
        _write_deferred(deferred, valuation, rate_book, basis, day_count, rows, pieces, notes, questions)

    rows.extend(_working_capital(state, base, currency, questions, notes))
    _closing_date(state, rows, questions, notes)
    return _pack(rows, questions, notes, acquirer_kd, basis, pieces)


def _pack(rows, questions, notes, acquirer_kd, basis, pieces) -> dict:
    return {
        "rows": rows, "questions": questions, "notes": notes,
        "acquirer_kd": acquirer_kd,
        "fixed_payment_rate": {
            "basis": basis,
            "reasoning": "config/consideration.yaml fixed_payment_rate. "
                         "acquirer_kd uses the tenor nearest the payment; rf uses the Treasury yield.",
        },
        "pieces": pieces,
    }


def _money(entry: dict) -> dict:
    return _val(round(entry["value"], 6), status=entry["status"], set_by=entry["set_by"],
                unit=entry["unit"], sources=entry["sources"], reasoning=entry["reasoning"],
                confidence="high")


def _date_val(entry: dict) -> dict:
    serial = excel_serial(entry["due"])
    return _val(serial, status="filled" if entry["status"] != "overridden" else "overridden",
                set_by=entry["set_by"], reasoning=f"Payment date {entry['due'].isoformat()}.",
                sources=entry["sources"], confidence="high")


def _discount(due: date, valuation: date, rates: list[float | None], basis: str,
              day_count: float) -> tuple[float | None, str]:
    years = years_between(valuation, due, day_count)
    rate, tenor = nearest_tenor(rates, years)
    if rate is None:
        return None, f"no {basis} rate for a {years:.2f}-year payment"
    factor = pv_factor(rate, years)
    return factor, (
        f"1/(1+{rate:.6f})^{years:.4f} using the {tenor}-year {basis} rate "
        f"({years:.4f} years, day count {day_count:g})."
    )


def _write_deferred(entries, valuation, rates, basis, day_count, rows, pieces, notes, questions):
    if not valuation:
        notes.append("Deferred consideration not discounted: valuation date is missing.")
        return
    dated = [e for e in entries if e["due"]]
    undated = [e for e in entries if not e["due"]]
    for e in undated:
        questions.append(Question(
            id=f"{AGENT}:deferred_date:{e['index']}", agent=AGENT, field_path=e["ref"],
            blocking=False,
            text=f"Payment date is missing for deferred consideration ({e['description']}). "
                 "Enter it as YYYY-MM-DD."))
    if not dated:
        return
    pv = 0.0
    reasons = []
    sources = []
    for e in dated:
        factor, why = _discount(e["due"], valuation, rates, basis, day_count)
        if factor is None:
            notes.append(f"Deferred item {e['index']} not valued: {why}")
            return
        pv += e["value"] * factor
        reasons.append(f"{e['value']:g} × {factor:.6f} ({why})")
        sources.extend(e["sources"])
    earliest = min(e["due"] for e in dated)
    status = "overridden" if any(e["status"] == "overridden" for e in dated) else "filled"
    set_by = "user:analyst" if status == "overridden" else AGENT
    rows.append(_cell(
        dated[0]["ref"] + ".date", *tc.ref("cfv.deferred_date"),
        _val(excel_serial(earliest), status=status, set_by=set_by,
             reasoning=f"Deferred payment date {earliest.isoformat()}.",
             sources=sources, confidence="high"),
        DATE_FORMAT))
    rows.append(_cell(
        "+".join(e["ref"] for e in dated), *tc.ref("cfv.deferred_pv"),
        _val(round(pv, 6), status="filled", set_by=AGENT, unit=dated[0]["unit"],
             reasoning="Present value of deferred consideration: " + "; ".join(reasons),
             sources=sources, confidence="high"),
        AMOUNT_FORMAT))
    pieces["deferred"] = pv


def _paid_at_closing(entry: dict) -> bool:
    if entry["kind"] == "seller_note":
        # A seller note with a later date is deferred. One with no date, or dated at closing, is cash-like.
        return entry["due"] is None
    timing = (entry["timing"] or "").lower()
    if any(w in timing for w in ("clos", "completion", "signing", "on completion")):
        return True
    if entry["due"] is None and entry["kind"] == "other":
        return True
    return False


def _currency_of(unit: str) -> str:
    return (unit or "").split("_")[0].upper()


def parse_one_safe(text: str) -> float | None:
    try:
        return as_decimal(re.search(r"\d+(?:\.\d+)?\s*%?", text).group(0))
    except (AttributeError, ValueError):
        return None


def _to_base(value, unit, base):
    """Same-currency scale (crore, lakh, million) into the deal's base unit. A different currency is left as it is."""
    if value is None or not unit or not base or unit == base or unit not in units.FACTORS:
        return value, unit
    try:
        return units.convert(float(value), unit, base), base
    except (ValueError, TypeError, KeyError):
        return value, unit


def _fx_question(index: int, ref: str, unit: str, currency: str) -> Question:
    return Question(
        id=f"{AGENT}:fx:{index}", agent=AGENT, field_path=ref, blocking=False,
        text=f"This amount is in {_currency_of(unit)}. How many {currency} is 1 {_currency_of(unit)}?")


def _kd_question(ust_hint: str) -> Question:
    hint = f" {ust_hint}" if ust_hint else ""
    return Question(
        id=f"{AGENT}:acquirer_kd", agent=AGENT, field_path="consideration_fv.acquirer_kd",
        blocking=False,
        text="Acquirer pre-tax cost of debt for tenors of 1, 2 and 3 years." + hint
             + " Enter three rates. This is not estimated.")


def _price_question_if_needed(state, base: str) -> list[Question]:
    if answer(state, f"{AGENT}:price_at_closing"):
        return []
    return [Question(
        id=f"{AGENT}:price_at_closing", agent=AGENT, field_path="consideration_fv.mapping",
        blocking=True,
        text=f"Price paid at closing, and the closing date. Enter the amount in {base} "
             "and the date as YYYY-MM-DD.")]


def _price_from_answer(state, base: str) -> list[dict]:
    text = answer(state, f"{AGENT}:price_at_closing")
    if not text:
        return []
    amount, closing = parse_price_answer(text)
    rows = []
    if amount is None:
        return rows
    rows.append(_cell(
        "price_at_closing", *UPFRONT,
        _val(amount, status="overridden", set_by="user:analyst", unit=base,
             reasoning=f"Price paid at closing, from the answer: {text}"),
        AMOUNT_FORMAT))
    if closing is not None:
        rows.append(_cell(
            "price_at_closing.date", *CLOSING_DATE,
            _val(excel_serial(closing), status="overridden", set_by="user:analyst",
                 reasoning=f"Closing date {closing.isoformat()}, from the answer: {text}"),
            DATE_FORMAT))
    return rows


def _closing_date(state, rows, questions, notes):
    if any((r["sheet"], r["cell"]) == CLOSING_DATE for r in rows):
        return
    closing = state.consideration.closing_date
    when = _as_date(_g(closing, "value"))
    if when is None:
        if state.consideration.items:
            questions.append(Question(
                id=f"{AGENT}:closing_date", agent=AGENT, field_path="consideration.closing_date",
                blocking=False,
                text="Closing date was not read. Enter it as YYYY-MM-DD."))
        return
    if _low(closing) and not answer(state, f"{AGENT}:closing_date"):
        questions.append(Question(
            id=f"{AGENT}:closing_date", agent=AGENT, field_path="consideration.closing_date",
            blocking=False,
            text=f"Confirm the closing date {when.isoformat()}{_quote(_sources(closing))}.",
            options=["Confirm"]))
        return
    ans = answer(state, f"{AGENT}:closing_date")
    if ans and ans.strip().lower() != "confirm":
        parsed = parse_date(ans)
        if parsed is None:
            notes.append("Closing-date answer was not a date.")
            return
        when = parsed
        rows.append(_cell(
            "consideration.closing_date", *CLOSING_DATE,
            _val(excel_serial(when), status="overridden", set_by="user:analyst",
                 reasoning=f"Closing date {when.isoformat()}, from the answer."),
            DATE_FORMAT))
        return
    rows.append(_cell(
        "consideration.closing_date", *CLOSING_DATE,
        _val(excel_serial(when), status="filled", set_by=AGENT,
             sources=_sources(closing), reasoning=f"Closing date {when.isoformat()}."),
        DATE_FORMAT))


def _working_capital(state, base, currency, questions, notes) -> list[dict]:
    """C85 only when a final true-up amount is stated. A peg or an estimate becomes a question."""
    texts = []
    peg = state.consideration.working_capital_peg or {}
    if isinstance(peg, dict) and peg.get("text"):
        texts.append(("consideration.working_capital_peg", peg.get("text"), peg.get("source")))
    for i, adj in enumerate(state.consideration.adjustments or []):
        if _g(adj, "kind") in ("working_capital", None) or (
                isinstance(adj, dict) and adj.get("kind") == "working_capital"):
            desc = adj.get("description") if isinstance(adj, dict) else _g(adj, "description")
            src = adj.get("source") if isinstance(adj, dict) else None
            if desc:
                texts.append((f"consideration.adjustments[{i}]", desc, src))
    if not texts:
        return []
    blob = " ".join(t for _, t, _ in texts)
    parsed = parse_money(blob, currency, base)
    final = bool(_FINAL.search(blob)) and not bool(_ESTIMATE.search(blob))
    qid = f"{AGENT}:wc_trueup"
    ans = answer(state, qid)
    if ans and not _excluded(ans):
        typed, _ = parse_price_answer(ans)
        if typed is None and ans.strip().lower() != "confirm":
            questions.append(Question(
                id=qid, agent=AGENT, field_path="consideration.working_capital_peg", blocking=False,
                text=f"Working-capital true-up: enter the final amount in {base}. "
                     "A positive figure is a receivable; a negative figure is payable. "
                     "It is shown and is not inside total consideration."))
            return []
        amount = typed if typed is not None else (parsed["value"] if parsed["ok"] and not parsed["fx"] else None)
        if amount is None:
            return []
        return [_cell(
            "working_capital_trueup", *tc.ref("cfv.wc_trueup"),
            _val(amount, status="overridden", set_by="user:analyst", unit=base,
                 reasoning=f"Final working-capital true-up from the answer: {ans}. "
                           "Shown at Consideration!H17, outside the total H36."),
            AMOUNT_FORMAT)]
    if final and parsed["ok"] and not parsed["fx"] and parsed["value"] is not None:
        amount = parsed["value"]
        if _PAYABLE.search(blob) and not _RECEIVABLE.search(blob) and amount > 0:
            amount = -amount
        return [_cell(
            "working_capital_trueup", *tc.ref("cfv.wc_trueup"),
            _val(round(amount, 6), status="filled", set_by=AGENT, unit=base,
                 reasoning="Final working-capital true-up stated in the agreement. "
                           "Shown at Consideration!H17, outside the total H36."),
            AMOUNT_FORMAT)]
    questions.append(Question(
        id=qid, agent=AGENT, field_path="consideration.working_capital_peg", blocking=False,
        text="Working-capital true-up is not final, so it is not written. "
             f"Enter the final amount in {base} when it is known "
             "(positive receivable, negative payable). It is shown and is not inside total consideration."))
    return []


def _equity_total(ans: str, state, base: str, currency: str) -> float | None:
    """A total in the base unit, or a per-share price times the share count when the SPA states one."""
    amount, _ = parse_price_answer(ans)
    if amount is None:
        return None
    low = ans.lower()
    if "per share" in low or "each" in low:
        count = _share_count(state)
        if count is None:
            return None
        return amount * count
    # A bare number is the total in the base unit. A per-share price without those words is a total
    # only when no share count is needed; the question asks for one or the other.
    if re.search(r"\btotal\b", low) or _share_count(state) is None:
        return amount
    return amount * _share_count(state) if re.search(r"\bshare\b", low) else amount


def _share_count(state) -> float | None:
    for row in state.consideration.share_consideration or []:
        text = row.get("number_of_shares_text") if isinstance(row, dict) else None
        if not text:
            continue
        m = re.search(r"\d[\d,]*(?:\.\d+)?", text)
        if m:
            return float(m.group(0).replace(",", ""))
    return None
