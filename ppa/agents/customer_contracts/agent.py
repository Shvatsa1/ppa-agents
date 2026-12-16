"""Signed order book → stub revenue for customer contracts.

The order book does not change the attrition rate. Amounts inside the stub are written to the
order-book sheet in thousands of the deal currency. Amounts after the stub are reported and not
written. The model is asked only to name columns or to quote a statement of work.
"""
from __future__ import annotations

import re
from datetime import date, datetime
from pathlib import Path

from openpyxl.utils import get_column_letter

from ppa.agents.base import Agent, AgentResult, RunContext
from ppa.agents.customer_contracts import sow
from ppa.agents.customer_contracts.allocate import split_table, use_lone_total
from ppa.agents.customer_contracts.match import canonical_names, match_customer
from ppa.excel import attrition_cr
from ppa.agents.customer_contracts.money import (
    currency_of, parse_rate_answer, sniff_currency, stated_rate, stub_benchmark, to_base, to_thousands,
    within_revenue,
)
from ppa.agents.customer_contracts.periods import stub_window
from ppa.agents.customer_contracts.read_table import quote_in, read_grid, read_with_layout, sheet_grids
from ppa.agents.customer_contracts.schema import OrderBookLayout, SowExtract
from ppa.intake.periods import parse_period
from ppa.intake.units import FACTORS, LABELS
from ppa.llm.provider import LLMError, LLMRequest
from ppa.state.models import CheckResult, DealState, Question, SourceRef, Val

PROMPT = Path(__file__).resolve().with_name("prompt.md")
REVENUE_IDS = ("revenue_from_operations", "revenue_segment_2", "revenue_segment_3")
UNIT_OPTIONS = [
    ("INR", "Rupees"), ("INR_thousand", "₹ thousand"), ("INR_lakh", "₹ lakh"),
    ("INR_crore", "₹ crore"), ("INR_mn", "₹ million"),
    ("USD", "US dollars"), ("USD_thousand", "USD thousand"), ("USD_mn", "USD million"),
]
Q_MISSING = "customer_contracts:missing"
Q_LAYOUT = "customer_contracts:layout"
Q_PERIOD = "customer_contracts:period"
Q_UNIT = "customer_contracts:unit"
Q_FX = "customer_contracts:fx"
Q_TOTAL = "customer_contracts:total"
Q_MATCH = "customer_contracts:unmatched"
Q_SOW = "customer_contracts:sow"
Q_CR = "customer_contracts:vs_cr"


def _option_id(answer: str) -> str | None:
    found = re.search(r"\[([A-Za-z0-9_]+)\]\s*$", (answer or "").strip())
    return found.group(1) if found else None


def _is_none(answer: str) -> bool:
    text = re.sub(r"[^a-z ]", "", (answer or "").lower()).strip()
    return text == "none" or text.startswith("none ")


def _fraction(answer: str) -> float | None:
    text = (answer or "").strip().lower()
    if not text:
        return None
    if text.startswith("all") or text in ("yes", "100%", "100"):
        return 1.0
    found = re.search(r"(\d+(?:\.\d+)?)\s*%", text)
    if found:
        share = float(found.group(1))
        return share / 100 if 0 <= share <= 100 else None
    if re.fullmatch(r"0?\.\d+|1(?:\.0+)?", text):
        share = float(text)
        return share if 0 <= share <= 1 else None
    return None


def _as_date(text: str | None) -> date | None:
    try:
        return datetime.strptime((text or "")[:10], "%Y-%m-%d").date()
    except ValueError:
        return None


def _num(value) -> float | None:
    if value is None:
        return None
    raw = value.value if hasattr(value, "value") else value.get("value") if isinstance(value, dict) else None
    return None if raw is None else float(raw)


class CustomerContractsAgent(Agent):
    name = "customer_contracts"
    title = "Customer Contracts"
    phase = 2
    built = True
    reads = ["files", "supporting", "financials", "intangibles.customer_relationships",
             "deal.valuation_date", "deal.base_unit", "deal.currency", "deal.fiscal_year_end", "consideration"]
    writes = ["intangibles.customer_contracts"]
    required = ["files"]
    description = "Order-book revenue in the stub period, in thousands of the deal currency."

    def precheck(self, state: DealState) -> str | None:
        from ppa.state.dates import effective_valuation_date
        valuation = _as_date(effective_valuation_date(state)[0])
        if valuation is None:
            return None
        if not state.deal.fiscal_year_end:
            return None
        if stub_window(valuation, state.deal.fiscal_year_end) is None:
            return "The fiscal year-end is not a calendar day (MM-DD)."
        return None

    def run(self, state: DealState, ctx: RunContext) -> AgentResult:
        answers = {q.id: q.answer for q in state.questions if q.answer}
        questions: list[Question] = []
        notes: list[str] = []
        from ppa.state.dates import effective_valuation_date
        valuation_text, provisional = effective_valuation_date(state)
        valuation = _as_date(valuation_text)
        if provisional:
            notes.append(f"The valuation date {valuation_text} is provisional.")
        elif valuation is None:
            notes.append("The valuation date is missing; stub revenue remains open.")
            if not any(q.field_path == "deal.valuation_date" and not q.answer for q in state.questions):
                questions.append(self._q("deal:valuation_date", "deal.valuation_date",
                                         "What is the valuation date? Enter it as YYYY-MM-DD."))
        stub = stub_window(valuation, state.deal.fiscal_year_end) if valuation else None
        base_unit = state.deal.base_unit or "INR_mn"
        deal_ccy = currency_of(base_unit) or state.deal.currency or "INR"

        tables = self._tables(state, ctx, notes, questions)
        if not tables:
            none = next((answers[k] for k in (Q_MISSING, Q_LAYOUT) if _is_none(answers.get(k, ""))), None)
            if none:
                payload = self._none(none, stub, base_unit, deal_ccy)
                return AgentResult(updates={"intangibles.customer_contracts": payload},
                                   notes=["No signed order book."])
            if not any(q.id == Q_LAYOUT for q in questions):
                questions.append(self._q(Q_MISSING, "files", True,
                                         "No order book was found. Upload the signed order book, or answer none "
                                         "if there is no signed unexecuted revenue.", ["none"]))
            return AgentResult(questions=questions, notes=notes or ["No order book was found."])

        fraction = _fraction(answers.get(Q_PERIOD, ""))
        if answers.get(Q_PERIOD) and fraction is None and stub is not None:
            questions.append(self._q(Q_PERIOD, "intangibles.customer_contracts.total_stub", False,
                                     "The reply was not a share of the stub. Are the undated amounts all within "
                                     f"the stub ({stub.start.isoformat()} to {stub.end.isoformat()}), or what "
                                     "share of them falls in the stub?", ["All within the stub"]))
        splits = []
        for table in tables:
            use_lone_total(table)
            splits.append(split_table(table, stub, fraction if fraction is not None else None))
        undated = sum(item.undated_source for item in splits)
        if undated and fraction is None and not answers.get(Q_PERIOD) and stub is not None:
            self._ask(questions, self._q(Q_PERIOD, "intangibles.customer_contracts.total_stub", False,
                                         "The order book has amounts with no period. Are they all within the stub "
                                         f"({stub.start.isoformat()} to {stub.end.isoformat()}), or what share of "
                                         "them falls in the stub?", ["All within the stub"]))

        decisions = [self._unit(table, split, state, base_unit, deal_ccy, answers, questions, stub)
                     for table, split in zip(tables, splits)]
        ready = (undated == 0 or fraction is not None) and stub is not None
        ready = ready and all(item.unit and item.fx is not None for item in decisions) and not any(
            q.id in (Q_PERIOD, Q_UNIT, Q_FX) and not q.answer for q in questions)
        # A question appended this run has no answer yet.
        if any(q.id in (Q_PERIOD, Q_UNIT, Q_FX) for q in questions):
            ready = False

        rows, assumptions, mismatches = self._rows(tables, splits, decisions, ready, base_unit, deal_ccy)
        names = canonical_names((state.intangibles or {}).get("customer_relationships"))
        unmatched = []
        if names:
            for row in rows:
                matched, _score = match_customer(row["customer"], names)
                row["matched_customer"] = matched
                if matched is None and row["customer"] not in ("Total", "Grand total", "Signed SoWs", "Signed Sow"):
                    unmatched.append(row["customer"])
        else:
            notes.append("No customer list was available, so order-book names were not matched.")
        # Customers the analyst left out of customer relationships (related party, not a customer) carry no
        # backlog either: their amounts stay listed, their stub and later amounts are zeroed and kept aside.
        gone = attrition_cr.excluded_names(
            ((state.intangibles or {}).get("customer_relationships") or {}).get("exclusions"))
        for row in rows:
            reason = gone.get(str(row.get("matched_customer") or "").strip().casefold())
            if not reason:
                continue
            row["excluded"] = reason
            row["excluded_stub_amount"] = row.get("stub_amount")
            row["excluded_beyond_stub_amount"] = row.get("beyond_stub_amount")
            if row.get("stub_amount") is not None:
                row["stub_amount"] = 0.0
            if row.get("beyond_stub_amount") is not None:
                row["beyond_stub_amount"] = 0.0
            for line in row.get("lines") or []:
                if line.get("stub_amount") is not None:
                    line["excluded_stub_amount"] = line["stub_amount"]
                    line["stub_amount"] = 0.0
        if unmatched:
            shown = ", ".join(unmatched[:15])
            questions.append(self._q(Q_MATCH, "intangibles.customer_contracts.rows", False,
                                     f"These order-book customers are not on the customer list: {shown}."))

        asked_total = False
        for split in splits:
            for miss in split.mismatches:
                if asked_total:
                    break
                questions.append(self._q(
                    Q_TOTAL, "intangibles.customer_contracts.total_stub", False,
                    f"The order book's own total is {miss['sheet_total']:,.2f} and the rows add to "
                    f"{miss['row_sum']:,.2f}, more than 0.5% apart ({miss['label']})."))
                asked_total = True

        status, set_by = self._status(decisions, fraction, answers, ready)
        stub_base = sum(r["stub_amount"] or 0 for r in rows) if ready else None
        beyond_base = sum(r["beyond_stub_amount"] or 0 for r in rows) if ready else None
        if ready and stub_base is not None and any(d.inferred for d in decisions) and not answers.get(Q_UNIT):
            label = LABELS.get(base_unit, base_unit)
            shown = to_thousands(stub_base, base_unit)
            self._ask(questions, self._unit_question(
                f"No unit is written on the order book. The figures were read as {label}, "
                f"which puts signed revenue in the stub at {stub_base:,.2f} {label} "
                f"({shown:,.2f} thousands). Confirm this unit, or pick another."))
        sources = self._sources(tables)
        reasoning = self._reasoning(decisions, assumptions, fraction, answers)
        confidence = "medium" if assumptions or any(d.inferred for d in decisions) else "high"

        ended = [r["customer"] for r in rows if "ends before the valuation date" in r["flags"]]
        if ended:
            notes.append("Contracts with an end date before the valuation date: " + ", ".join(ended[:10]) + ".")

        beyond_note = None
        if ready and stub_base is not None and beyond_base is not None:
            book = stub_base + beyond_base
            if book > 0 and beyond_base / book > 0.20:
                beyond_note = "Revenue after the stub is more than 20% of the order book."
                notes.append(beyond_note)

        checks = self._checks(splits, ready, stub_base, beyond_base, state, base_unit, questions, beyond_note)
        sow_notes = self._sow(state, ctx, rows, decisions, valuation, deal_ccy, questions, notes)
        notes.extend(sow_notes)

        payload = self._payload(
            tables, decisions, rows, stub, checks, assumptions, beyond_note, sources, reasoning,
            status, set_by, confidence, base_unit, deal_ccy, stub_base, beyond_base, ready)
        if ready and stub_base is not None:
            label = LABELS.get(base_unit, base_unit)
            notes.insert(0, f"Order book in the stub: {stub_base:,.2f} {label} "
                            f"({payload['b32_thousands']['value']:,.2f} thousands).")
        return AgentResult(updates={"intangibles.customer_contracts": payload}, questions=questions, notes=notes)

    # ------------------------------------------------------------------- reading

    def _tables(self, state, ctx, notes, questions):
        found = []
        for record, only in _books(state):
            path = ctx.inputs.path(record.name)
            if not path.exists():
                notes.append(f"Could not open {record.original_name}.")
                continue
            try:
                grids = sheet_grids(path, only)
            except Exception:
                notes.append(f"Could not read {record.original_name}.")
                continue
            got = []
            missed = False
            for sheet, grid in grids:
                table = read_grid(grid, record.original_name, sheet, state.deal.fiscal_year_end)
                if not table.found:
                    table = self._layout(ctx, grid, record.original_name, sheet, state.deal.fiscal_year_end, notes)
                if table.found and (table.rows or table.totals):
                    got.append(table)
                elif not table.found:
                    missed = True
            if got:
                found.extend(got)
            elif missed and not any(q.id == Q_LAYOUT for q in questions):
                questions.append(self._q(
                    Q_LAYOUT, "files", False,
                    f"Customer names and amounts could not be found in {record.original_name}. "
                    "Upload a sheet with a customer column and amount columns, or answer none if "
                    "this file is not an order book.", ["none"]))
        return found

    def _layout(self, ctx, grid, original, sheet, fye, notes):
        if ctx.llm is None:
            notes.append(f"Columns in {original} were not recognised, and no model is configured.")
            return read_grid(grid, original, sheet, fye)
        preview = _preview(grid)
        try:
            result = ctx.llm.complete(LLMRequest(
                agent=self.name, purpose=f"layout · {original}", role="mapping",
                system_prompt_file=PROMPT, user_content=f"Sheet: {sheet}\n\n{preview}",
                schema=OrderBookLayout, cwd=ctx.llm_dir(self.name, "layout")))
        except LLMError as exc:
            notes.append(f"Column layout for {original} was not read ({type(exc).__name__}).")
            return read_grid(grid, original, sheet, fye)
        guess = result.data
        table = read_with_layout(
            grid, original, sheet, fye, guess.header_row, guess.customer_column,
            [(c.column, c.period_text) for c in guess.amount_columns],
            guess.sow_column, guess.type_column, guess.start_column, guess.end_column)
        blob = " ".join(_cell(c) for row in grid[:15] for c in row)
        if table.found and guess.unit_caption and quote_in(guess.unit_caption, blob) and not table.unit:
            from ppa.intake.units import detect_unit
            table.unit = detect_unit([guess.unit_caption])
        if table.found:
            notes.append(f"Columns in {original} ({sheet}) were taken from the layout reading.")
        return table

    def _unit(self, table, split, state, base_unit, deal_ccy, answers, questions, stub=None):
        printed = split.source_sum("stub") + split.undated_source
        caption = table.unit if table.unit in FACTORS else None
        source_ccy = currency_of(caption) or sniff_currency(table.captions) or deal_ccy
        fx, rate_quote, fx_status = 1.0, "", "filled"
        if source_ccy != deal_ccy:
            answered = parse_rate_answer(answers.get(Q_FX, ""))
            stated = stated_rate(table.captions, source_ccy, deal_ccy)
            if answered:
                fx, fx_status = answered, "overridden"
            elif stated:
                fx, rate_quote = stated
            else:
                self._ask(questions, self._q(
                    Q_FX, "intangibles.customer_contracts.total_stub", False,
                    f"The order book is in {source_ccy} and the deal is in {deal_ccy}. "
                    f"What is the exchange rate, in {deal_ccy} per 1 {source_ccy}?"))
                fx = None
        unit, inferred, why = caption, False, "Unit written on the sheet."
        if caption is None and fx is not None:
            answered_unit = _option_id(answers.get(Q_UNIT, "")) or ""
            if answered_unit in FACTORS:
                unit, inferred, why = answered_unit, False, "Unit given by the consultant."
                fx_status = "overridden"
            elif source_ccy != currency_of(base_unit):
                unit = None
                self._ask(questions, self._unit_question("No unit is written on the order book."))
            else:
                benchmark = (stub_benchmark(_last_revenue(state), stub, state.deal.fiscal_year_end)
                             if stub is not None and state.deal.fiscal_year_end else None)
                label = LABELS.get(base_unit, base_unit)
                if benchmark is None:
                    unit = None
                    self._ask(questions, self._unit_question(
                        "No unit is written on the order book, and revenue is not available to check it."))
                elif not within_revenue(printed, benchmark):
                    unit = None
                    self._ask(questions, self._unit_question(
                        f"No unit is written on the order book. Read as {label}, the stub is more than "
                        "150% of revenue for the same fraction of the year."))
                else:
                    unit, inferred, why = base_unit, True, (
                        f"No unit caption. Read as {label}, the stub stays within 150% of revenue "
                        "for the same fraction of the year.")
        return _Decision(table, unit, fx, fx_status, inferred, why, rate_quote, source_ccy)

    def _unit_question(self, text: str) -> Question:
        return self._q(Q_UNIT, "intangibles.customer_contracts.total_stub", False, text,
                       [f"{label} [{code}]" for code, label in UNIT_OPTIONS])

    def _rows(self, tables, splits, decisions, ready, base_unit, deal_ccy):
        grouped: dict = {}
        assumptions, mismatches = [], []
        for table, split, decision in zip(tables, splits, decisions):
            assumptions.extend(split.assumptions)
            mismatches.extend(split.mismatches)
            factor = None
            if ready and decision.unit and decision.fx is not None:
                factor = to_base(1.0, decision.unit, base_unit, decision.fx)
            for piece in split.pieces:
                key = (piece.file, piece.sheet, piece.row, piece.customer, piece.sow)
                row = grouped.setdefault(key, {
                    "customer": piece.customer, "matched_customer": None, "sow": piece.sow,
                    "period_amounts": {}, "stub_amount": 0.0 if factor is not None else None,
                    "beyond_stub_amount": 0.0 if factor is not None else None,
                    "flags": list(piece.flags), "lines": [],
                    "source": {"file": piece.file, "sheet": piece.sheet, "row": piece.row, "cell": piece.cell},
                    "_absolute": 0.0,
                })
                amount = piece.source_amount * factor if factor is not None else piece.source_amount
                stub_part = piece.allocation.stub * factor if factor is not None else None
                beyond_part = piece.allocation.beyond * factor if factor is not None else None
                row["period_amounts"][piece.period] = amount
                row["lines"].append({"period": piece.period, "amount": amount, "stub_amount": stub_part})
                if factor is not None:
                    row["stub_amount"] += stub_part
                    row["beyond_stub_amount"] += beyond_part
                    row["_absolute"] += piece.source_amount * FACTORS[decision.unit] * decision.fx
                for flag in piece.flags:
                    if flag not in row["flags"]:
                        row["flags"].append(flag)
        rows = []
        for row in grouped.values():
            row["absolute"] = row.pop("_absolute")
            rows.append(row)
        return rows, assumptions, mismatches

    def _status(self, decisions, fraction, answers, ready) -> tuple[str, str]:
        if not ready:
            return "needs_answer", self.name
        if fraction is not None or any(d.fx_status == "overridden" for d in decisions):
            return "overridden", "user:analyst"
        return "filled", self.name

    def _sources(self, tables) -> list[SourceRef]:
        out = []
        for table in tables:
            out.append(SourceRef(file=table.file, sheet=table.sheet, cell=f"row {table.header_row}"))
        return out

    def _reasoning(self, decisions, assumptions, fraction, answers) -> str:
        parts = []
        for decision in decisions:
            if decision.why:
                parts.append(decision.why)
            if decision.rate_quote:
                parts.append(f"Exchange rate from the sheet: {decision.rate_quote}.")
        if fraction is not None and answers.get(Q_PERIOD):
            parts.append(f"Undated amounts: {fraction:.0%} placed in the stub from the reply.")
        parts.extend(assumptions[:3])
        return " ".join(parts)[:500]

    def _checks(self, splits, ready, stub_base, beyond_base, state, base_unit, questions, beyond_note):
        checks = []
        for split in splits:
            for miss in split.mismatches:
                checks.append(CheckResult(
                    id="cc:total", name="Order book rows add up to the sheet total", status="fail",
                    expected=miss["row_sum"], actual=miss["sheet_total"],
                    message=f"{miss['label']} differs by more than 0.5%.").model_dump())
                break
        if not any(c["id"] == "cc:total" for c in checks):
            checks.append(CheckResult(id="cc:total", name="Order book rows add up to the sheet total",
                                      status="pass").model_dump())
        if beyond_note:
            checks.append(CheckResult(id="cc:beyond", name="Revenue after the stub", status="warn",
                                      message=beyond_note).model_dump())
        elif ready:
            checks.append(CheckResult(id="cc:beyond", name="Revenue after the stub", status="pass",
                                      message="After the stub is within 20% of the order book.").model_dump())
        cr = _cr_stub(state)
        if ready and stub_base is not None and cr is not None:
            label = LABELS.get(base_unit, base_unit)
            if stub_base > cr:
                checks.append(CheckResult(
                    id="cc:vs_cr", name="Stub order book against customer-relationship revenue", status="fail",
                    expected=cr, actual=stub_base,
                    message="Customer-relationship revenue in the first period would be negative.").model_dump())
                questions.append(self._q(
                    Q_CR, "intangibles.customer_contracts.total_stub", False,
                    f"Signed revenue in the stub ({stub_base:,.2f} {label}) is greater than "
                    f"customer-relationship revenue in the stub ({cr:,.2f} {label}), so relationship "
                    "revenue in the first period would be negative."))
            else:
                checks.append(CheckResult(
                    id="cc:vs_cr", name="Stub order book against customer-relationship revenue",
                    status="pass").model_dump())
        else:
            checks.append(CheckResult(
                id="cc:vs_cr", name="Stub order book against customer-relationship revenue", status="warn",
                message="Customer-relationship stub revenue is a workbook formula and is not in the deal yet."
            ).model_dump())
        return checks

    def _sow(self, state, ctx, rows, decisions, valuation, deal_ccy, questions, notes) -> list[str]:
        if ctx.llm is None:
            return []
        files = [f for f in state.files if "client_data" in f.uses and f.kind in ("pdf", "word")]
        out_notes, facts = [], []
        fx = {deal_ccy: 1.0}
        for decision in decisions:
            if decision.fx is not None and decision.currency and decision.currency != deal_ccy:
                fx[decision.currency] = decision.fx
        seen = 0
        for record in files:
            if seen >= 20:
                break
            path = ctx.inputs.path(record.name)
            if not path.exists():
                continue
            try:
                from ppa.intake.doc_text import pages_of
                pages = pages_of(path, allow_ocr=False)
            except Exception:
                continue
            blob = record.original_name + "\n" + "\n".join(text for _, text in pages[:2])
            if not sow.is_sow_text(blob):
                continue
            seen += 1
            body = "\n".join(text for _, text in pages)[:8000]
            try:
                result = ctx.llm.complete(LLMRequest(
                    agent=self.name, purpose=f"sow · {record.original_name}", role="mapping",
                    system_prompt_file=PROMPT, user_content=body, schema=SowExtract,
                    cwd=ctx.llm_dir(self.name, "sow")))
            except LLMError:
                out_notes.append(f"A statement of work in {record.original_name} was not read.")
                continue
            kept, rejected = sow.facts_from(result.data.items, pages, record.original_name)
            facts.extend(kept)
            if rejected:
                out_notes.append(f"A quote in {record.original_name} was not in the document and was left out.")
        flags = sow.flags_for(rows, facts, valuation, fx) if facts else []
        if flags:
            questions.append(self._q(
                Q_SOW, "intangibles.customer_contracts.rows", False,
                "These order-book rows do not agree with the statements of work. " + " ".join(flags[:10])))
        return out_notes

    def _payload(self, tables, decisions, rows, stub, checks, assumptions, beyond_note, sources,
                 reasoning, status, set_by, confidence, base_unit, deal_ccy, stub_base, beyond_base, ready):
        def val(value, unit):
            return Val(value=value, unit=unit, currency=deal_ccy, status=status, set_by=set_by,
                       sources=sources, confidence=confidence, reasoning=reasoning or None).model_dump()

        b32 = to_thousands(stub_base, base_unit) if ready and stub_base is not None else None
        first = tables[0]
        rate = next((d.fx for d in decisions if d.fx not in (None, 1.0)), None)
        return {
            "source": {
                "file": first.file, "sheet": first.sheet, "header_row": first.header_row,
                "columns": {c.role: c.letter for c in first.columns if c.role != "other"},
                "unit": first.unit, "currency": deal_ccy, "rate": rate,
                "files": [t.file for t in tables],
            },
            "rows": rows,
            "stub": {"start": stub.start.isoformat(), "end": stub.end.isoformat(), "days": (stub.end - stub.start).days + 1},
            "total_stub": val(stub_base if ready else None, base_unit),
            "total_beyond_stub": val(beyond_base if ready else None, base_unit),
            "b32_thousands": val(b32, "thousand"),
            "checks": checks,
            "assumptions": assumptions,
            "beyond_note": beyond_note,
        }

    def _none(self, answer: str, stub, base_unit, deal_ccy) -> dict:
        source = SourceRef(file="answer", quote=answer[:200])
        reasoning = "The consultant answered that there is no signed order book."

        def val(value, unit):
            return Val(value=value, unit=unit, currency=deal_ccy, status="filled", set_by=self.name,
                       sources=[source], confidence="high", reasoning=reasoning).model_dump()

        return {
            "source": {"file": "answer", "sheet": None, "header_row": None, "columns": {},
                       "unit": base_unit, "currency": deal_ccy, "rate": None, "files": []},
            "rows": [],
            "stub": {"start": stub.start.isoformat(), "end": stub.end.isoformat(),
                     "days": (stub.end - stub.start).days + 1},
            "total_stub": val(0.0, base_unit),
            "total_beyond_stub": val(0.0, base_unit),
            "b32_thousands": val(0.0, "thousand"),
            "checks": [CheckResult(id="cc:none", name="No order book", status="pass",
                                   message="The consultant answered none.").model_dump()],
            "assumptions": [],
            "beyond_note": None,
        }

    def _q(self, qid, path, blocking, text, options=None) -> Question:
        return Question(id=qid, agent=self.name, field_path=path, text=text, blocking=blocking, options=options)

    @staticmethod
    def _ask(questions: list[Question], question: Question) -> None:
        if not any(q.id == question.id for q in questions):
            questions.append(question)


class _Decision:
    def __init__(self, table, unit, fx, fx_status, inferred, why, rate_quote, currency):
        self.table, self.unit, self.fx = table, unit, fx
        self.fx_status, self.inferred, self.why = fx_status, inferred, why
        self.rate_quote, self.currency = rate_quote, currency


def _books(state: DealState) -> list[tuple]:
    wanted: dict[str, list[str]] = {}
    for item in (state.supporting or {}).get("order_book") or []:
        key = item.get("stored_as") or item.get("file")
        if key and item.get("sheet"):
            wanted.setdefault(key, []).append(item["sheet"])
    out = []
    for record in state.files:
        if record.kind not in ("excel", "csv"):
            continue
        classified = [s.name for s in record.sheets if s.classification == "order_book" and not s.hidden]
        if "order_book" in record.uses:
            out.append((record, classified or None))
        elif record.uses & {"client_data", "customer_list"}:
            names = classified + [n for n in wanted.get(record.name, []) if n not in classified]
            if names:
                out.append((record, names))
    return out


def _last_revenue(state: DealState) -> float | None:
    totals: dict[int, float] = {}
    for fid in REVENUE_IDS:
        for period, val in (state.financials.historicals.get(fid) or {}).items():
            number = _num(val)
            parsed = parse_period(str(period))
            if number is None or parsed is None:
                continue
            totals[parsed.fy] = totals.get(parsed.fy, 0.0) + number
    if not totals:
        return None
    return totals[max(totals)]


def _cr_stub(state: DealState) -> float | None:
    cr = (state.intangibles or {}).get("customer_relationships") or {}
    for key in ("stub_revenue", "cr_d73"):
        raw = cr.get(key)
        if isinstance(raw, bool) or raw is None:
            continue
        if isinstance(raw, (int, float)):
            return float(raw)
        number = _num(raw)
        if number is not None:
            return number
    return None


def _cell(value) -> str:
    if value is None:
        return ""
    return str(value).strip()


def _preview(grid) -> str:
    lines = []
    for i, row in enumerate(grid[:12], 1):
        bits = [f"{get_column_letter(c)}:{_cell(v)[:40]}" for c, v in enumerate(row[:8], 1) if _cell(v)]
        if bits:
            lines.append(f"row {i} | " + " | ".join(bits))
    return "\n".join(lines)
