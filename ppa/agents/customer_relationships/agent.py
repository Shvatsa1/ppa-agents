"""Customer Attrition & Customer Relationships (CR) agent.

Customer-wise revenue (any layout) -> clean customer table, duplicate-name merges, base year, and the
inputs of GT's Attrition sheet; the CR sheet then values customer relationships by GT's own formulas
(multi-period excess earnings method) from Inputs_v2 C149-C151, which read Attrition.

Pipeline (deterministic first, model only where rules run out):
  1. find   files tagged customer_list, and client_data sheets Data Entry classified as customer_list
  2. save   byte copy + sidecar before parsing
  3. read   wide / long / one sheet per year (ppa.intake.customers); model layout guess only if rules fail
  4. unit   caption, else the unit that brings the total within 15% of FSA revenue, else a question
  5. names  exact after normalising, or the same name with a branch / location added -> merged; close
            pairs -> consultant; the model judges only genuinely ambiguous pairs, with their revenue by year,
            once per client (verdicts cached); a model "same" is only ever a suggestion; group companies and
            other countries never merged
  6. stats  what the Attrition formulas will show, recomputed in Python for checks and questions only
  7. tie    customer total vs FSA total revenue per year; > 9% apart -> blocking question that only an
            explicit option settles (accept the difference / a complete file will follow)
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
from ppa.intake import names as names_mod
from ppa.intake import units
from ppa.intake.periods import parse_period
from ppa.state.models import CheckResult, DealState, Question, SourceRef, Val

PROMPT = Path(__file__).with_name("prompt.md")
NAME = "customer_relationships"
TIE_TOLERANCE = 0.09
MAX_YEARS = 15
PAIRS_PER_CALL = 40
TIE_ACCEPT = "The customer file is complete: accept the difference"
TIE_REUPLOAD = "The customer file is incomplete: a complete file will be uploaded"
NONE_OK = "The years are labelled correctly: continue without this check"
NONE_FIX = "The years are wrong: a corrected file will be uploaded"
AMBIG_KEEP = "Keep these as read"
AMBIG_FLIP = "Reverse them: read what was left out and leave out what was read"
UNIT_OPTIONS = [("INR", "₹ (absolute rupees)"), ("INR_thousand", "₹ thousand"), ("INR_lakh", "₹ lakh"),
                ("INR_crore", "₹ crore"), ("INR_mn", "₹ million"), ("USD_mn", "USD million")]
REVENUE_IDS = ("revenue_from_operations", "revenue_segment_2", "revenue_segment_3")


def _qid(*parts: str) -> str:
    return NAME + ":" + ":".join(re.sub(r"\s+", "_", str(p)) for p in parts)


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


def _gated(answers: dict, base_qid: str, options: list[str], accept: str) -> tuple[bool, str]:
    """A blocking question that only one explicit option settles. Each answer that is not that option (another
    option, or free text, which the runner would otherwise take as unblocking) opens the next question in the
    chain base, base:2, base:3 ... Returns (settled, id of the question to ask next)."""
    k, last = 1, None
    while True:
        qid = base_qid if k == 1 else f"{base_qid}:{k}"
        if not answers.get(qid):
            break
        last, k = qid, k + 1
    if last and _chosen(answers[last], options) == accept:
        return True, last
    return False, (base_qid if k == 1 else f"{base_qid}:{k}")


def vishal_step_7(state: DealState) -> None:
    """Placeholder for the further step Vishal mentioned on the 8 December call and has not yet described
    (spec decision D8, open question Q6). It runs between duplicate merging and the workbook fill and
    does nothing until that step is defined."""
    return None


class CustomerRelationshipsAgent(Agent):
    name = NAME
    title = "Customer Attrition & Relationships"
    phase = 2
    reads = ["files", "financials", "supporting", "deal.base_unit"]
    writes = ["intangibles.customer_relationships"]
    required = ["financials", "supporting"]
    description = "Customer-wise revenue → merged customer list → GT's Attrition sheet and CR inputs."

    # ------------------------------------------------------------------ inputs
    @staticmethod
    def customer_sources(state: DealState) -> list[tuple[object, list[str] | None]]:
        """(FileRecord, sheets or None for the whole file)."""
        out = []
        for f in state.files:
            if f.kind not in ("excel", "csv"):
                continue
            if f.role == "customer_list":
                out.append((f, None))
            elif f.role == "client_data":
                sheets = [s.name for s in f.sheets if s.classification == "customer_list"]
                if sheets:
                    out.append((f, sheets))
        return out

    @staticmethod
    def fsa_revenue(state: DealState) -> dict[int, float]:
        """FSA total revenue (FSA-PL row 15 = the three revenue segments) per fiscal year, actuals."""
        out: dict[int, float] = {}
        for fid in REVENUE_IDS:
            for p, v in (state.financials.historicals.get(fid) or {}).items():
                if v is not None and v.value is not None:
                    pp = parse_period(p)
                    if pp:
                        out[pp.fy] = out.get(pp.fy, 0.0) + float(v.value)
        return out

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

        sources = self.customer_sources(state)
        if not sources:
            questions.append(Question(
                id=_qid("no_customer_file"), agent=self.name, field_path="files", blocking=True,
                text="No customer-wise revenue file was found. Upload customer revenue by year (Excel or CSV) "
                     "and tag it as a customer list."))
            return AgentResult(questions=questions, notes=["No customer revenue file."])
        fsa = self.fsa_revenue(state)
        if not fsa:
            questions.append(Question(
                id=_qid("no_fsa_revenue"), agent=self.name, field_path="financials", blocking=True,
                text="Total revenue from the financial statements is not available yet, so the customer file "
                     "cannot be checked against it. Run Data Entry on the financial statements first."))
            return AgentResult(questions=questions, notes=["No FSA total revenue."])

        overrides = self._overrides(state, ctx)
        threshold = float(overrides.get("C144", 0) or 0)
        rule = attrition_cr.lost_rule()

        # 1-4. save, read, unit
        rows: list[dict] = []
        file_info: list[dict] = []
        dropped: list[dict] = []
        blocked_by_model = False
        for f, sheets in sources:
            path = ctx.upload_dir / f.name
            if not path.exists():
                notes.append(f"{f.original_name}: file missing from the upload folder.")
                continue
            raw_copy = tools.save_raw(path, ctx.run_dir, f.original_name, sheets, f.uploaded_at)
            try:
                read = tools.read_customer_file(path, f.original_name, sheets=sheets)
                amb_q = _qid("reading", f.name, tools.file_digest(path))
                flip = _chosen(answers.get(amb_q), [AMBIG_KEEP, AMBIG_FLIP]) == AMBIG_FLIP
                if flip and any(a["row"] is None for a in read.ambiguous):
                    first = read
                    read = tools.read_customer_file(
                        path, f.original_name, sheets=sheets,
                        include_sheets={a["sheet"] for a in first.ambiguous if a["row"] is None and a["default"] == "excluded"},
                        exclude_sheets={a["sheet"] for a in first.ambiguous if a["row"] is None and a["default"] == "kept"})
                    read.ambiguous = first.ambiguous
            except Exception as exc:                           # one unreadable file must not sink the run
                notes.append(f"Could not read {f.original_name}: {type(exc).__name__}: {exc}")
                continue
            self._reading_decisions(read, f, amb_q, flip, notes, questions)
            if not read.found:
                read, failed = self._layout_by_model(ctx, path, f.original_name, notes)
                blocked_by_model |= failed
                if read is None or not read.found:
                    questions.append(Question(
                        id=_qid("layout", f.name), agent=self.name, field_path="files", blocking=True,
                        text=f"Customer names and yearly revenue could not be located in {f.original_name}. "
                             f"Which sheet holds them, and which columns hold the customer name and each "
                             f"year's revenue?"))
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
            totals = defaultdict(float)
            for r in read.rows:
                for y, v in r.values.items():
                    totals[y] += v
            if not unit:
                qid = _qid("unit", f.name)
                if answers.get(qid) and _option_id(answers[qid]):
                    unit, basis = _option_id(answers[qid]), "consultant's answer"
                else:
                    guess, ratio = tools.infer_unit(dict(totals), fsa, base_unit)
                    if guess:
                        unit, basis = guess, (f"no caption; the total matches financial statement revenue in "
                                              f"{units.LABELS.get(guess, guess)} (ratio {ratio:.3f})")
                    else:
                        unit, basis = base_unit, "assumed: no caption and no unit matches revenue"
                        questions.append(Question(
                            id=qid, agent=self.name, field_path="files", blocking=False,
                            text=f"No unit is stated in {f.original_name}, and no standard unit brings its total "
                                 f"close to revenue in the financial statements. The figures were taken as "
                                 f"{ulabel}. Which unit are they in?",
                            options=[f"{lab} [{code}]" for code, lab in UNIT_OPTIONS]))
            if unit.split("_")[0] != base_unit.split("_")[0]:
                fx = _number(answers.get(_qid("fx", f.name), "")) or 1.0     # rupees per one unit of currency
                conv = lambda v, u=unit, fx=fx: v * units.FACTORS[u] * fx / units.FACTORS[base_unit]
            else:
                conv = lambda v, u=unit: units.convert(v, u, base_unit)
            file_info.append({"file": f.original_name, "stored_as": f.name, "sheets": sheets, "layout": read.layout,
                              "unit": unit, "unit_basis": basis, "raw_copy": str(raw_copy.relative_to(ctx.run_dir)),
                              "rows": len(read.rows), "years": read.years, "blank_rows": read.blank_rows})
            notes.extend(read.notes)
            dropped += [{"file": d.file, "sheet": d.sheet, "row": d.row, "label": d.label, "reason": d.reason}
                        for d in read.dropped]
            file_info[-1]["digest"] = tools.file_digest(path)
            for r in read.rows:
                rows.append({"name_in_file": r.name, "file": r.file, "sheet": r.sheet, "row": r.row,
                             "flag": r.flag, "ident": r.ident, "cells": r.cells, "n_rows": r.n_rows,
                             "values": {y: conv(v) for y, v in r.values.items()}})

        if blocked_by_model:
            questions.append(self._model_failed_question("layout"))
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
        if judged_failed:
            questions.append(self._model_failed_question("pairs"))
        if groups_note:
            notes.append(groups_note)

        vishal_step_7(state)                                   # D8 placeholder

        # 6. stats (checks only)
        wb_customers = [{"name": r["name"], "merge_into": r.get("merge_into"),
                         "values": {str(y): round(r["values"].get(y, 0.0), 6) for y in years}} for r in rows]
        override_rate = overrides.get("C145")
        stats = tools.python_stats(wb_customers, years, threshold, rule,
                                   float(override_rate) if isinstance(override_rate, (int, float)) else None) \
            if len(years) >= 2 else None

        # 7. tie-out
        raw_total = {y: sum(r["values"].get(y, 0.0) for r in rows) for y in years}
        tie = []
        for y in years:
            if y in fsa:
                diff = raw_total[y] - fsa[y]
                pct = abs(diff) / abs(fsa[y]) if fsa[y] else float("inf")
                tie.append({"year": y, "customers": round(raw_total[y], 6), "fsa": round(fsa[y], 6),
                            "difference": round(diff, 6), "pct": round(pct, 6), "ok": pct <= TIE_TOLERANCE})
        bad = [t for t in tie if not t["ok"]]
        if bad:
            digest = "-".join(fi.get("digest", "") for fi in file_info)[:24]
            base_q = _qid("tie_out", *[str(t["year"]) for t in bad], digest)
            accepted, nxt = _gated(answers, base_q, [TIE_ACCEPT, TIE_REUPLOAD], TIE_ACCEPT)
            if accepted:
                notes.append("The consultant accepted the difference between customer revenue and financial "
                             "statement revenue in " + ", ".join(_fy(t["year"]) for t in bad) + ".")
            else:
                questions.append(Question(id=nxt, agent=self.name,
                                          field_path="intangibles.customer_relationships.tie_out", blocking=True,
                                          text=self._tie_text(bad, rows, years, ulabel, len(tie)),
                                          options=[TIE_ACCEPT, TIE_REUPLOAD]))
        elif tie:
            notes.append("Customer revenue agrees with financial statement revenue within 9% in " +
                         ", ".join(_fy(t["year"]) for t in tie) + ".")
        else:
            accepted, nxt = _gated(answers, _qid("tie_out_none"), [NONE_OK, NONE_FIX], NONE_OK)
            if not accepted:
                questions.append(Question(
                    id=nxt, agent=self.name, field_path="intangibles.customer_relationships.tie_out",
                    blocking=True,
                    text=f"None of the customer file's years ({_fy(years[0])}-{_fy(years[-1])}) match a year of "
                         f"revenue in the financial statements, so the customer total cannot be checked. Are the "
                         f"years labelled as fiscal years ending in March?", options=[NONE_OK, NONE_FIX]))

        # consultant inputs
        sga_q = _qid("sga_share")
        sga = overrides.get("C148")
        if sga is None and answers.get(sga_q):
            sga = _pct(answers[sga_q])
        if sga is None:
            questions.append(Question(
                id=sga_q, agent=self.name, field_path="intangibles.customer_relationships.sga_share", blocking=False,
                text="What share of selling and marketing expenses is not needed to serve existing customers? It "
                     "is used in the customer relationships valuation. Enter a percentage, for example 40%."))
        questions.append(Question(
            id=_qid("order_backlog"), agent=self.name, field_path="intangibles.customer_relationships", blocking=False,
            text="Is there contracted order backlog at the valuation date? Until an order book is provided, "
                 "customer relationships revenue is not reduced for backlog.",
            options=["No contracted backlog", "Yes, an order book will be provided"]))

        checks = self._checks(rows, years, stats, tie, merge_map)
        state_out = self._state(rows, years, base_unit, threshold, rule, stats, tie, checks, merge_map,
                                dropped, file_info, overrides, sga, wb_customers, prev)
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

    def _model_failed_question(self, what: str) -> Question:
        text = ("The automatic check of possible duplicate customer names did not complete. Each pair is listed "
                "as its own question; answer those, then answer this one to continue." if what == "pairs" else
                "The automatic reading of a customer file's layout did not complete. Answer the question about "
                "where the data sits, then answer this one to continue.")
        return Question(id=_qid("model_failed", what), agent=self.name,
                        field_path="intangibles.customer_relationships", blocking=True, text=text,
                        options=["Reviewed"])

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
        for i, r in enumerate(rows):
            key = names_mod.normalise(r["name_in_file"]) or f"row{i}"
            if r["loc"]:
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
            if p.band == "suggest":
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
        def fmt(e):
            return ", ".join(f"{_fy(y)} {e.values.get(y, 0.0):,.1f}" for y in years)
        for m in sorted((x for x in merge_map if x["status"] == "suggested"), key=lambda x: (x["key_a"], x["key_b"])):
            ea, eb = by_key[m["key_a"]], by_key[m["key_b"]]
            target = self._canonical(groups[uf.find(m["key_a"])] + groups[uf.find(m["key_b"])])
            questions.append(Question(
                id=_qid("merge", f"{m['key_a']}|{m['key_b']}"), agent=self.name,
                field_path="intangibles.customer_relationships.merge_map", blocking=False,
                text=f"Are “{ea.names[0]}” and “{eb.names[0]}” the same customer? Revenue in {ulabel}: "
                     f"{ea.names[0]}: {fmt(ea)}. {eb.names[0]}: {fmt(eb)}." +
                     (f" Why they were paired: {m['reason']}." if m.get("reason") else ""),
                options=[f"Same customer: merge into “{target}”", "Different customers: keep separate"]))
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

    @staticmethod
    def _tie_text(bad, rows, years, ulabel, n_compared: int) -> str:
        """The years that do not agree, by how much and in which direction, whether the gap is steady (a
        missing segment or customers) or year-specific, and the customers after merging whose revenue moved
        most into those years."""
        parts = [f"{_fy(t['year'])}: customers {t['customers']:,.1f} vs financial statements {t['fsa']:,.1f} "
                 f"{ulabel}, the customer file is {abs(t['difference']):,.1f} ({t['pct']:.1%}) "
                 f"{'lower' if t['difference'] < 0 else 'higher'}" for t in bad]
        text = "Customer-wise revenue does not agree with total revenue in the financial statements. " +                "; ".join(parts) + "."
        signed = [t["difference"] / t["fsa"] for t in bad if t["fsa"]]
        steady = len(bad) >= 2 and len(bad) == n_compared and signed and (all(x < 0 for x in signed) or all(x > 0 for x in signed))
        if steady:
            # every year off in the same direction: a missing segment or set of customers, not a few movers
            return text + (f" The file is {'lower' if signed[0] < 0 else 'higher'} in every one of these years "
                           f"({min(map(abs, signed)):.1%} to {max(map(abs, signed)):.1%}), which suggests customers "
                           f"or a business segment {'missing from' if signed[0] < 0 else 'added to'} the file rather "
                           f"than a timing difference. Is the customer file complete?")
        groups: dict[str, dict[int, float]] = {}
        for r in rows:
            g = groups.setdefault((r.get("merge_into") or r["name"]).lower(), {"name": r.get("merge_into") or r["name"]})
            for y, v in r["values"].items():
                g[y] = g.get(y, 0.0) + v
        moves = []
        for g in groups.values():
            for t in bad:
                y = t["year"]
                if y - 1 in years:
                    moves.append((g["name"], y, g.get(y, 0.0) - g.get(y - 1, 0.0)))
        moves.sort(key=lambda x: -abs(x[2]))
        if moves:
            text += (" Largest changes from the previous year in those years, duplicate names merged: " +
                     ", ".join(f"{n} ({_fy(y)} {d:+,.1f})" for n, y, d in moves[:5]) + ".")
        return text + " Is the customer file complete?"

    def _overrides(self, state: DealState, ctx: RunContext) -> dict:
        """Consultant-typed cells in a full model uploaded as the template (Inputs_v2, Attrition column C)."""
        for f in state.files:
            if f.role == "template" and f.kind == "excel" and (ctx.upload_dir / f.name).exists():
                try:
                    o = attrition_cr.read_overrides(ctx.upload_dir / f.name)
                except Exception:
                    continue
                if o["inputs"] or o["merges"]:
                    return {**o["inputs"], "merges": o["merges"], "file": f.original_name}
        return {}

    @staticmethod
    def _checks(rows, years, stats, tie, merge_map) -> list[dict]:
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
        for t in tie:
            out.append(CheckResult(id=f"cr:tie:{t['year']}", name="Customer total vs FSA total revenue",
                                   period=_fy(t["year"]), status="pass" if t["ok"] else "fail",
                                   expected=t["fsa"], actual=t["customers"], diff=t["difference"],
                                   message=f"{t['pct']:.2%} apart (tolerance 9%)"))
        out.append(CheckResult(id="cr:pending_upstream", name="CR errors trace only to blank upstream inputs",
                               status="warn", message="Runs when the model file is recalculated."))
        return [c.model_dump() for c in out]

    def _state(self, rows, years, base_unit, threshold, rule, stats, tie, checks, merge_map, dropped,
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
        out = {
            "customers": customers, "merge_map": merge_map, "years": years, "unit": base_unit,
            "base_year": val(years[0], unit=None, reasoning="earliest year in the customer data"),
            "threshold": val(threshold, status="overridden" if "C144" in overrides else "filled",
                             reasoning="revenue at or below which a customer counts as lost"),
            "lost_rule": rule, "tie_out": tie, "checks": checks, "dropped": dropped, "files": file_info,
            "overrides": {k: v for k, v in overrides.items() if k != "merges"},
            "workbook_inputs": {"customers": wb_customers, "years": years, "lost_rule": rule, "sga_share": sga},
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
                                      status="overridden" if "C145" in overrides else "filled"),
                "renewal_probability": val(stats["renewal_probability"], unit="%", reasoning=why),
                "new_share_avg": val(stats["new_share_avg"], unit="%", reasoning=why),
                "new_share_rounded": val(stats["new_share_rounded"], unit="%", reasoning=why),
                "existing_growth": {str(y): val(v, unit="%", period=_fy(y), reasoning=why) for y, v in stats["existing_growth"].items()},
                "existing_growth_avg": val(stats["existing_growth_avg"], unit="%", reasoning=why),
            }
        return out
