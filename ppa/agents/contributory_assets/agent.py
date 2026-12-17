"""Turn an employee file into four grade totals and the workforce parameters GT's model reads.

Numbers are computed here. The model is asked only which column is which, and which grade a
designation belongs to. Appendix 2 is written only after the mapping is confirmed.
"""
from __future__ import annotations

from collections import defaultdict
from pathlib import Path

from openpyxl.utils import get_column_letter

from ppa import config
from ppa.agents.base import Agent, AgentResult
from ppa.agents.contributory_assets import grades as G
from ppa.agents.contributory_assets import pay as P
from ppa.agents.contributory_assets import table as T
from ppa.agents.contributory_assets.columns import header_is_usable
from ppa.agents.contributory_assets.schema import ColumnGuess, GradeMapReply
from ppa.agents.contributory_assets.workbook import model_writes
from ppa.excel.calc import Unsupported, XlError
from ppa.llm.provider import LLMError, LLMRequest
from ppa.state.models import Question, SourceRef, Val
from ppa.excel import cells as tc

PROMPT = Path(__file__).resolve().parent / "prompt.md"
_BASIS_OPTIONS = [
    "Annual, rupees", "Monthly, rupees", "Annual, thousands", "Monthly, thousands",
    "Annual, lakhs", "Monthly, lakhs", "Use the file as labelled",
]
_UNIT_FACTOR = {"units": 1.0, "thousands": 1_000.0, "lakh": 100_000.0, "million": 1_000_000.0, "crore": 10_000_000.0}


def _val(value, status, set_by, reasoning=None, sources=None, currency=None):
    return Val(value=value, status=status, set_by=set_by, reasoning=reasoning,
               sources=sources or [], currency=currency).model_dump()


def _src(file: str, sheet: str | None, cell: str | None, quote: str | None = None) -> SourceRef:
    return SourceRef(file=file, sheet=sheet, cell=cell, quote=(quote or None) and quote[:200])


def _money(n: float) -> str:
    return f"{n:,.0f}"


def _dedupe(rows: list[dict]) -> tuple[list[dict], int]:
    seen: set[str] = set()
    kept, dupes = [], 0
    for row in rows:
        eid = (row.get("employee_id") or "").strip()
        if eid:
            key = eid.casefold()
            if key in seen:
                dupes += 1
                continue
            seen.add(key)
        kept.append(row)
    return kept, dupes


def _raw_pay(row: dict) -> float | None:
    field = row.get("pay_field")
    if field and row.get(field) is not None:
        return float(row[field])
    for key in ("annual_pay", "monthly_pay", "pay"):
        if row.get(key) is not None:
            return float(row[key])
    return None


def _parse_basis_choice(answer: str) -> tuple[str, str] | None:
    text = (answer or "").lower()
    if "labelled" in text or "labeled" in text:
        return ("labelled", "")
    basis = "monthly" if "monthly" in text else "annual" if "annual" in text else None
    if "lakh" in text:
        unit = "lakh"
    elif "thousand" in text:
        unit = "thousands"
    elif "rupee" in text or "unit" in text:
        unit = "units"
    else:
        unit = None
    if basis and unit:
        return basis, unit
    return None


class ContributoryAssetsAgent(Agent):
    name = "contributory_assets"
    title = "Contributory Asset Charges"
    phase = 2
    built = True
    reads = ["files", "supporting", "financials", "deal.base_unit", "deal.currency", "deal.valuation_date", "consideration"]
    writes = ["intangibles.workforce", "intangibles.contributory_assets"]
    required = ["files"]

    def run(self, state, ctx) -> AgentResult:
        answers = {q.id: q.answer for q in state.questions if q.answer}
        answered_by = {q.id: q.answered_by for q in state.questions if q.answer}
        notes: list[str] = []
        questions: list[Question] = []
        located = self._files(state, ctx)
        if not located:
            questions.append(self._ask(
                "no_file", "files", True,
                "No employee file was found. Upload the list of employees at the valuation date, "
                "with a designation or grade and pay, and tag it as headcount."))
            return AgentResult(questions=questions, notes=["No employee file."])

        tables = self._read_tables(located, ctx, notes, questions)
        if not tables:
            return AgentResult(questions=questions, notes=notes or ["The employee file could not be read."])

        rows = [row for table in tables for row in table["rows"]]
        rows, dupes = _dedupe(rows)
        if dupes:
            notes.append(f"{dupes} rows repeat an employee id already counted; the later rows were left out.")

        from ppa.state.dates import effective_valuation_date
        date_text, provisional = effective_valuation_date(state)
        valuation = T.parse_date(date_text)
        if provisional:
            notes.append(f"The valuation date {date_text} is provisional.")
        if state.deal.valuation_date and valuation is None:
            notes.append("The valuation date could not be read, so joining and exit dates were not applied.")
        include_contractors = (answers.get("contributory_assets:contractors") or "").lower().startswith("include")
        kept, dropped = self._filter(rows, valuation, include_contractors)
        if dropped["contractors"]:
            questions.append(self._ask(
                "contractors", "intangibles.workforce.filtered", False,
                f"{dropped['contractors']} rows are contractors, consultants or interns. "
                "They are left out. Include them in the workforce?",
                ["Employees only", "Include contractors, consultants and interns"]))

        deal_ccy = (state.deal.currency or "INR").upper()
        fsa_abs, fsa_period = P.fsa_employee_cost_absolute(state)
        if fsa_abs is None:
            notes.append("Employee benefit expense was not found, so pay was not checked against it.")
        unresolved = self._scale(tables, kept, fsa_abs, fsa_period, answers, questions, notes)
        rates = self._rates(tables, kept, deal_ccy, answers, answered_by, questions, notes)
        self._apply_currency(kept, deal_ccy, rates, questions, notes)

        mappable = [r for r in kept if r.get("annual") is not None
                    or r.get("pay_currency") in (None, deal_ccy)]
        if unresolved:
            kind, items = None, []
            assignments, reasons, map_status, map_by = {}, {}, "pending", None
            notes.append("Grades were not assigned until the pay basis is confirmed.")
        else:
            kind = G.mapping_kind(mappable)
            items = G.items_from_rows(mappable, kind) if kind else []
            if kind and T.mostly_names([i["item"] for i in items]):
                questions.append(self._ask(
                    "names", "intangibles.workforce.mapping", True,
                    "The column that should be a designation looks like people's names. "
                    "Add a designation or grade column that does not name individuals."))
                items, kind = [], None
            prev = ((state.intangibles or {}).get("workforce") or {}).get("mapping") or []
            assignments, reasons, map_status, map_by = self._grades(
                ctx, items, answers, answered_by, questions, notes, prev)
        names, order = self._grade_names()
        policy = self._policy()
        parameters, param_status, param_by = self._parameters(policy, answers, answered_by, names, questions)
        empty = [g for g in G.GRADE_IDS if assignments and sum(
            i["headcount"] for i in items if assignments.get(i["item"]) == g) == 0]
        write_zero = (answers.get("contributory_assets:empty_grades") or "").lower().startswith("write")
        if empty and map_status in ("filled", "overridden"):
            questions.append(self._ask(
                "empty_grades", "intangibles.workforce.grades", False,
                "Grade " + ", ".join(str(g) for g in empty) + " has nobody in it. Leave it blank, or write "
                "zero headcount and zero pay? Zero makes the assembled-workforce total an error, because "
                "pay is divided by headcount.",
                ["Leave blank", "Write zero"]))

        user = map_by or "user:analyst"
        publish = map_status in ("filled", "overridden") and not unresolved
        workforce = self._workforce(
            tables, kept, mappable, dropped, dupes, items, assignments, reasons, kind, names,
            parameters, param_status, param_by, publish, map_status, user, write_zero, empty,
            deal_ccy, rates, unresolved)
        for g in empty:
            if publish and not write_zero:
                notes.append(
                    f"Grade {g} has no headcount. The workforce sheet divides pay by headcount, so the "
                    "assembled-workforce total is an error. The grade was left blank.")
            elif publish and write_zero:
                notes.append(
                    f"Grade {g} is confirmed empty and was written as zero. The workforce sheet divides "
                    "pay by headcount, so the assembled-workforce total is an error.")
        if kept:
            notes.append(f"{sum(int(r.get('group_headcount') or 1) for r in kept)} employees in the workforce"
                         + (f" at {valuation.isoformat()}." if valuation else "."))

        readback, checks = read_back_state(workforce)
        if any(c.get("status") == "fail" for c in checks):
            notes.append("The workforce total recomputed from the inputs does not match the sheet formula.")
        return AgentResult(
            updates={"intangibles.workforce": workforce,
                     "intangibles.contributory_assets": {"readback": readback, "checks": checks}},
            questions=questions, notes=notes)

    def _ask(self, suffix, path, blocking, text, options=None) -> Question:
        return Question(id=f"contributory_assets:{suffix}", agent=self.name, field_path=path,
                        text=text, blocking=blocking, options=options)

    def _files(self, state, ctx) -> list[tuple]:
        wanted: dict[str, set] = {}
        for entry in (state.supporting or {}).get("headcount") or []:
            if isinstance(entry, dict) and entry.get("stored_as"):
                wanted.setdefault(entry["stored_as"], set()).add(entry.get("sheet"))
        found = []
        seen = set()
        for f in state.files:
            sheets = wanted.get(f.name)
            if "headcount" not in f.uses and sheets is None:
                named = {s.name for s in f.sheets if s.classification == "headcount" and not s.hidden}
                if not named or f.held or f.role in ("template", "model", "spa", "market_data"):
                    continue
                sheets = named
            path = ctx.inputs.path(f.name)
            if not path.exists() or f.name in seen:
                continue
            seen.add(f.name)
            found.append((f, path, sheets))
        return found

    def _read_tables(self, located, ctx, notes, questions) -> list[dict]:
        tables = []
        for record, path, only in located:
            try:
                grids = T.load_grids(path)
            except Exception as exc:
                notes.append(f"{record.original_name} could not be opened ({type(exc).__name__}).")
                continue
            for grid in grids:
                if only and grid["sheet"] not in only and len(grids) > 1:
                    continue
                scan = T.scan_header(grid["grid"])
                if scan is None or not scan["usable"]:
                    scan = self._columns_by_model(ctx, record.original_name, grid, scan, notes, questions) or scan
                if not scan or not scan.get("usable"):
                    continue
                rows = T.records_from_grid(grid["grid"], scan["row"], scan["matched"])
                if not rows:
                    continue
                self._mark_groups(rows, scan)
                for row in rows:
                    row["table"] = len(tables)
                    row["file"] = record.original_name
                    row["sheet"] = grid["sheet"]
                tables.append({
                    "file": record.original_name, "stored": record.name, "sheet": grid["sheet"],
                    "header_row": scan["row"] + 1, "matched": scan["matched"], "headers": scan["headers"],
                    "rows": rows, "grid": grid["grid"],
                    "pay_header": scan["headers"][scan["matched"][rows[0]["pay_field"]]] if rows[0].get("pay_field") else "",
                })
        if not tables and not any(q.id == "contributory_assets:columns" for q in questions):
            questions.append(self._ask(
                "columns", "files", True,
                "The employee file has no designation or grade column and no pay column that could be matched. "
                "Say which columns hold them, for example designation in B and annual pay in D."))
        return tables

    def _columns_by_model(self, ctx, original, grid, scan, notes, questions):
        if ctx.llm is None:
            notes.append(f"{original}: columns were not recognised and no model is configured.")
            return None
        header_row = (scan or {}).get("row") or 0
        matched = (scan or {}).get("matched") or {}
        sample = "\n".join(T.redact_sample(grid["grid"], header_row, matched))
        try:
            res = ctx.llm.complete(LLMRequest(
                agent=self.name, purpose=f"columns · {original}", role="mapping",
                system_prompt_file=PROMPT,
                user_content=f"File: {original}\nSheet: {grid['sheet']}\n\n{sample}",
                schema=ColumnGuess, cwd=ctx.llm_dir(self.name, "columns")))
        except LLMError as exc:
            notes.append(f"The column reading for {original} did not complete: {exc}")
            questions.append(self._ask(
                "columns", "files", True,
                "The employee file's columns could not be read. Which column holds the designation or grade, "
                "and which holds pay?"))
            return None
        guess = res.data
        row = guess.header_row - 1
        if row < 0 or row >= len(grid["grid"]):
            return None
        headers = [T._text(c) for c in grid["grid"][row]]
        letters = {get_column_letter(i + 1): i for i in range(len(headers))}
        found = {}
        for field in ColumnGuess.model_fields:
            if field == "header_row":
                continue
            letter = getattr(guess, field)
            if letter and str(letter).upper() in letters:
                found[field] = letters[str(letter).upper()]
        if not header_is_usable(found):
            notes.append(f"{original}: the proposed columns still have no designation and no pay.")
            return None
        notes.append(f"{original}: columns taken from the model on sheet {grid['sheet']}, header row {guess.header_row}.")
        return {"row": row, "matched": found, "usable": True, "headers": headers, "score": 0}

    def _mark_groups(self, rows, scan):
        matched = scan["matched"]
        pay_header = ""
        if rows and rows[0].get("pay_field") in matched:
            pay_header = (scan["headers"][matched[rows[0]["pay_field"]]] or "").lower()
        counts = [r.get("headcount") for r in rows if r.get("headcount")]
        grouped = bool(counts) and max(counts) > 1 and not any(r.get("employee_id") for r in rows)
        total_already = "total" in pay_header
        for row in rows:
            n = int(row["headcount"]) if grouped and row.get("headcount") else 1
            row["group_headcount"] = max(n, 0)
            row["pay_is_group_total"] = bool(grouped and total_already)

    def _filter(self, rows, valuation, include_contractors):
        dropped = {"exited": 0, "contractors": 0, "other": 0}
        kept = []
        for row in rows:
            if P.is_non_employee(row.get("employment_type")) and not include_contractors:
                dropped["contractors"] += 1
                continue
            why = P.active_at(row, valuation)
            if why:
                dropped[why] = dropped.get(why, 0) + 1
                continue
            kept.append(row)
        return kept, dropped

    def _scale(self, tables, kept, fsa_abs, fsa_period, answers, questions, notes) -> bool:
        """Set row['annual_source'] in absolute currency units before FX. True when the basis is still open."""
        choice_answer = answers.get("contributory_assets:pay_basis")
        picked = _parse_basis_choice(choice_answer) if choice_answer else None
        unresolved = False
        asked_basis = False
        asked_gap = False
        for index, table in enumerate(tables):
            members = [r for r in kept if r.get("table") == index]
            raws = [p for r in members if (p := _raw_pay(r)) is not None]
            if not raws:
                continue
            basis = members[0].get("pay_basis_header") if members else None
            captions = [T._text(c) for r in table["grid"][:table["header_row"]] for c in r]
            captions += [table.get("pay_header") or "", table["sheet"]]
            unit = P.stated_unit(captions)
            if picked and picked[0] != "labelled":
                basis, unit_name = picked
                unit = (unit_name, _UNIT_FACTOR[unit_name])
            elif picked and picked[0] == "labelled":
                pass
            choice = P.choose_scale(sum(raws), basis, unit, fsa_abs)
            if fsa_abs is None and not (basis and unit):
                unresolved = True
            elif not choice["within"] and not (basis and unit):
                unresolved = True
            elif not choice["within"] and fsa_abs is not None and not choice_answer and not asked_gap:
                asked_gap = True
                questions.append(self._ask(
                    "pay_vs_fsa", "intangibles.workforce.source", False,
                    f"Annual pay comes to {_money(choice['annualised'])}. Employee benefit expense"
                    + (f" for {fsa_period}" if fsa_period else "")
                    + f" is {_money(fsa_abs)}. The difference is more than 25%. "
                    "Confirm the pay column, or pick another basis.",
                    _BASIS_OPTIONS))
            if unresolved and not choice_answer and not asked_basis:
                asked_basis = True
                questions.append(self._ask(
                    "pay_basis", "intangibles.workforce.source", True,
                    "The pay column does not say whether the figures are annual or monthly, or the unit, "
                    "and none of the usual readings sits within 25% of employee benefit expense"
                    + (f" ({_money(fsa_abs)} for {fsa_period})" if fsa_abs else "")
                    + f". The closest reading, {choice['basis']} {choice['unit']}, "
                    f"totals {_money(choice['annualised'])}. Which basis should be used?",
                    _BASIS_OPTIONS))
            factor = choice["factor"]
            mult = 12.0 if choice["basis"] == "monthly" else 1.0
            table["basis"] = choice["basis"]
            table["unit"] = choice["unit"]
            for row in members:
                raw = _raw_pay(row)
                if raw is None:
                    row["annual_source"] = None
                    continue
                amount = raw * mult * factor
                if row.get("pay_is_group_total") and row.get("group_headcount"):
                    amount = amount / row["group_headcount"]
                row["annual_source"] = amount
            if choice["within"] or (basis and unit):
                notes.append(
                    f"{table['file']}: pay read as {choice['basis']} {choice['unit']}"
                    + (f", within 25% of employee benefit expense for {fsa_period}." if choice["within"] and fsa_period
                       else "."))
        return unresolved and not choice_answer

    def _rates(self, tables, kept, deal_ccy, answers, answered_by, questions, notes) -> dict:
        parsed = P.parse_rates_answer(answers.get("contributory_assets:fx") or "")
        found = {}
        for table in tables:
            texts = [T._text(c) for r in table["grid"][:40] for c in r if isinstance(c, str)]
            for cur, info in P.find_stated_rates(texts, deal_ccy).items():
                if info.get("conflict"):
                    notes.append(f"More than one rate for {cur} is written in {table['file']}; neither was used.")
                    continue
                info["file"] = table["file"]
                info["sheet"] = table["sheet"]
                found.setdefault(cur, info)
        rates = {}
        for cur, info in found.items():
            rates[cur] = {"rate": info["rate"], "quote": info.get("quote"), "file": info.get("file"),
                          "sheet": info.get("sheet"), "set_by": self.name}
        for cur, rate in parsed.items():
            rates[cur] = {"rate": rate, "quote": None, "file": None, "sheet": None,
                          "set_by": answered_by.get("contributory_assets:fx") or "user:analyst"}
        return rates

    def _apply_currency(self, kept, deal_ccy, rates, questions, notes):
        table = P.entity_table()
        missing = defaultdict(float)
        for row in kept:
            amount = row.get("annual_source")
            cur = P.row_currency(row, deal_ccy, table)
            row["pay_currency"] = cur
            if amount is None:
                row["annual"] = None
                continue
            if cur == deal_ccy:
                row["annual"] = amount
                continue
            info = rates.get(cur)
            if not info:
                missing[cur] += amount * int(row.get("group_headcount") or 1)
                row["annual"] = None
                continue
            row["annual"] = amount * float(info["rate"])
        if missing:
            bits = ", ".join(f"{cur} (pay of {_money(total)} before conversion)" for cur, total in sorted(missing.items()))
            questions.append(self._ask(
                "fx", "intangibles.workforce.source", True,
                f"Some pay is not in {deal_ccy}: {bits}. "
                f"Enter how many {deal_ccy} one unit of each currency buys, for example USD=83.2."))

    def _grades(self, ctx, items, answers, answered_by, questions, notes, prev_mapping):
        if not items:
            return {}, {}, "pending", None
        definitions, _order = self._grade_names()
        names = [i["item"] for i in items]
        prev_assign, prev_reason = {}, {}
        for row in prev_mapping or []:
            if row.get("item") in names and row.get("grade") in G.GRADE_IDS:
                prev_assign[row["item"]] = int(row["grade"])
                prev_reason[row["item"]] = row.get("reason") or ""
        answer = answers.get("contributory_assets:grade_map")
        parsed = G.parse_reassignment(answer, names) if answer else None
        if answer and parsed is None:
            questions.append(self._ask(
                "grade_map_unreadable", "intangibles.workforce.mapping", True,
                "The grade reply could not be read. Reply confirm, or reassign as Director=1, Analyst=4."))
        assignments, reasons = {}, {}
        if parsed == {} and G.check_assignments(items, prev_assign) is None:
            assignments, reasons = dict(prev_assign), dict(prev_reason)
        elif parsed and G.check_assignments(items, prev_assign) is None:
            assignments, reasons = dict(prev_assign), dict(prev_reason)
            assignments.update(parsed)
            for key in parsed:
                reasons[key] = "Reassigned by the consultant."
        else:
            model = self._grade_model(ctx, items, definitions, notes)
            if model:
                assignments, reasons = model
            elif G.check_assignments(items, prev_assign) is None:
                assignments, reasons = dict(prev_assign), dict(prev_reason)
            if parsed:
                assignments.update(parsed)
                for key in parsed:
                    reasons[key] = "Reassigned by the consultant."
        err = G.check_assignments(items, assignments) if assignments else "each designation needs a grade"
        if err:
            notes.append(f"Grades were not applied: {err}.")
            assignments = {}
        medians = G.grade_medians(items, assignments) if assignments else {}
        violations = G.pay_not_falling(medians) if assignments else []
        if violations:
            notes.append("Median pay does not fall as the grade gets more junior: " + "; ".join(violations) + ".")
        auto = self._auto(ctx)
        confirmed = bool(answer) and answer and G.parse_reassignment(answer, names) is not None and not err
        if assignments and (auto or confirmed):
            status = "overridden" if confirmed else "filled"
            who = answered_by.get("contributory_assets:grade_map") if confirmed else self.name
        else:
            status, who = "suggested", self.name
            if items and not err:
                questions.append(self._ask(
                    "grade_map", "intangibles.workforce.mapping", True,
                    self._mapping_text(items, assignments, reasons, medians, violations)))
            elif items and err:
                listed = ", ".join(names[:30])
                questions.append(self._ask(
                    "grade_map", "intangibles.workforce.mapping", True,
                    "Assign every designation to a grade from 1 (most senior) to 4. "
                    f"Designations: {listed}. Reply as Director=1, Analyst=4."))
        return assignments, reasons, status if assignments else "pending", who if assignments else None

    def _grade_model(self, ctx, items, definitions, notes):
        if ctx.llm is None:
            notes.append("No model is configured, so designations were not assigned to grades.")
            return None
        lines = ["Grade 1 is the most senior and grade 4 the most junior."]
        for g in definitions:
            desc = g.get("description") or "not set"
            label = g.get("name") or f"Grade {g['id']}"
            lines.append(f"Grade {g['id']} ({label}): {desc}")
        lines.append("")
        lines.append("Designations, with headcount and median annual pay already computed:")
        for item in items:
            med = "unknown" if item["median_pay"] is None else f"{item['median_pay']:.0f}"
            lines.append(f"- {item['item']} | headcount {item['headcount']} | median {med}")
        try:
            res = ctx.llm.complete(LLMRequest(
                agent=self.name, purpose="grades", role="mapping", system_prompt_file=PROMPT,
                user_content="\n".join(lines), schema=GradeMapReply, cwd=ctx.llm_dir(self.name, "grades")))
        except LLMError as exc:
            notes.append(f"The grade assignment did not complete: {exc}")
            return None
        by_fold = {i["item"].casefold(): i["item"] for i in items}
        assignments, reasons = {}, {}
        for row in res.data.assignments:
            key = by_fold.get(row.item.strip().casefold())
            if key is None or key in assignments:
                continue
            assignments[key] = int(row.grade)
            reasons[key] = (row.reason or "").strip()
        if G.check_assignments(items, assignments):
            notes.append("The grade assignment did not cover each designation once, so it was not used.")
            return None
        return assignments, reasons

    def _mapping_text(self, items, assignments, reasons, medians, violations) -> str:
        lines = ["Confirm which grade each designation belongs to. Grade 1 is the most senior.", ""]
        for item in items:
            med = "—" if item["median_pay"] is None else _money(item["median_pay"])
            grade = assignments.get(item["item"], "—")
            why = reasons.get(item["item"]) or ""
            lines.append(f"{item['item']}: {item['headcount']} people, median annual pay {med}, grade {grade}. {why}".rstrip())
        lines.append("")
        for g in G.GRADE_IDS:
            hc = sum(i["headcount"] for i in items if assignments.get(i["item"]) == g)
            if not hc:
                lines.append(f"Grade {g}: empty.")
            else:
                med = medians.get(g)
                lines.append(f"Grade {g}: {hc} people, median annual pay {_money(med) if med is not None else '—'}.")
        if violations:
            lines += ["", "Median pay does not fall as the grade gets more junior: " + "; ".join(violations) + "."]
        lines += ["", 'Reply "confirm", or reassign as Director=1, Analyst=4.']
        return "\n".join(lines)

    def _grade_names(self):
        raw = config.load_yaml("workforce_grades")
        out = []
        for g in raw.get("grades") or []:
            out.append({"id": int(g.get("id")), "name": g.get("name"), "description": g.get("description")})
        by_id = {g["id"]: g for g in out}
        return [by_id.get(i, {"id": i, "name": None, "description": None}) for i in G.GRADE_IDS], raw.get("order") or "senior_first"

    def _policy(self) -> dict[int, dict]:
        raw = (config.load_yaml("gt_policy").get("workforce") or {})
        out = {}
        for g in G.GRADE_IDS:
            block = raw.get(g) or raw.get(str(g)) or {}
            out[g] = {key: block.get(key) for key in G.PARAM_KEYS}
        return out

    def _auto(self, ctx) -> bool:
        if ctx.options.get("auto_approve") or ctx.options.get("workforce_auto_approve"):
            return True
        return bool(config.load_yaml("gt_policy").get("workforce_auto_approve"))

    def _parameters(self, policy, answers, answered_by, names, questions):
        current = {g: dict(policy[g]) for g in G.GRADE_IDS}
        answer = answers.get("contributory_assets:parameters")
        status = {g: {key: ("filled" if policy[g][key] is not None else "pending") for key in G.PARAM_KEYS}
                  for g in G.GRADE_IDS}
        who = self.name
        if answer:
            numbers = G.parse_parameter_numbers(answer)
            filled = G.parameter_slots(numbers or [], current)
            if filled is None:
                questions.append(self._ask(
                    "parameters_unreadable", "intangibles.workforce.parameters", False,
                    "The workforce figures could not be read. Enter productivity (0 to 1), months to full "
                    "productivity, training months and recruiting months for each grade, 16 numbers in that order."))
            else:
                current = filled
                who = answered_by.get("contributory_assets:parameters") or "user:analyst"
                for g in G.GRADE_IDS:
                    for key in G.PARAM_KEYS:
                        if policy[g][key] is None and current[g][key] is not None:
                            status[g][key] = "overridden"
        if any(current[g][key] is None for g in G.GRADE_IDS for key in G.PARAM_KEYS):
            questions.append(self._ask(
                "parameters", "intangibles.workforce.parameters", False, self._parameter_text(current, names)))
        return current, status, who

    def _parameter_text(self, current, names) -> str:
        lines = [
            "Each grade needs four figures: a productivity factor during ramp-up (between 0 and 1), "
            "months to full productivity, training cost in months of salary, and recruiting cost in months of salary.",
            "",
        ]
        for g in G.GRADE_IDS:
            label = (names[g - 1].get("name") if names[g - 1].get("name") else f"Grade {g}")
            bits = []
            for key, word in zip(G.PARAM_KEYS, ("productivity", "months", "training", "recruiting")):
                value = current[g][key]
                bits.append(f"{word} {'—' if value is None else value}")
            lines.append(f"{label}: " + ", ".join(bits))
        lines += ["", "Enter the missing figures in that order, as numbers separated by spaces."]
        return "\n".join(lines)

    def _workforce(self, tables, kept, priced, dropped, dupes, items, assignments, reasons, kind, names,
                   parameters, param_status, param_by, publish, map_status, user, write_zero, empty,
                   deal_ccy, rates, unresolved):
        first = tables[0]
        columns = {}
        for field, col in first["matched"].items():
            columns[field] = get_column_letter(col + 1)
        rate_out = {cur: info["rate"] for cur, info in rates.items()}
        source = {
            "file": first["file"], "sheet": first["sheet"], "header_row": first["header_row"],
            "columns": columns, "basis": first.get("basis"), "unit": first.get("unit"),
            "currency_rates": rate_out,
            "files": [{"file": t["file"], "sheet": t["sheet"], "basis": t.get("basis"), "unit": t.get("unit")}
                      for t in tables],
        }
        filtered = {
            "rows_read": sum(len(t["rows"]) for t in tables),
            "rows_active": len(kept),
            "dropped": {"exited": dropped["exited"], "contractors": dropped["contractors"],
                        "other": dropped["other"] + dupes},
        }
        mapping = []
        for item in items:
            mapping.append({
                "item": item["item"], "kind": item["kind"], "headcount": item["headcount"],
                "median_pay": item["median_pay"], "grade": assignments.get(item["item"]),
                "reason": reasons.get(item["item"]) or "",
                "status": map_status if assignments.get(item["item"]) else "pending",
            })
        totals = G.aggregate(items, assignments, priced, kind) if kind and assignments else {
            g: {"headcount": 0, "total_pay": 0.0} for g in G.GRADE_IDS}
        grade_state = {}
        pay_status = map_status if publish else ("suggested" if assignments and not unresolved else "pending")
        set_by = user if pay_status == "overridden" else self.name
        sources = [_src(first["file"], first["sheet"], None)]
        reasoning = "Headcount and annual pay summed from the employee file after the grade mapping."
        for g in G.GRADE_IDS:
            info = names[g - 1]
            name_val = _val(info.get("name"), "filled" if info.get("name") else "pending", self.name,
                            reasoning="Grade name from the workforce grade list." if info.get("name")
                            else "No grade name has been set.")
            empty_g = g in empty
            if not assignments:
                hc = _val(None, "pending", self.name, reasoning="Grades are not assigned yet.")
                pay = _val(None, "pending", self.name, reasoning="Grades are not assigned yet.")
            elif empty_g and write_zero and publish:
                hc = _val(0, "overridden", user, reasoning="Confirmed as an empty grade.", sources=sources)
                pay = _val(0.0, "overridden", user, reasoning="Confirmed as an empty grade.", sources=sources,
                           currency=deal_ccy)
            elif empty_g:
                hc = _val(None, "pending", self.name, reasoning="No employees mapped to this grade.")
                pay = _val(None, "pending", self.name, reasoning="No employees mapped to this grade.")
            else:
                hc = _val(int(totals[g]["headcount"]), pay_status, set_by, reasoning=reasoning, sources=sources)
                pay = _val(float(totals[g]["total_pay"]), pay_status, set_by, reasoning=reasoning,
                           sources=sources, currency=deal_ccy)
            grade_state[str(g)] = {"name": name_val, "headcount": hc, "total_pay": pay}
        param_state = {}
        for g in G.GRADE_IDS:
            param_state[str(g)] = {}
            for key in G.PARAM_KEYS:
                value = parameters[g][key]
                st = param_status[g][key]
                who = param_by if st == "overridden" else self.name
                if value is None:
                    param_state[str(g)][key] = _val(None, "pending", self.name,
                                                    reasoning="Not set; asked for this deal.")
                elif st == "filled":
                    param_state[str(g)][key] = _val(
                        float(value), "filled", self.name, reasoning="Set in the workforce policy for this grade.")
                else:
                    param_state[str(g)][key] = _val(
                        float(value), "overridden", who, reasoning="Answered for this deal.")
        return {
            "source": source, "filtered": filtered, "mapping": mapping,
            "grades": grade_state, "parameters": param_state,
        }


def read_back_state(workforce: dict) -> tuple[dict, list]:
    """Assemble the model with this agent's filled cells and compare J14 with the formula."""
    import tempfile
    from pathlib import Path

    from openpyxl.utils import get_column_letter

    from ppa.excel.calc import Calc
    from ppa.excel.model import assemble
    from ppa.state.models import DealMeta, DealState

    probe = DealState(deal=DealMeta(id="probe", name="probe"))
    probe.intangibles = {"workforce": workforce}
    writes = model_writes(probe)
    expected = _expected_j14(writes)
    readback = {}
    try:
        with tempfile.TemporaryDirectory() as folder:
            wb = assemble(probe, Path(folder))
        try:
            calc = Calc(wb)
            for name in ("workforce.headcount", "workforce.total", "workforce.value_mn"):
                sheet, cell = tc.ref(name)
                readback[f"{sheet}!{cell}"] = _cell(calc, sheet, cell)
            ws = wb[tc.sheet("ca.readback")]
            for row in G.READBACK_ROWS:
                for col in range(3, 10):
                    ref = f"{get_column_letter(col)}{row}"
                    existing = ws._cells.get((row, col))
                    if existing is None or not (isinstance(existing.value, str) and existing.value.startswith("=")):
                        continue
                    readback[f"Contributory Assets!{ref}"] = _cell(calc, "Contributory Assets", ref)
        finally:
            wb.close()
    except FileNotFoundError:
        return {}, [{"id": "workforce_j14", "status": "fail", "expected": expected,
                     "actual": None, "message": "The model template is not in the repository."}]
    actual = readback.get("!".join(tc.ref("workforce.total")))
    ok = _j14_matches(expected, actual)
    message = ("Assembled-workforce total matches the sheet formula." if ok
               else "Assembled-workforce total does not match the sheet formula.")
    if expected == "div0" and ok:
        message = ("A blank or zero headcount makes the assembled-workforce total an error, "
                   "and the sheet reports the same error.")
    return readback, [{
        "id": "workforce_j14", "status": "pass" if ok else "fail",
        "expected": expected, "actual": actual, "message": message,
    }]


def _expected_j14(writes):
    grades = {g: [None, None] for g in G.GRADE_IDS}
    params = {g: [None, None, None, None] for g in G.GRADE_IDS}
    for write in writes:
        if write.status not in ("filled", "overridden"):
            continue
        if write.sheet == tc.sheet("appendix2.grades"):
            for g, row in G.APPENDIX_ROW.items():
                if write.cell == f"C{row}":
                    grades[g][0] = write.value
                elif write.cell == f"D{row}":
                    grades[g][1] = write.value
        if write.sheet == tc.sheet("ca.workforce_inputs"):
            for g, start in G.PARAM_START.items():
                for offset in range(4):
                    if write.cell == f"C{start + offset}":
                        params[g][offset] = write.value
    return G.workforce_j14({g: tuple(grades[g]) for g in G.GRADE_IDS},
                           {g: tuple(params[g]) for g in G.GRADE_IDS})


def _cell(calc, sheet, cell):
    from openpyxl.utils import coordinate_to_tuple
    row, col = coordinate_to_tuple(cell)
    try:
        return calc.value(sheet, row, col)
    except XlError as exc:
        return exc.code
    except Unsupported as exc:
        return f"unsupported: {exc}"


def _j14_matches(expected, actual) -> bool:
    if expected == "div0":
        return isinstance(actual, str) and "DIV" in actual.upper()
    if isinstance(actual, str) or expected is None or actual is None:
        return expected == actual
    return abs(float(expected) - float(actual)) <= 1e-4 * max(1.0, abs(float(expected)))
