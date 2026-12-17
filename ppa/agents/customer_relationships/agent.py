"""Customer Attrition & Customer Relationships (CR) agent.

Customer-wise revenue (any layout) -> clean customer table, duplicate-name merges, base year, and the
inputs of GT's Attrition sheet; the CR sheet then values customer relationships by GT's own formulas
(multi-period excess earnings method) from Inputs_v2 C149-C151, which read Attrition.

Pipeline (deterministic first, model only where rules run out):
  1. find   files tagged customer_list, and client_data sheets Data Entry classified as customer_list
  2. save   byte copy + sidecar before parsing
  3. read   wide / long / one sheet per year (ppa.intake.customers); model layout guess only if rules fail
  4. unit   caption in the file, else read from the size of the figures, with a question. The file's unit need
            not be the financial statements' (crore here, million there): everything is converted
  5. names  exact after normalising, or the same name with a branch / location added -> merged; close
            pairs -> consultant; the model judges only genuinely ambiguous pairs, with their revenue by year,
            once per client (verdicts cached); a model "same" is only ever a suggestion; group companies and
            other countries never merged
  6. stats  what the Attrition formulas will show, recomputed in Python for checks and questions only
The agent reads the customer file alone and never waits for Data Entry. How much of reported revenue the file
covers is worked out separately, once both are there (see coverage.py).
The workbook is written after the run by ppa.excel.attrition_cr.export_model (runner), from
`intangibles.customer_relationships.workbook_inputs`. Order-book reading is not part of this agent
(CR!D9 deducts CC!D9 by formula; with no order book that is 0).
"""
from __future__ import annotations

import re
from collections import defaultdict
from pathlib import Path

from ppa.agents.base import Agent, AgentResult, RunContext
from ppa.agents.customer_relationships import tools
from ppa.agents.customer_relationships.schema import LayoutGuess, PairJudgement
from ppa.excel import attrition_cr
from ppa.intake.about import waiting
from ppa.intake import names as names_mod
from ppa.intake import reading, units
from ppa.state.models import CheckResult, DealState, Question, SourceRef, Val
from ppa.excel import cells as tc

# consultant-typed inputs, keyed by their address in GT's template (as read_overrides returns them)
_THRESHOLD = tc.cell("cr.lost_threshold")
_OVERRIDE = tc.cell("cr.attrition_override")
_SGA = tc.cell("cr.sga_not_required")

PROMPT = Path(__file__).with_name("prompt.md")
NAME = "customer_relationships"
MAX_YEARS = 15
PAIRS_PER_CALL = 40
AMBIG_KEEP = "Keep these as read"
AMBIG_FLIP = "Reverse them: read what was left out and leave out what was read"
UNIT_OPTIONS = [("INR", "₹ (absolute rupees)"), ("INR_thousand", "₹ thousand"), ("INR_lakh", "₹ lakh"),
                ("INR_crore", "₹ crore"), ("INR_mn", "₹ million"), ("USD_mn", "USD million")]


SKIP = object()          # a file the reading plan says is not customer revenue: left out, with the reason noted
REVIEW_USE, REVIEW_LEAVE = "Use it as read", "Leave this file out"


def _fye_month(state: DealState) -> int:
    m = re.match(r"\s*(\d{1,2})", state.deal.fiscal_year_end or "")
    return int(m.group(1)) if m and 1 <= int(m.group(1)) <= 12 else 3


def _drops(entity, years: list[int], threshold: float) -> bool:
    """The name has revenue in some year and none in a later one: on its own it would count as lost."""
    seen = False
    for y in sorted(years):
        v = entity.values.get(y) or 0.0
        if v > threshold:
            seen = True
        elif seen:
            return True
    return False


def _qid(*parts: str) -> str:
    return NAME + ":" + ":".join(re.sub(r"\s+", "_", str(p)) for p in parts)


_ONE_CELL = re.compile(r"^(?:(?P<sheet>.+)!)?\$?(?P<col>[A-Z]{1,3})\$?(?P<row>\d+)$")


def _links(r, scale: float) -> dict[int, list[list]]:
    """Fiscal year -> [[sheet, cell, factor to the deal's unit], ...]: the client cells whose sum is the figure, so
    Attrition can point at them. A year read from many rows of a long file (invoices) has no cell list: none."""
    out: dict[int, list[list]] = {}
    for y in r.values:
        if r.parts.get(y):
            out[y] = [[sh, cell, f * scale] for sh, cell, f in r.parts[y]]
            continue
        m = _ONE_CELL.match(str(r.cells.get(y) or ""))
        if m:
            out[y] = [[m["sheet"] or r.sheet, f"{m['col']}{m['row']}", scale]]
    return out


def _fy(y: int) -> str:
    return f"FY{y}"


def _option_id(answer: str) -> str | None:
    m = re.search(r"\[([A-Za-z0-9_]+)\]\s*$", answer.strip())
    return m.group(1) if m else None


def _pct(answer: str) -> float | None:
    m = re.search(r"-?\d+(?:\.\d+)?", answer or "")
    if not m:
        return None
    v = float(m.group())
    return v / 100 if ("%" in answer or v > 1) else v


def _number(answer: str) -> float | None:
    m = re.search(r"\d+(?:\.\d+)?", (answer or "").replace(",", ""))
    return float(m.group()) if m else None


def _chosen(answer: str | None, options: list[str]) -> str | None:
    """The option an answer picks, or None for free text: only an explicit option counts."""
    if not answer:
        return None
    a = re.sub(r"\s+", " ", answer).strip().casefold()
    for o in options:
        if a == re.sub(r"\s+", " ", o).strip().casefold():
            return o
    return None


class CustomerRelationshipsAgent(Agent):
    name = NAME
    title = "Customer Attrition & Relationships"
    phase = 2
    reads = ["files", "deal.base_unit"]
    writes = ["intangibles.customer_relationships"]
    required = []
    description = "Customer-wise revenue → merged customer list → GT's Attrition sheet and CR inputs."

    # ------------------------------------------------------------------ inputs
    def customer_sources(self, state: DealState, ctx: RunContext, notes: list[str],
                         questions: list[Question]) -> list[tuple]:
        """(FileRecord, sheets or None for the whole file, {sheet: what the table check found})."""
        out = []
        for f in state.files:
            if f.kind in ("excel", "csv") and f.uses & {"customer_list", "client_data"}:
                found = reading.customer_sheets(state, f, ctx, self.name, notes, questions)
                if found:
                    out.append((f, *found))
                elif f.role == "customer_list":
                    # uploaded as a customer list, but no sheet of it holds revenue by customer: said, never dropped quietly
                    qid = _qid("not_customer_revenue", f.name)
                    if not any(q.id == qid for q in state.questions if q.answer):
                        questions.append(Question(id=qid, agent=self.name, field_path="files", blocking=False,
                                                  text=f"{f.original_name} does not hold revenue by customer, so it "
                                                       "is not used for attrition."))
        own = reading.target_files(state, {f.name: (f.original_name, reading.company_of(checked.values()))
                                           for f, _, checked in out}, self.name, notes, questions)
        return [x for x in out if x[0].name in own]

    def precheck(self, state: DealState) -> str | None:
        return None                                   # missing inputs become questions in run()

    # ------------------------------------------------------------------ run
    def run(self, state: DealState, ctx: RunContext) -> AgentResult:
        base_unit = state.deal.base_unit or "INR_mn"
        ulabel = units.LABELS.get(base_unit, base_unit)
        answers = {q.id: q.answer for q in state.questions if q.answer}
        questions: list[Question] = []
        notes: list[str] = []
        prev = (state.intangibles or {}).get(NAME) or {}

        self._planned: set[str] = set()              # files the model's reading plan was asked about
        self._plan_problems: dict[str, list[str]] = {}
        self._pooled: dict[str, set[str]] = {}         # file -> labels of rows standing for many buyers
        sources = self.customer_sources(state, ctx, notes, questions)
        if not sources and questions:          # a file is held: the question about it is the one to answer
            return AgentResult(questions=questions, notes=notes, stopped=True)
        if not sources:
            questions.append(Question(
                id=_qid("no_customer_file"), agent=self.name, field_path="files", blocking=True,
                text="No customer-wise revenue file was found. Upload customer revenue by year (Excel or CSV) "
                     "and tag it as a customer list." + waiting(state)))
            return AgentResult(questions=questions, notes=["No customer revenue file."])
        overrides = self._overrides(state, ctx)
        threshold = float(overrides.get(_THRESHOLD, 0) or 0)
        rule = attrition_cr.lost_rule()

        # 1-4. save, read, unit
        rows: list[dict] = []
        file_info: list[dict] = []
        dropped: list[dict] = []
        blocked_by_model = False
        for f, sheets, checked in sources:
            skips = reading.customer_skips(checked)
            path = ctx.inputs.path(f.name)
            if not path.exists():
                notes.append(f"{f.original_name}: file missing from the upload folder.")
                continue
            raw_copy = tools.save_raw(path, ctx.outputs, f.original_name, sheets, f.uploaded_at)
            try:
                fx_q = _qid("fx", f.name)
                fx_rate = _number(answers.get(fx_q) or "")
                home = base_unit.split("_")[0]
                amb_q = _qid("reading", f.name, tools.file_digest(path))
                flip = _chosen(answers.get(amb_q), [AMBIG_KEEP, AMBIG_FLIP]) == AMBIG_FLIP
                read = self._read_by_plan(state, ctx, path, f, answers, notes, questions)
                if read is SKIP:
                    continue
                if read is None:
                    read = tools.read_customer_file(path, f.original_name, sheets=sheets, home=home, fx=fx_rate, **skips)
                    if where := reading.unchecked_columns(checked, read):
                        hold_q = reading.question_id("columns", f.name, tools.file_digest(path))
                        if answers.get(hold_q) != reading.USE:
                            notes.append(f"{f.original_name}: not used: it is not clear that {', '.join(where)} holds amounts.")
                            if hold_q not in answers:
                                questions.append(Question(
                                    id=hold_q, agent=self.name, field_path="files", blocking=False,
                                    options=[reading.USE, reading.LEAVE],
                                    text=f"{f.original_name} was not used: it is not clear that {', '.join(where)} holds "
                                         "sales amounts. Use it?"))
                            continue
                    if read.amount_options:       # two amounts a year, and the file does not say which is net of tax
                        col_q = _qid("amount_column", f.name, tools.file_digest(path))
                        options = [f"{h} ({x:,.2f})" for h, x in read.amount_options]
                        if answers.get(col_q) in options:
                            skips["amount_column"] = options.index(answers[col_q])
                            read = tools.read_customer_file(path, f.original_name, sheets=sheets, home=home, fx=fx_rate, **skips)
                        else:
                            questions.append(Question(
                                id=col_q, agent=self.name, field_path="files", blocking=False, options=options,
                                text=f"{f.original_name} gives more than one amount a year. Which column is revenue net "
                                     "of tax? The first is used until you answer."))
                    if flip and any(a["row"] is None for a in read.ambiguous):
                        first = read
                        read = tools.read_customer_file(
                            path, f.original_name, sheets=sheets, home=home, fx=fx_rate, **skips,
                            include_sheets={a["sheet"] for a in first.ambiguous if a["row"] is None and a["default"] == "excluded"},
                            exclude_sheets={a["sheet"] for a in first.ambiguous if a["row"] is None and a["default"] == "kept"})
                        read.ambiguous = first.ambiguous
            except Exception as exc:                           # one unreadable file must not sink the run
                notes.append(f"Could not read {f.original_name}: {type(exc).__name__}: {exc}")
                continue
            self._reading_decisions(read, f, amb_q, flip, notes, questions)
            if read.no_rate:                  # rows in another currency with no rate in the file: left out
                questions.append(Question(
                    id=fx_q, agent=self.name, field_path="files", blocking=False,
                    text=f"{f.original_name} is in {', '.join(read.no_rate)}, but the deal is in {ulabel}. What "
                         f"exchange rate should convert it (rupees per one unit of the file's currency)?"))
            if not read.found and f.name not in self._planned:
                read, failed = self._layout_by_model(ctx, path, f.original_name, notes)
                blocked_by_model |= failed
            if read is None or not read.found:
                found_wrong = self._plan_problems.get(f.name)
                questions.append(Question(
                    id=_qid("layout", f.name), agent=self.name, field_path="files", blocking=True,
                    text=(f"{f.original_name} could not be read as customer revenue: "
                          + "; ".join(found_wrong[:4]) + ". Which sheets hold revenue by customer, and which "
                          "columns hold the customer name and the revenue?") if found_wrong else
                         (f"Customer names and yearly revenue could not be located in {f.original_name}. "
                          f"Which sheet holds them, and which columns hold the customer name and each "
                          f"year's revenue?")))
                continue
            unit, basis = read.unit, read.unit_basis
            if unit and unit.split("_")[0] != base_unit.split("_")[0]:
                qid = _qid("fx", f.name)
                rate = _number(answers.get(qid, "")) if answers.get(qid) else None
                if not rate:
                    questions.append(Question(
                        id=qid, agent=self.name, field_path="files", blocking=True,
                        text=f"{f.original_name} is in {units.LABELS.get(unit, unit)}, but the deal is in "
                             f"{ulabel}. What exchange rate should convert it (rupees per one unit of the "
                             f"file's currency)?"))
                    continue
            if not unit:
                qid = _qid("unit", f.name)
                if answers.get(qid) and _option_id(answers[qid]):
                    unit, basis = _option_id(answers[qid]), "consultant's answer"
                else:
                    unit, basis = ((base_unit.split("_")[0], "assumed from the size of the figures")
                                   if tools.looks_absolute(read.rows) else (base_unit, "assumed: no caption"))
                    questions.append(Question(
                        id=qid, agent=self.name, field_path="files", blocking=False,
                        text=f"No unit is stated in {f.original_name}. The figures were taken as "
                             f"{units.LABELS.get(unit, unit)}. Which unit are they in?",
                        options=[f"{lab} [{code}]" for code, lab in UNIT_OPTIONS]))
            if unit.split("_")[0] != base_unit.split("_")[0]:
                fx = _number(answers.get(_qid("fx", f.name), "")) or 1.0     # rupees per one unit of currency
                conv = lambda v, u=unit, fx=fx: v * units.FACTORS[u] * fx / units.FACTORS[base_unit]
            else:
                conv = lambda v, u=unit: units.convert(v, u, base_unit)
            file_info.append({"file": f.original_name, "stored_as": f.name, "sheets": sheets, "layout": read.layout,
                              "part_year": [{**st, "values": {k: conv(v) for k, v in st["values"].items()}}
                                            for st in getattr(read, "stubs", [])],
                              "unit": unit, "unit_basis": basis, "raw_copy": raw_copy,
                              "rows": len(read.rows), "years": read.years, "blank_rows": read.blank_rows})
            notes.extend(read.notes)
            dropped += [{"file": d.file, "sheet": d.sheet, "row": d.row, "label": d.label, "reason": d.reason}
                        for d in read.dropped]
            file_info[-1]["digest"] = tools.file_digest(path)
            scale = conv(1.0)
            for r in read.rows:
                rows.append({"name_in_file": r.name, "file": r.file, "sheet": r.sheet, "row": r.row,
                             "flag": r.flag, "ident": r.ident, "cells": r.cells, "n_rows": r.n_rows,
                             "values": {y: conv(v) for y, v in r.values.items()},
                             "stored": f.name, "links": _links(r, scale)})

        # a layout the model could not read leaves its own question about where the data sits; no extra gate
        if not rows:
            return AgentResult(questions=questions, notes=notes or ["No customer rows read."])

        # years: contiguous from the earliest (base year) to the latest
        all_years = sorted({y for r in rows for y in r["values"]})
        if len(all_years) > MAX_YEARS:
            notes.append(f"{len(all_years)} years of customer data; the latest {MAX_YEARS} are used.")
            all_years = all_years[-MAX_YEARS:]
        years = list(range(all_years[0], all_years[-1] + 1))
        gaps = [y for y in years if y not in all_years]
        if gaps:
            questions.append(Question(
                id=_qid("year_gap", *map(str, gaps)), agent=self.name, field_path="intangibles.customer_relationships.years",
                blocking=True,
                text=f"The customer file has no revenue for {', '.join(_fy(y) for y in gaps)}, between "
                     f"{_fy(years[0])} and {_fy(years[-1])}. Is a year missing from the file?"))
        if len(years) < 2:
            questions.append(Question(
                id=_qid("one_year"), agent=self.name, field_path="intangibles.customer_relationships.years",
                blocking=True,
                text=f"The customer file has revenue for one year only ({_fy(years[0])}), so attrition cannot be "
                     f"measured. Upload more years, or enter the attrition rate to use."))

        # 5. names
        for r in rows:
            r["name"], changed = names_mod.excel_safe_name(r["name_in_file"])
            if changed:
                notes.append(f"Customer name shown as text: '{r['name_in_file'][:60]}' -> '{r['name'][:60]}'.")
        merge_map, groups_note, merge_questions, judged_failed = self._merges(
            state, ctx, rows, years, threshold, answers, overrides, notes, ulabel)
        questions += merge_questions
        # name pairs the model could not judge are each asked; no extra gate question
        if groups_note:
            notes.append(groups_note)


        # 6. stats (checks only)
        wb_customers = [{"name": r["name"], "merge_into": r.get("merge_into"),
                         "values": {str(y): round(r["values"].get(y, 0.0), 6) for y in years},
                         **({"file": r["stored"], "links": {str(y): r["links"][y] for y in years if y in r["links"]}}
                            if r.get("links") else {})} for r in rows]
        override_rate = overrides.get(_OVERRIDE)
        stats = tools.python_stats(wb_customers, years, threshold, rule,
                                   float(override_rate) if isinstance(override_rate, (int, float)) else None) \
            if len(years) >= 2 else None

        # consultant inputs: the SG&A share (Inputs_v2!C148, read by CR!D94) is a variable input the consultant
        # sets in the workbook, not a question; order backlog belongs to the Customer Contracts agent.
        sga = overrides.get(_SGA)             # kept only when typed in the workbook

        checks = self._checks(rows, years, stats, merge_map)
        pooled = self._pooled_rows(rows, years)
        self._same_revenue(rows, years, questions, answers)
        state_out = self._state(rows, years, base_unit, threshold, rule, stats, checks, merge_map,
                                dropped, file_info, overrides, sga, wb_customers, prev)
        state_out["pooled"] = pooled
        notes.append(f"{len(rows)} customer rows from {len(file_info)} file(s), {len(years)} years "
                     f"({_fy(years[0])}-{_fy(years[-1])}); {len(dropped)} rows not read as customers (listed above); "
                     f"{sum(1 for m in merge_map if m['status'] in ('auto_exact', 'auto_location'))} names merged "
                     f"automatically, "
                     f"{sum(1 for m in merge_map if m['status'] == 'suggested')} merges await confirmation.")
        if stats:
            notes.append(f"Attrition (check only; the workbook computes it): average {stats['attrition_avg']:.2%}, "
                         f"rounded up {stats['attrition_rounded']:.0%}, renewal probability "
                         f"{stats['renewal_probability']:.0%}.")
        return AgentResult(updates={"intangibles.customer_relationships": state_out}, questions=questions,
                           notes=notes)

    # ------------------------------------------------------------------ model: reading plan, then review
    POOLED_DIP = 0.25        # a pooled row that falls by more than this from one year to the next is flagged
    NAMED_MULTIPLE = 4.0     # named customers' revenue should be at least this multiple of the pooled rows'

    def _pooled_rows(self, rows: list[dict], years: list[int]) -> dict:
        """Rows the reading plan marks as many buyers under one heading. They stay in the attrition table; they are
        flagged for review when they fall sharply (attrition hidden inside the bucket), or when they are too large
        next to the named customers for that not to matter."""
        pooled = [r for r in rows if names_mod.normalise(r["name_in_file"]) in self._pooled.get(r["file"], set())]
        if not pooled:
            return {}
        named = [r for r in rows if r not in pooled]
        dips = []
        for r in pooled:
            for a, b in zip(years, years[1:]):
                va, vb = r["values"].get(a) or 0.0, r["values"].get(b) or 0.0
                if va > 0 and vb < (1 - self.POOLED_DIP) * va:
                    dips.append({"label": r["name_in_file"], "from": a, "to": b, "change": round(vb / va - 1, 4)})
                    break
        base = years[0]
        p_base = sum(r["values"].get(base) or 0.0 for r in pooled)
        n_base = sum(r["values"].get(base) or 0.0 for r in named)
        small = p_base == 0 or n_base >= self.NAMED_MULTIPLE * p_base
        return {"labels": [r["name_in_file"] for r in pooled], "base_year": base, "pooled": p_base, "named": n_base,
                "dips": dips, "flag": bool(dips) or not small}

    def _same_revenue(self, rows: list[dict], years: list[int], questions: list[Question], answers: dict) -> None:
        """Two files whose yearly totals agree describe the same revenue twice (cut two ways): asked, not added."""
        totals: dict[str, dict[int, float]] = defaultdict(lambda: defaultdict(float))
        for r in rows:
            for y, v in r["values"].items():
                totals[r["file"]][y] += v or 0.0
        files = sorted(totals)
        for i, a in enumerate(files):
            for b in files[i + 1:]:
                same = [y for y in years if totals[a].get(y) and totals[b].get(y)
                        and abs(totals[a][y] - totals[b][y]) <= 0.01 * max(abs(totals[a][y]), abs(totals[b][y]))]
                if same:
                    qid = _qid("same_revenue", a, b)
                    if qid not in answers:
                        questions.append(Question(
                            id=qid, agent=self.name, field_path="files", blocking=False, options=[a, b],
                            text=f"{a} and {b} have the same total revenue for {', '.join(_fy(y) for y in same)}. "
                                 "Which one should attrition use?"))

    def _read_by_plan(self, state, ctx, path: Path, f, answers: dict, notes: list[str], questions: list[Question]):
        """The model reads the file first and says how; code reads the figures that way and checks them; a second
        model call looks for what the reading got wrong. Returns a CustomerRead, SKIP for a file that is not
        customer revenue, or None to fall back to the rules (no model, a failed call, or figures that do not
        check)."""
        from ppa import config
        from ppa.intake import customer_plan as cp
        from ppa.llm.provider import LLMError
        from ppa.state import store
        if ctx.llm is None or not config.flag("CUSTOMER_PLAN", True):
            return None
        self._planned.add(f.name)
        slug = re.sub(r"[^A-Za-z0-9]+", "_", f.original_name)[:50]
        cache = store.deal_dir(state.deal.id) / "customer_plans"
        try:
            plan = cp.plan_file(ctx.llm, self.name, path, f.original_name, ctx.llm_dir(self.name, "plan_" + slug), cache)
        except LLMError as exc:                                # includes policy denials and usage limits
            notes.append(f"{f.original_name}: the reading plan could not be made ({exc}); read by the rules.")
            self._planned.discard(f.name)
            return None
        self._pooled[f.original_name] = {names_mod.normalise(x) for sh in plan.sheets for x in sh.pooled_labels}
        applied = cp.apply_plan(plan, path, f.original_name, _fye_month(state))
        if plan.content != "customer_revenue":
            notes.extend(applied.read.notes)
            return SKIP
        problems = cp.check_plan(plan, path, applied)
        if problems or not applied.read.found:
            said = [f"{p.sheet + ' ' if p.sheet else ''}{'row ' + str(p.row) + ': ' if p.row else ''}{p.what}"
                    for p in problems] or ["no customer rows were found"]
            self._plan_problems[f.name] = said
            notes.append(f"{f.original_name}: the reading plan did not check ({'; '.join(said[:6])}); read by the rules.")
            return None
        read = applied.read
        read.stubs = applied.stubs
        notes.append(cp.summary(plan, applied))
        try:
            found = cp.review(ctx.llm, self.name, path, f.original_name, plan, applied,
                              ctx.llm_dir(self.name, "review_" + slug), cache)
        except LLMError as exc:
            notes.append(f"{f.original_name}: the second look at the reading did not complete ({exc}).")
            return read
        if found.problems:
            said = [cp.said(p) for p in found.problems]
            qid = _qid("review", f.name, cp.digest(path))
            if answers.get(qid) == REVIEW_LEAVE:
                notes.append(f"{f.original_name}: left out on your answer.")
                return SKIP
            notes.append(f"{f.original_name}: the second look found: " + "; ".join(said[:10]))
            if qid not in answers:
                questions.append(Question(
                    id=qid, agent=self.name, field_path="files", blocking=False,
                    options=[REVIEW_USE, REVIEW_LEAVE],
                    text=f"Check how {f.original_name} was read: " + "; ".join(said[:5])
                         + ". It is used as read until you answer."))
        return read

    # ------------------------------------------------------------------ model: layout
    def _layout_by_model(self, ctx, path: Path, original: str, notes: list[str]):
        from ppa.llm.provider import LLMError, LLMRequest
        if ctx.llm is None:
            notes.append(f"{original}: layout not recognised and no model is configured.")
            return None, False
        try:
            res = ctx.llm.complete(LLMRequest(
                agent=self.name, purpose=f"layout · {original}", role="mapping", system_prompt_file=PROMPT,
                user_content=f"File: {original}\n\n" + tools.preview_text(path), schema=LayoutGuess,
                cwd=ctx.llm_dir(self.name, "layout_" + re.sub(r"[^A-Za-z0-9]+", "_", original)[:50])))
        except LLMError as exc:                                # includes policy denials and usage limits
            notes.append(f"Model call for the layout of {original} failed: {exc}")
            return None, True
        g = res.data
        read = tools.read_with_guess(path, original, g.sheet, g.header_row, g.customer_col, g.year_cols)
        if read.found:
            notes.append(f"{original}: layout read from the model's proposal (sheet {g.sheet}, header row "
                         f"{g.header_row}); checked by parsing the year headers.")
        return read, False

    # ------------------------------------------------------------------ merges
    @staticmethod
    def _display(name: str) -> str:
        """A cleaned form of a name for the merged customer: spaces collapsed, M/s dropped."""
        t = re.sub(r"\s+", " ", name or "").strip()
        t = re.sub(r"^(?:m\s*/\s*s\.?|messrs\.?)\s*", "", t, flags=re.I).strip(" ,.-")
        return names_mod.excel_safe_name(t)[0] if t else name

    def _canonical(self, members: list[dict]) -> str:
        """The merged customer's name: the cleaned form carried by the most rows (invoices in a long file),
        then by the most revenue; branch and location suffixes set aside."""
        # a note such as "(acquired - see X)" is not a name to show
        members = [m for m in members if not names_mod.points_to(m["name"])] or members
        score: dict[str, list] = {}
        for r in members:
            d = self._display(r.get("base") or r["name"])
            k = d.casefold()
            e = score.setdefault(k, [0, 0.0, d])
            e[0] += r.get("n_rows") or 1
            e[1] += sum(abs(v) for v in r["values"].values())
        return max(score.values(), key=lambda e: (e[0], e[1], -len(e[2])))[2]

    def _merges(self, state, ctx, rows, years, threshold, answers, overrides, notes, ulabel):
        uf = names_mod.UnionFind()
        members: dict[str, set[str]] = defaultdict(set)
        client = state.deal.client or state.deal.id

        def join(a: str, b: str) -> str | None:
            """Merge two groups unless that would put an excluded pair (group companies, other countries,
            other company forms) into one customer. Returns the reason it refused."""
            ra, rb = uf.find(a), uf.find(b)
            if ra == rb:
                return None
            for x in members[ra] | {ra}:
                for y in members[rb] | {rb}:
                    why = names_mod.exclusion(x.split(), y.split())
                    if why and not (x.startswith("adjustment line") or y.startswith("adjustment line")):
                        return f"{x} / {y}: {why}"
            uf.union(a, b)
            r = uf.find(a)
            members[r] |= members.pop(ra, set()) | members.pop(rb, set()) | {ra, rb}
            return None
        memory = tools.load_merge_map(client)
        mem_conf = {tuple(sorted(x)) for x in memory["confirmed"]}
        mem_rej = {tuple(sorted(x)) for x in memory["rejected"]}
        verdicts = tools.load_verdicts(client)
        merge_map: list[dict] = []
        questions: list[Question] = []

        # entities: one per compact key (case, punctuation, suffixes, abbreviations and spacing removed);
        # a branch or location suffix is set aside when the rest of the name is another row's name or another
        # branch's base. Credit-note lines stand alone (never compared).
        full_keys = {names_mod.compact(names_mod.normalise(r["name_in_file"])) for r in rows if not r["flag"]}
        bases: dict[str, int] = defaultdict(int)
        for r in rows:
            r["loc"] = None if r["flag"] else names_mod.location_split(r["name_in_file"])
            if r["loc"] and names_mod.separated(r["name_in_file"]):
                bases[names_mod.compact(names_mod.normalise(r["loc"][0]))] += 1
        ents: dict[str, names_mod.Entity] = {}
        # one customer whose company form or country is written differently from year to year
        over_time = names_mod.same_over_time([(r["name_in_file"], r["values"]) for r in rows if not r["flag"]])
        for i, r in enumerate(rows):
            key = names_mod.normalise(r["name_in_file"]) or f"row{i}"
            if not r["flag"] and r["name_in_file"] in over_time:
                key, r["loc"] = over_time[r["name_in_file"]], None
            elif r["loc"]:
                bkey = names_mod.normalise(r["loc"][0])
                ck = names_mod.compact(bkey)
                # merged automatically only when the rest of the name is a customer name of two words or more
                # that the file also carries on its own, or that two or more separated branches share
                # ("Hotel Pune" and "Hotel Mumbai" are not one customer called "Hotel")
                if len(bkey.split()) >= 2 and (ck in full_keys or
                                               (bases[ck] >= 2 and names_mod.separated(r["name_in_file"]))):
                    key, r["base"] = bkey, r["loc"][0]
                else:
                    r["loc"] = None
            if r["flag"]:
                key = f"adjustment line {i}: {key}"
            ck = key if r["flag"] else names_mod.compact(key)
            e = ents.get(ck)
            if e is None:
                e = ents[ck] = names_mod.Entity(key, [], {}, r.get("ident"))
            r["key"] = e.key
            if r["name"] not in e.names:
                e.names.append(r["name"])
            for y, v in r["values"].items():
                e.values[y] = e.values.get(y, 0.0) + v
            uf.find(e.key)
        by_key = {e.key: e for e in ents.values()}
        for e in ents.values():
            first = e.names[0]
            for n in e.names[1:]:
                if n == first:
                    continue
                loc = next((r["loc"] for r in rows if r["name"] in (n, first) and r.get("key") == e.key and r["loc"]), None)
                merge_map.append({"a": first, "b": n, "key_a": e.key, "key_b": e.key, "score": 1.0,
                                  "status": "auto_location" if loc else "auto_exact",
                                  "reason": ("the same name with a branch or location added (" + loc[1] + ")") if loc
                                  else "the same name apart from company form or country, never in the same year"
                                  if any(r["name"] == n and r["name_in_file"] in over_time for r in rows)
                                  else "identical after removing case, punctuation, spacing, legal suffixes and M/s"})

        # consultant-typed merges in an uploaded model (column C)
        by_name = {r["name"].lower(): r["key"] for r in rows}
        for b, c in (overrides.get("merges") or {}).items():
            ka, kb = by_name.get(str(b).lower()), by_name.get(str(c).lower())
            if ka and kb and ka != kb:
                why = join(ka, kb)
                if why:
                    notes.append(f"Merge typed in the workbook not applied ({why}).")
                    continue
                merge_map.append({"a": c, "b": b, "key_a": kb, "key_b": ka, "score": None, "status": "overridden",
                                  "reason": "merge typed by the consultant in the workbook"})

        comparable = [e for e in ents.values() if not e.key.startswith("adjustment line")]
        pairs = tools.candidate_pairs(comparable, threshold)
        review: list = []
        new_conf, new_rej = set(), set()
        for p in pairs:
            k = (p.a, p.b)
            rec = {"a": by_key[p.a].names[0], "b": by_key[p.b].names[0], "key_a": p.a, "key_b": p.b,
                   "score": p.score, "similarity": p.sim, "reason": "; ".join(p.reasons)}
            qid = _qid("merge", f"{p.a}|{p.b}")
            ans = answers.get(qid)
            if p.band == "excluded":
                merge_map.append(rec | {"status": "excluded"})
                continue
            verdict = None
            if ans:
                a_ = re.sub(r"\s+", " ", ans).strip().casefold()
                verdict = ("same" if a_.startswith("same customer: merge into") else
                           "different" if a_ == "different customers: keep separate" else None)
                if verdict is None:
                    notes.append(f"The answer on {rec['a']} / {rec['b']} is not one of the options; the names stay "
                                 f"separate.")
            if verdict:
                if verdict == "same":
                    why = join(p.a, p.b)
                    if why:
                        notes.append(f"Confirmed merge of {rec['a']} and {rec['b']} not applied: it would join "
                                     f"{why}.")
                        merge_map.append(rec | {"status": "conflict", "conflict": why})
                        continue
                    new_conf.add(k)
                    merge_map.append(rec | {"status": "confirmed"})
                else:
                    new_rej.add(k)
                    merge_map.append(rec | {"status": "rejected"})
                continue
            if k in mem_rej:
                merge_map.append(rec | {"status": "rejected_previous"})
                continue
            if k in mem_conf:
                why = join(p.a, p.b)
                merge_map.append(rec | ({"status": "conflict", "conflict": why} if why else
                                        {"status": "confirmed_previous"}))
                continue
            if p.band in ("suggest", "review") and not (_drops(by_key[p.a], years, threshold)
                                                        or _drops(by_key[p.b], years, threshold)):
                # neither name falls to zero after having revenue: merging or not leaves attrition unchanged
                merge_map.append(rec | {"status": "no_effect"})
            elif p.band == "suggest":
                merge_map.append(rec | {"status": "suggested"})
            elif p.band == "review":
                review.append((p, rec))
            else:
                merge_map.append(rec | {"status": "ignored"})

        # the model judges only pairs it has not judged before for this client
        todo = [(p, rec) for p, rec in review if f"{p.a}|{p.b}" not in verdicts]
        judged_failed = False
        fresh: dict[str, dict] = {}
        for start in range(0, len(todo), PAIRS_PER_CALL):
            batch = todo[start:start + PAIRS_PER_CALL]
            got, failed = self._judge(ctx, batch, years, notes, start // PAIRS_PER_CALL, by_key, ulabel)
            judged_failed |= failed
            for i, (p, rec) in enumerate(batch, 1):
                v = got.get(i)
                if v:
                    fresh[f"{p.a}|{p.b}"] = {"verdict": v.verdict, "reason": v.reason}
        verdicts.update(fresh)
        tools.save_verdicts(client, fresh)
        if review:
            notes.append(f"{len(review)} name pair(s) needed judgement: {len(review) - len(todo)} answered from "
                         f"earlier judgements for this client, {len(fresh)} judged by the model now.")
        for p, rec in review:
            v = verdicts.get(f"{p.a}|{p.b}")
            if v is None:
                merge_map.append(rec | {"status": "suggested", "model": "not available"})
            elif v["verdict"] in ("same", "unsure"):
                # neither the code nor the model could settle an "unsure" pair: the consultant decides
                merge_map.append(rec | {"status": "suggested", "model": v["verdict"], "model_reason": v["reason"]})
            else:
                merge_map.append(rec | {"status": "model_" + v["verdict"], "model_reason": v["reason"]})
        tools.save_merge_map(client, new_conf, new_rej)

        # merged name per group: the most frequent, then highest-revenue cleaned form
        groups: dict[str, list[dict]] = defaultdict(list)
        for r in rows:
            groups[uf.find(r["key"])].append(r)
        canon: dict[str, str] = {}
        for g, mem in groups.items():
            canon[g] = self._canonical(mem) if len({m["name"] for m in mem}) > 1 else mem[0]["name"]
        for r in rows:
            c = canon[uf.find(r["key"])]
            r["merge_into"] = c if c.lower() != r["name"].lower() else None

        # questions for pending suggestions, ordered by block
        for m in sorted((x for x in merge_map if x["status"] == "suggested"), key=lambda x: (x["key_a"], x["key_b"])):
            ea, eb = by_key[m["key_a"]], by_key[m["key_b"]]
            target = self._canonical(groups[uf.find(m["key_a"])] + groups[uf.find(m["key_b"])])
            questions.append(Question(
                id=_qid("merge", f"{m['key_a']}|{m['key_b']}"), agent=self.name,
                field_path="intangibles.customer_relationships.merge_map", blocking=False,
                text=f"Are “{ea.names[0]}” and “{eb.names[0]}” the same customer?",
                options=[f"Same customer: merge into “{target}”", "Different customers: keep separate"],
                detail={"kind": "names", "unit": ulabel, "years": [_fy(y) for y in years], "into": target,
                        "names": [{"name": e.names[0], "values": [round(e.values.get(y, 0.0), 2) for y in years]}
                                  for e in (ea, eb)]}))
        n_auto = sum(1 for m in merge_map if m["status"] in ("auto_exact", "auto_location"))
        note = (f"{n_auto} customer name(s) merged automatically (identical after normalising, or the same name "
                f"with a branch or location added)." if n_auto else "")
        return merge_map, note, questions, judged_failed

    def _judge(self, ctx, batch, years, notes, n, by_key, ulabel):
        from ppa.llm.provider import LLMError, LLMRequest
        if ctx.llm is None:
            notes.append(f"{len(batch)} possible duplicate pair(s) need judgement and no model is configured.")
            return {}, True

        def rev(key):
            e = by_key[key]
            return ", ".join(f"{_fy(y)} {e.values.get(y, 0.0):,.2f}" for y in years)
        lines = []
        for i, (p, rec) in enumerate(batch, 1):
            lines.append(f"#{i} | {rec['a']} | {rec['b']} | revenue by year ({ulabel}): {rec['a']}: {rev(p.a)}; "
                         f"{rec['b']}: {rev(p.b)} | name similarity {p.sim:.2f} | evidence: "
                         f"{rec['reason'] or 'similar names'}")
        try:
            res = ctx.llm.complete(LLMRequest(
                agent=self.name, purpose=f"pairs · {len(batch)} name pairs", role="judgement",
                system_prompt_file=PROMPT, user_content="Name pairs from one client's customer list:\n" +
                "\n".join(lines), schema=PairJudgement, cwd=ctx.llm_dir(self.name, f"pairs_{n}")))
        except LLMError as exc:                                # usage limit, policy denial, bad output
            notes.append(f"Model call to judge {len(batch)} name pair(s) failed: {exc}")
            return {}, True
        return {v.pair: v for v in res.data.verdicts}, False

    # ------------------------------------------------------------------ helpers
    def _reading_decisions(self, read, f, qid: str, flipped: bool, notes: list[str], questions: list[Question]):
        """Record every row and sheet left out, with its evidence; apply the consultant's answer on the items
        the figures did not settle, and ask about them once per file."""
        if read.dropped:
            items = [f"row {d.row}{(' ‘' + d.label[:50] + '’') if d.label else ''}"
                     f"{(' (' + d.sheet + ')') if d.sheet else ''}: {d.reason}" for d in read.dropped]
            more = f"; and {len(items) - 40} more" if len(items) > 40 else ""
            notes.append(f"{f.original_name}: rows not read as customers: " + "; ".join(items[:40]) + more + ".")
        if not read.ambiguous:
            return
        if flipped:
            kept = {(a["sheet"], a["row"]) for a in read.ambiguous if a["default"] == "kept" and a["row"]}
            read.rows = [r for r in read.rows if (r.sheet, r.row) not in kept] + read.held
            notes.append(f"{f.original_name}: the consultant reversed the reading of {len(read.ambiguous)} "
                         f"item(s) the figures did not settle.")
            return
        notes.append(f"{f.original_name}: not settled by the figures, read as shown pending the consultant: " +
                     "; ".join(self._ambig_item(a) for a in read.ambiguous) + ".")
        questions.append(Question(
            id=qid, agent=self.name, field_path="intangibles.customer_relationships.customers", blocking=False,
            text=f"In {f.original_name}, the figures do not show whether these are customers: " +
                 "; ".join(self._ambig_item(a) for a in read.ambiguous[:15]) +
                 (f"; and {len(read.ambiguous) - 15} more" if len(read.ambiguous) > 15 else "") +
                 ". Keep them as read?",
            options=[AMBIG_KEEP, AMBIG_FLIP]))

    @staticmethod
    def _ambig_item(a: dict) -> str:
        what = (f"sheet ‘{a['sheet']}’" if a["row"] is None else
                f"row {a['row']}{(' ‘' + a['label'][:50] + '’') if a['label'] else ''}")
        return f"{what} ({a['evidence']}): {'read' if a['default'] == 'kept' else 'left out'}"

    def _overrides(self, state: DealState, ctx: RunContext) -> dict:
        """Consultant-typed cells in a full model uploaded as the template (Inputs_v2, Attrition column C)."""
        for f in state.files:
            if f.role in ("template", "model") and f.kind == "excel" and ctx.inputs.path(f.name).exists():
                try:
                    o = attrition_cr.read_overrides(ctx.inputs.path(f.name))
                except Exception:
                    continue
                if o["inputs"] or o["merges"] or "top_n" in o:
                    return {**o["inputs"], "merges": o["merges"], "file": f.original_name,
                            **({"top_n": o["top_n"]} if "top_n" in o else {})}
        return {}

    @staticmethod
    def _checks(rows, years, stats, merge_map) -> list[dict]:
        out: list[CheckResult] = []
        if stats:
            for y in years:
                raw = sum(r["values"].get(y, 0.0) for r in rows)
                out.append(CheckResult(id=f"cr:conserve:{y}", name="Merging keeps total revenue", period=_fy(y),
                                       status="pass" if abs(stats["total"][y] - raw) <= 1e-6 * max(1, abs(raw)) else "fail",
                                       expected=raw, actual=stats["total"][y], diff=stats["total"][y] - raw))
            multi = [k for k, c in stats["lost_counts"].items() if c > 1]
            out.append(CheckResult(id="cr:lost_once", name="Each customer is lost at most once",
                                   status="fail" if multi else "pass", message=", ".join(multi[:10])))
            lost_total = sum(stats["lost"].values())
            base = stats["total"][years[0]]
            out.append(CheckResult(id="cr:lost_le_base", name="Lost revenue is at most base-year revenue",
                                   status="pass" if lost_total <= base + 1e-9 else "fail", expected=base,
                                   actual=lost_total))
            lay = attrition_cr.Layout(attrition_cr.size_for(len(rows)), len(years))
            widths = (lay.new(1) - lay.lost(1) - 1, lay.exist(1) - lay.new(1) - 1, lay.max_col() - lay.exist(1) + 1)
            out.append(CheckResult(id="cr:block_widths", name="Lost, new and existing blocks have years - 1 columns",
                                   status="pass" if widths == (len(years) - 1,) * 3 else "fail",
                                   expected=len(years) - 1, message=str(widths)))
        out.append(CheckResult(id="cr:pending_upstream", name="CR errors trace only to blank upstream inputs",
                               status="warn", message="Runs when the model file is recalculated."))
        return [c.model_dump() for c in out]

    def _state(self, rows, years, base_unit, threshold, rule, stats, checks, merge_map, dropped,
               file_info, overrides, sga, wb_customers, prev) -> dict:
        def val(v, unit=base_unit, period=None, sources=None, reasoning=None, status="filled", conf="high"):
            return Val(value=v, unit=unit, period=period, sources=sources or [], confidence=conf, status=status,
                       set_by=self.name, reasoning=reasoning).model_dump()

        def src(r, y):
            return SourceRef(file=r["file"], sheet=r["sheet"], cell=r["cells"].get(y) or (f"row {r['row']}" if r["row"] else None))
        customers = []
        for i, r in enumerate(rows, 1):
            customers.append({
                "row": i, "name": r["name"], "name_in_file": r["name_in_file"], "merge_into": r.get("merge_into"),
                "flag": r["flag"], "source": {"file": r["file"], "sheet": r["sheet"], "row": r["row"]},
                "values": {str(y): val(round(r["values"].get(y, 0.0), 6), period=_fy(y),
                                       sources=[src(r, y)] if y in r["values"] else [],
                                       reasoning=None if y in r["values"] else "blank in the client file: 0")
                           for y in years}})
        why = "Python recomputation of the Attrition formulas, for checks; the workbook is the authority."
        # Exclusions are written by the analyst (customer names table), never by this agent: carry them over.
        exclusions = [dict(e) for e in (prev.get("exclusions") or []) if isinstance(e, dict) and e.get("name")]
        top_n = None
        if rule == "gt_top_n":
            top_n = overrides.get("top_n")
            if not isinstance(top_n, int):
                top_n = (prev.get("workbook_inputs") or {}).get("top_n")
            if not isinstance(top_n, int):
                top_n = attrition_cr.top_n_setting()
        if stats and (rule == "gt_top_n" or attrition_cr.excluded_names(exclusions)):
            # the rates as the workbook will show them: confirmed exclusions left out, top N applied.
            # `checks` (run earlier) stay on every customer read, so "merging keeps total revenue" still holds.
            kept, _ = attrition_cr.apply_exclusions(wb_customers, exclusions)
            ov = overrides.get(_OVERRIDE)
            stats = attrition_cr.python_stats(kept, years, threshold, rule,
                                              float(ov) if isinstance(ov, (int, float)) else None, top_n)
        out = {
            "customers": customers, "merge_map": merge_map, "years": years, "unit": base_unit,
            "base_year": val(years[0], unit=None, reasoning="earliest year in the customer data"),
            "threshold": val(threshold, status="overridden" if _THRESHOLD in overrides else "filled",
                             reasoning="revenue at or below which a customer counts as lost"),
            "lost_rule": rule, "checks": checks, "dropped": dropped, "files": file_info,
            "overrides": {k: v for k, v in overrides.items() if k != "merges"},
            "workbook_inputs": {"customers": wb_customers, "years": years, "lost_rule": rule, "sga_share": sga,
                                "top_n": top_n},
            "exclusions": exclusions,
        }
        if sga is not None:
            out["sga_share"] = val(sga, unit="%", status="overridden", reasoning="consultant's answer")
        if stats:
            out["lost"] = {str(y): val(stats["lost"][y], period=_fy(y), reasoning=why) for y in years[1:]}
            out["new"] = {str(y): val(stats["new"][y], period=_fy(y), reasoning=why) for y in years[1:]}
            out["existing"] = {str(y): val(stats["existing"][y], period=_fy(y), reasoning=why) for y in years}
            out["rates"] = {
                "attrition_pct": {str(y): val(v, unit="%", period=_fy(y), reasoning=why) for y, v in stats["attrition_pct"].items()},
                "attrition_avg": val(stats["attrition_avg"], unit="%", reasoning=why),
                "attrition_rounded": val(stats["attrition_rounded"], unit="%", reasoning=why),
                "attrition_used": val(stats["attrition_used"], unit="%", reasoning=why,
                                      status="overridden" if _OVERRIDE in overrides else "filled"),
                "renewal_probability": val(stats["renewal_probability"], unit="%", reasoning=why),
                "new_share_avg": val(stats["new_share_avg"], unit="%", reasoning=why),
                "new_share_rounded": val(stats["new_share_rounded"], unit="%", reasoning=why),
                "existing_growth": {str(y): val(v, unit="%", period=_fy(y), reasoning=why) for y, v in stats["existing_growth"].items()},
                "existing_growth_avg": val(stats["existing_growth_avg"], unit="%", reasoning=why),
            }
            if rule == "gt_top_n":
                out["top_customers"] = {
                    "n": top_n, "names": stats["top_customers"], "cut": stats["top_cut"],
                    "share": {str(y): val(v, unit="%", period=_fy(y), reasoning=why) for y, v in stats["top_share"].items()},
                    "others_base": val(stats["others_base"], period=_fy(years[0]), reasoning=why),
                    "attrition_avg_others": val(stats["attrition_avg_others"], unit="%", reasoning=why),
                }
        return out
