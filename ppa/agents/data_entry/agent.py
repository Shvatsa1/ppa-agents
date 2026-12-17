"""Data Entry agent (CLAUDE.md 8.1): client financials in any layout -> GT FSA P&L and BS.

Pipeline (deterministic first, model only for leftovers):
  1. tables   find line-item tables in every client file (xlsx/xls/csv/PDF)       ppa.intake.tables
  2. units    detect per table; unknown unit -> blocking question                  ppa.intake.units
  3. map      analyst override > answered question > client memory > synonym > fuzzy > model
  4. normalise convert to the deal's base unit, flip signs to GT's convention (expenses positive)
  5. merge    add many-to-one rows; actuals beat projections for the same year
  6. reconcile client arithmetic, rebuilt subtotals vs client totals, BS balance, period gaps
  7. ask      every low-confidence or unmapped material row, failed check and unknown unit
"""
from __future__ import annotations

import dataclasses
import hashlib
import json
import re
import uuid
from collections import defaultdict
from datetime import date
from pathlib import Path

from ppa import config
from ppa.agents.base import Agent, AgentResult, RunContext
from ppa.agents.data_entry.schema import MappingBatch
from ppa.intake.classifier import SUPPORTING_TYPES
from ppa.intake.about import waiting
from ppa.intake import reading, segments
from ppa.intake import fsa, mapper, notes as notes_mod, reconcile, units
from ppa.intake.tables import SECTION_HEAD, SourceRow, SourceTable, read_ahead, tables_from_file, TRIAL_BALANCE
from ppa.state.models import (DealState, Financials, MappingDecision, Question, SourceRef, Val)

PROMPT = Path(__file__).with_name("prompt.md")
UNIT_OPTIONS = [("INR", "₹ (absolute rupees)"), ("INR_thousand", "₹ thousand"), ("INR_lakh", "₹ lakh"),
                ("INR_crore", "₹ crore"), ("INR_mn", "₹ million"), ("USD_mn", "USD million")]
CONF_RANK = {"high": 2, "medium": 1, "low": 0}
_SCEN_WORD = r"(base|bear|bull|upside|downside|optimistic|pessimistic|conservative|aggressive|stretch|stress|worst|best)"
_SCENARIO = re.compile(rf"\b{_SCEN_WORD}\s*[-_ ]?\s*(?:case|scenario)\b|\b(?:case|scenario)\s*[-:–]?\s*{_SCEN_WORD}\b"
                       rf"|^\s*{_SCEN_WORD}\s*$|\(\s*{_SCEN_WORD}\s*(?:case|scenario)?\s*\)", re.I)


STATEMENT_KINDS = ("financial_statements", "projections")


def _statements(f) -> bool:
    """Data entry reads the financial statements, historical and projected, and nothing else: an SPA, a contract or
    a fixed asset register is read by the agent it belongs to. A file kept as client data with no kind recognised
    yet is still read."""
    return (f.role == "client_data" and (f.file_kind in STATEMENT_KINDS or f.file_kind is None)
            and f.kind in ("excel", "csv", "pdf", "word", "html") and not f.superseded_by)


STATEMENT_SHEETS = ("pnl", "bs", "cashflow")


def _classed_statement(state, t) -> bool:
    """The sheet was already found to be a statement: by the analyst, or by the file-type reader with some
    confidence. Whether a sheet is a statement is that reader's call (and the analyst's), so the mapping step does
    not judge it again. A sheet nobody has classed, and every PDF page, is still judged by the mapping step."""
    if not t.sheet:
        return False
    f = next((f for f in state.files if t.file in (f.original_name, f.name)), None)
    sheet = next((s for s in f.sheets if s.name == t.sheet), None) if f is not None else None
    return (sheet is not None and sheet.classification in STATEMENT_SHEETS
            and (sheet.classification_overridden or sheet.classification_confidence in ("high", "medium")))


def _qid(*parts: str) -> str:
    return "data_entry:" + ":".join(re.sub(r"\s+", "_", p) for p in parts)


def _map_qid(label: str, statement: str | None) -> str:
    """One mapping question per (statement, label): the answer applies wherever the label appears."""
    return _qid("map", statement or "any", mapper.normalise_label(label))


def _qualified(row: SourceRow) -> str | None:
    """'Borrowings' under a 'Non-current liabilities' heading -> 'long term borrowings'."""
    h = (row.heading or "").lower()
    if not re.search(r"current|long[\s-]?term|short[\s-]?term", h):
        h = (getattr(row, "section", "") or "").lower()     # 'Financial assets' under 'Non-current assets'
    if re.search(r"non[\s-]?current|long[\s-]?term", h):
        return f"long term {row.label}"
    if re.search(r"\bcurrent\b|short[\s-]?term", h):
        return f"short term {row.label}"
    return None


def _option_id(answer: str) -> str | None:
    m = re.search(r"\[([A-Za-z0-9_]+)\]\s*$", answer.strip())
    return m.group(1) if m else None


def _part(t: SourceTable, row: SourceRow, period: str, unit: str | None, sign: int) -> dict:
    """Where one client figure sits, so the workbook can link to it: the file, the sheet and cell (or the PDF
    page, line and year column), the figure as printed, its unit, and whether GT's sign turns it round."""
    out = {"file": t.file, "stored": t.stored, "sheet": t.sheet, "page": t.page, "cell": row.cells.get(period),
           "value": row.values[period], "unit": unit, "sign": sign}
    if t.page is not None:
        out["col"] = t.periods.index(period)
    return out
_ABOUT_OTHERS = re.compile(
    r"summari[sz]ed (?:financial (?:information|data)|balance sheet|statement of profit)|"
    r"non[- ]controlling interests? (?:that are |which are )?material|material (?:partly|non[- ]wholly)[- ]owned|"
    r"interests? in (?:other entities|subsidiaries|associates|joint ventures)|"
    r"(?:information|details) (?:about|of|on) (?:the )?(?:subsidiaries|associates|joint ventures)", re.I)


def _block_above(rows, i: int, period: str) -> int | None:
    """Index of the first row of the run just above row i whose figures add up to row i's, or None. The client's
    own arithmetic says which lines a total contains ("Revenue from operations" = its hospitals + other
    operating income), whatever the lines are called."""
    total = rows[i].values.get(period)
    if total is None:
        return None
    s = 0.0
    for j in range(i - 1, max(-1, i - 41), -1):
        v = rows[j].values.get(period)
        if v is None:
            return None
        s += v
        if j < i - 1 and reconcile.close(total, s, max(0.5, abs(total) * 1e-6)):
            return j
    return None


def _without_parts_of_totals(entries: list, period: str, rows_of: dict, inside: list) -> list:
    """Of several lines mapped to one FSA line from the same table, drop those that a total among them already
    contains: counting both would add the part twice."""
    if len(entries) < 2:
        return entries
    drop = set()
    for t in entries:
        rows = rows_of.get(id(t[3]))
        if not rows:
            continue
        i = next((k for k, r in enumerate(rows) if r is t[3]), None)
        start = _block_above(rows, i, period) if i is not None else None
        if start is None:
            continue
        block = {id(r) for r in rows[start:i]}
        for e in entries:
            if e is not t and id(e[3]) in block:
                drop.add(id(e))
                inside.append(e[3].label)
    return [e for e in entries if id(e) not in drop] if drop else entries


def _same_table_totals(source_totals, total_src, hist, proj) -> dict:
    """The client totals a subtotal check may use: a total is compared with lines only when it is printed in a
    table those lines came from. A plan's actual-year margin set against the audited statement's lines measures
    two documents, not one document's arithmetic."""
    def leaves(fid: str, seen=None) -> set[str]:
        seen = seen if seen is not None else set()
        li = fsa.by_id().get(fid)
        out: set[str] = set()
        for _, part in (li.formula if li else ()):
            if part in seen:
                continue
            seen.add(part)
            child = fsa.by_id().get(part)
            out |= leaves(part, seen) if child is not None and child.is_subtotal else {part}
        return out
    kept: dict[str, dict] = {}
    for sid, per in source_totals.items():
        under = leaves(sid)
        for period, figure in per.items():
            grid = hist if period.endswith("A") else proj
            tables = {(s.file, s.sheet, s.page) for fid in under for s in (grid.get(fid, {}).get(period).sources
                                                                           if grid.get(fid, {}).get(period) else [])}
            if tables and total_src.get((sid, period)) not in tables:
                continue
            kept.setdefault(sid, {})[period] = figure
    return kept


def _total_rank(t, period: str) -> int:
    """How far a table's total is from the client's reported figure for a period: 0 a printed statement page,
    1 a statement table elsewhere, 2 anything else (a plan's actual-year column). Projected years keep file order."""
    if not period.endswith("A"):
        return 1
    if t.classification in ("pnl", "bs"):
        return 0 if t.in_statements else 1
    return 2


def _plain_years(record) -> str | None:
    """The user's own words for a statement file: its years are past or planned where the heading does not say."""
    if record.role != "client_data" or record.role_set_by != "user":
        return None
    return {"projections": "E", "financial_statements": "A"}.get(record.file_kind or "")


class DataEntryAgent(Agent):
    name = "data_entry"
    title = "Data entry"
    phase = 1
    reads = ["files", "deal.base_unit"]
    writes = ["financials", "mapping_log", "supporting"]
    description = "Client financials (any layout) → Master Data sheet → GT's FSA-PL and FSA -BS (linked)."
    # Ask only what blocks the work (unknown unit, BS doesn't balance, PAT doesn't match, a material line
    # that fits nowhere). Everything else is decided and flagged in the Master Data "Review" column.
    FEW_QUESTIONS = True

    def precheck(self, state: DealState) -> str | None:
        if not any(_statements(f) for f in state.files):
            return "Upload at least one client financials file (Excel, CSV, PDF or Word)." + waiting(state)
        return None

    # ------------------------------------------------------------------ run
    def run(self, state: DealState, ctx: RunContext) -> AgentResult:
        base_unit = state.deal.base_unit or "INR_mn"
        answers = {q.id: q.answer for q in state.questions if q.answer}
        questions: list[Question] = []
        notes: list[str] = []
        self._rejected: set[str] = set()                    # tables the mapping step says are no statement
        self._model_calls, self._model_failures = 0, []     # (where, error) per failed mapping call

        # 1. tables
        tables: list[SourceTable] = []
        seen_hashes: dict[str, str] = {}
        read_files: list[tuple] = []                        # (file, its tables, questions about them)
        self._companies: dict[str, str] = {}                # file -> the company its tables are printed for
        read_ahead([(ctx.inputs.path(f.name), f.original_name) for f in state.files
                    if _statements(f) and f.kind == "pdf"])
        for f in state.files:
            if not _statements(f):
                continue
            try:
                digest = hashlib.sha256(ctx.inputs.path(f.name).read_bytes()).hexdigest()
            except OSError:
                digest = None
            if digest and digest in seen_hashes:      # the same file uploaded twice
                notes.append(f"Skipped {f.original_name}: identical to {seen_hashes[digest]}.")
                continue
            if digest:
                seen_hashes[digest] = f.original_name
            overrides = {s.name: s.classification for s in f.sheets if s.classification_overridden}
            # the analyst set the sheet to 'Other': not a financial statement, so it is not read at all
            overrides.update({n: "ignore" for n, c in overrides.items() if c == "other"})
            overrides.update({s.name: "ignore" for s in f.sheets
                              if answers.get(_qid("classify", f.name, s.name), "").startswith("No")})
            try:
                found, file_notes = tables_from_file(ctx.inputs.path(f.name), f.original_name, overrides,
                                                     plain_years=_plain_years(f))
            except Exception as exc:  # one unreadable file must not sink the run
                notes.append(f"Could not read {f.original_name}: {type(exc).__name__}: {exc}")
                continue
            asked: list[Question] = []
            found, file_notes = self._checked(ctx, state, f, found, file_notes, overrides, answers, asked)
            found += self._scanned_pages(ctx, f, found, notes, asked)
            for n in [n for n in file_notes if n.startswith(TRIAL_BALANCE)]:
                where = n[len(TRIAL_BALANCE):]
                file_notes.remove(n)
                notes.append(f"{where}: a trial balance, not used.")
                asked.append(Question(id=_qid("trial_balance", where), agent=self.name, field_path="files",
                                          blocking=False, text=f"{where} is a trial balance, which cannot be used here. "
                                          "Please upload the balance sheet and P&L for the same date."))
            notes.extend(file_notes)
            for t in found:
                t.stored = f.name          # two uploads can share a display name; their stored names differ
                notes.extend(f"{t.where}: {r}." for r in t.remarks)
                changed, unsure = reconcile.settle_misprints(t)
                notes.extend(f"{c}." for c in changed)
                for row, p, alt in unsure:
                    qid = _qid("misprint", row.key, p)
                    options = [f"{row.values[p]:,.2f}", f"{alt:,.2f}"]
                    if answers.get(qid) == options[1]:
                        row.values[p] = alt
                    elif qid not in answers:
                        asked.append(Question(id=qid, agent=self.name, field_path="financials", blocking=False,
                                                  text=f"'{row.label}' for {p} in {t.where} is printed with an unusual "
                                                  "comma. Which figure is right?", options=options))
            read_files.append((f, found, asked))
        own = reading.target_files(state, {f.name: (f.original_name, self._companies.get(f.name, ""))
                                           for f, found, _ in read_files if found}, self.name, notes, questions)
        for f, found, asked in read_files:
            typed = {s.name for s in f.sheets if s.classification_overridden}
            tables.extend(t for t in found if f.name in own or t.sheet in typed)
            questions.extend(asked if f.name in own or not found else [])
        tables = self._one_scope(tables, notes)
        self._group_only(tables, notes)
        statement_tab_tables = [t for t in tables if t.classification in ("pnl", "bs", "notes")]
        source_tables = [{"file": t.file, "stored": t.stored, "sheet": t.sheet, "page": t.page, "unit": t.unit,
                          "classification": t.classification, "periods": list(t.periods), "title": t.title,
                          # the printed lines read as rows, so the PDF tab cuts the same lines into columns
                          # printed lines (L) and transcribed lines of a scanned page (S) are numbered alike
                          "lines": [int(m.group(1)) for r in t.rows if (m := re.search(r"\|[LS](\d+)$", r.key))]
                          if t.page is not None else []}
                         for t in tables]
        note_tables = [t for t in tables if t.classification == "notes"]
        segment_tables = [t for t in tables if t.classification == "segments"]
        tables = [t for t in tables if t.classification in ("pnl", "bs", "projections", "other", "cashflow")]
        tables = self._at_year_end(tables, state.deal, notes)
        tables = self._drop_non_statements(tables, notes, mapper.load_client_memory(state.deal.client))
        tables, scenario_tables = self._pick_scenario(tables, answers, questions, notes)
        tables = self._drop_duplicate_statements(tables, {t.file for t in note_tables}, notes)
        fin_tables = [t for t in tables if t.classification != "cashflow"]
        supporting = self._supporting(state)
        if not fin_tables and any(f.name not in own for f, found, _ in read_files if found):
            saved_tables = [self._table_record(t, next((f.fs_version for f in state.files
                                                         if f.original_name == t.file), 1))
                            for t in statement_tab_tables]
            return AgentResult(updates={"supporting": supporting,
                                        "financials": Financials(statement_tables=saved_tables)},
                               questions=questions, notes=notes)
        if not fin_tables:
            questions.append(Question(id=_qid("no_tables"), agent=self.name, field_path="financials",
                                      blocking=True, title="No financial tables found", text="No financial tables with year columns were found in "
                                      "the uploaded files. Which file holds the P&L and balance sheet?"))
            saved_tables = [self._table_record(t, next((f.fs_version for f in state.files
                                                         if f.original_name == t.file), 1))
                            for t in statement_tab_tables]
            return AgentResult(updates={"supporting": supporting,
                                        "financials": Financials(statement_tables=saved_tables)},
                               questions=questions, notes=notes)
        ctx.log(f"found {len(fin_tables)} table(s): " + "; ".join(t.where for t in fin_tables))

        # 2. units
        table_units: dict[str, str | None] = {}
        for t in fin_tables:
            qid = _qid("unit", t.where)
            ans = answers.get(qid)
            unit = _option_id(ans) if ans else t.unit
            if unit is None:
                questions.append(Question(
                    id=qid, agent=self.name, field_path=f"financials.unit.{t.where}", blocking=True,
                    title=f"Unit of {t.where}",
                    text=f"What unit are the figures in {t.where} in? No unit caption was found.",
                    options=[f"{lab} [{code}]" for code, lab in UNIT_OPTIONS]))
            table_units[t.where] = unit

        # 3. map
        decisions, row_map = self._map(state, ctx, fin_tables, answers, notes)
        fin_tables = self._without_rejected(fin_tables, row_map, answers, questions, notes)
        self._side_not_stated(fin_tables, row_map)
        face_keys = {r.key for t in fin_tables for r in t.rows}

        # 3b. notes to accounts: break face lines into their constituents where the note adds up
        splits, split_views = self._note_splits(state, ctx, fin_tables, note_tables, row_map, table_units,
                                                answers, decisions, questions, notes, base_unit)

        # 4–5. normalise + merge
        hist: dict[str, dict[str, Val[float]]] = {}
        proj: dict[str, dict[str, Val[float]]] = {}
        raw_inputs: dict[str, dict[str, list[tuple[float, SourceRef, str, SourceRow]]]] = defaultdict(lambda: defaultdict(list))
        source_totals: dict[str, dict[str, tuple[float, str]]] = defaultdict(dict)
        client_totals: dict[str, dict[str, dict]] = defaultdict(dict)      # the cell behind each source total
        total_rank: dict[tuple[str, str], int] = {}     # where each client total came from: lower is better
        total_src: dict[tuple[str, str], tuple] = {}    # (file, sheet, page) of the client total kept
        fallback: dict[str, dict[str, list]] = defaultdict(lambda: defaultdict(list))
        table_summaries = []
        checks = []
        for t in fin_tables:
            unit = table_units[t.where]
            table_summaries.append({"where": t.where, "classification": t.classification, "orientation": t.orientation,
                                    "unit": unit, "unit_evidence": t.unit_evidence, "periods": [p for p in t.periods if not p.startswith("I:")],
                                    "interim": dict(t.interim),
                                    "interim_partial": sorted(getattr(t, "interim_partial", set())),
                                    "period_annual": sorted(getattr(t, "period_annual", set())),
                                    "interim_values": {r.key: {p: v for p, v in r.values.items() if p.startswith("I:")}
                                                       for r in t.rows if any(p.startswith("I:") for p in r.values)},
                                    "rows": len(t.rows)})
            import copy
            annual_table = copy.deepcopy(t)
            for annual_row in annual_table.rows:
                annual_row.values = {p: v for p, v in annual_row.values.items() if not p.startswith("I:")}
                annual_row.cells = {p: v for p, v in annual_row.cells.items() if not p.startswith("I:")}
            checks += reconcile.source_arithmetic(annual_table, abs_tol=0.5)
            if getattr(t, "closing_only", False):
                continue
            if unit is None:
                continue
            flip = self._sign_flips(t, row_map)
            for row in t.rows:
                dec = row_map.get(row.key)
                if not dec or not dec.fsa_id or dec.fsa_id in (mapper.IGNORE, "unmapped"):
                    continue
                li = fsa.by_id().get(dec.fsa_id)
                if li is None:
                    continue
                for period, v in row.values.items():
                    if period.startswith("I:"):
                        continue
                    try:
                        val = units.convert(v, unit, base_unit)
                    except ValueError:
                        continue
                    if li.is_subtotal:
                        # the client's figure a check compares with: an actual year's comes from the face
                        # statement before any other table (a plan, a summary in the notes), whatever the file order
                        rank = _total_rank(t, period)
                        if rank < total_rank.get((li.id, period), 99):
                            total_rank[(li.id, period)] = rank
                            total_src[(li.id, period)] = (t.file, t.sheet, t.page)
                            client_totals[li.id][period] = _part(t, row, period, unit,
                                                                 -1 if li.statement == "bs" and val < 0 else 1)
                            source_totals[li.id][period] = (abs(val) if li.statement == "bs" else val,
                                                            f"{t.where} {row.cells.get(period, '')}")
                        if li.fallback_input:   # used only if the file has no detail lines for it
                            fval = -val if (fsa.is_expense(li.id) and flip.get("_expenses")) else val
                            ref = SourceRef(file=t.file, sheet=t.sheet, page=t.page, cell=row.cells.get(period),
                                            multiplier=units.convert(1, unit, base_unit) * (-1 if fsa.is_expense(li.id) and flip.get("_expenses") else 1),
                                            quote=f"{row.label}: {v:,.2f} {units.LABELS.get(unit, unit)}"[:200])
                            fallback[li.id][period].append((fval, ref, dec.confidence, row,
                                                            [_part(t, row, period, unit, 1 if fval == val else -1)]))
                        continue
                    turned = self._flipped(flip, li)
                    if turned:
                        val = -val
                    plan = splits.get(row.key)
                    if plan and period in plan["ok"]:
                        sign = 1.0 if (val >= 0) == (plan["note_sum"][period] >= 0) else -1.0
                        nt, blk = plan["block"].table, plan["block"]
                        for sub, sd in plan["subs"]:
                            sv = sub.values.get(period)
                            if sv is None:
                                continue
                            sref = SourceRef(file=nt.file, sheet=nt.sheet, page=nt.page, cell=sub.cells.get(period),
                                             multiplier=sign * units.convert(1, plan["unit"], base_unit),
                                             quote=f"{blk.ref} · {sub.label}: {sv:,.2f} "
                                                   f"{units.LABELS.get(plan['unit'], plan['unit'])}"[:200])
                            tagged = dataclasses.replace(sub, label=f"{sub.label} ({blk.ref})")
                            tagged.group = f"{t.file}|{t.sheet or t.page}"   # merge with its face table
                            raw_inputs[sd.fsa_id][period].append(
                                (sign * units.convert(sv, plan["unit"], base_unit), sref, sd.confidence, tagged,
                                 [_part(nt, sub, period, plan["unit"], int(sign))]))
                        continue
                    ref = SourceRef(file=t.file, sheet=t.sheet, page=t.page, cell=row.cells.get(period),
                                    multiplier=units.convert(1, unit, base_unit) * (-1 if self._flipped(flip, li) else 1),
                                    quote=f"{row.label}: {v:,.2f} {units.LABELS.get(unit, unit)}"[:200])
                    raw_inputs[li.id][period].append((val, ref, dec.confidence, row,
                                                      [_part(t, row, period, unit, -1 if turned else 1)]))

        # A total with no detail lines in any file (e.g. projections give one "Tax" line) is carried as its
        # main input line, so the statement still adds up; the reasoning says so.
        pushed: set[tuple[str, str]] = set()
        for sid, per in fallback.items():
            li = fsa.by_id()[sid]
            for period, entries in per.items():
                if not any(period in raw_inputs.get(ref, {}) for _, ref in li.formula):
                    raw_inputs[li.fallback_input][period].extend(entries)
                    pushed.add((li.fallback_input, period))

        from ppa.state.dates import effective_valuation_date
        self._no_actuals_after_valuation(raw_inputs, effective_valuation_date(state)[0], notes)
        self._one_source_per_year(fin_tables, raw_inputs, notes, row_map)
        self._lease_lines_counted_once(raw_inputs, notes)

        # A plan often carries the current year as both "Actual" (P&L) and a plain year (balance sheet).
        # A year that is actual anywhere is actual everywhere: an E figure for it is relabelled A when that
        # line has no A figure, and dropped when it does.
        actual_years = {p[:-1] for per in raw_inputs.values() for p in per if p.endswith("A")}
        relabelled: set[str] = set()
        for fid, per in raw_inputs.items():
            for p in [p for p in per if p.endswith("E") and p[:-1] in actual_years]:
                entries = per.pop(p)
                if p[:-1] + "A" not in per:
                    per[p[:-1] + "A"] = entries
                    relabelled.add(p)
        if relabelled:
            notes.append(f"{', '.join(sorted(relabelled))} treated as actual: the same year is marked actual "
                         "elsewhere in the files.")

        conflicts = []
        # tables that carry the statement's own totals (PBT, total assets...): the face of the accounts
        statement_groups = {f"{t.file}|{t.sheet or t.page}" for t in fin_tables if any(
            (d := row_map.get(r.key)) and d.fsa_id in fsa.by_id() and fsa.by_id()[d.fsa_id].is_subtotal
            for r in t.rows)}
        # reported statements (a titled P&L / balance sheet in a PDF): the latest report's figure for a year wins
        latest_report = self._latest_report_year(fin_tables)
        restated: list[str] = []
        same_doc_picks: list[str] = []
        # tables that hold a plan (estimate columns): for an actual year they never outrank a reported statement
        plan_groups = {f"{t.file}|{t.sheet or t.page}" for t in fin_tables
                       if t.classification == "projections" or any(p.endswith("E") for p in t.periods)}
        rev_chosen: dict[str, list] = {}
        used_entries: list[tuple[str, str, list]] = []      # (fsa id, period, entries) -> Master Data
        rows_of = {id(r): t.rows for t in fin_tables for r in t.rows}       # each source row -> its table's rows
        inside: list[str] = []
        for fid, per in list(raw_inputs.items()):
            for period, entries in per.items():
                by_table: dict[str, list] = defaultdict(list)
                for e in entries:
                    by_table[getattr(e[3], "group", None) or (e[1].file + "|" + str(e[1].sheet or e[1].page))].append(e)
                # the same year can come from several files (e.g. face-only and with-notes copies): when the
                # totals agree, use the most detailed one (most lines, e.g. the note breakdown)
                groups = self._one_figure_per_document(by_table, statement_groups, fid, period, same_doc_picks)
                if period.endswith("A"):
                    groups = self._reported_first(groups, plan_groups)
                    groups = self._later_report_first(groups, latest_report)
                chosen = _without_parts_of_totals(groups[0], period, rows_of, inside)
                if len(groups) > 1:
                    totals = [sum(e[0] for e in g) for g in groups]
                    if not all(reconcile.close(totals[0], x) for x in totals[1:]):
                        if self._is_restatement(groups, latest_report):
                            restated.append(f"{fsa.by_id()[fid].label} {period}")
                        else:
                            conflicts.append((fid, period, groups, totals))
                if fid == segments.AUTO_ID:
                    rev_chosen[period] = chosen      # split into revenue streams below
                    continue
                used_entries.append((fid, period, chosen))
                total = sum(e[0] for e in chosen)
                conf = min((e[2] for e in chosen), key=lambda c: CONF_RANK[c])
                labels = [e[3].label for e in chosen]
                target = hist if period.endswith("A") else proj
                target.setdefault(fid, {})[period] = Val[float](
                    value=round(total, 6), unit=base_unit, period=period, sources=[e[1] for e in chosen],
                    confidence=conf, set_by=self.name,
                    status="suggested" if any(period in getattr(e[3], "corrected", ()) for e in chosen) else "filled",
                    reasoning=("Sum of: " + " + ".join(labels)) if len(labels) > 1 else
                    (f"Only a total was given ('{labels[0]}'); carried as {fsa.by_id()[fid].label}."
                     if (fid, period) in pushed else None))

        # revenue streams -> Revenue Segment 1/2/3, named after the client's own lines
        explicit = {sid: [e[3].label for per in raw_inputs.get(sid, {}).values() for e in per]
                    for sid in segments.SEGMENT_IDS[1:]}
        seg_plan = segments.assign(rev_chosen, explicit)
        for sid, per in seg_plan.values_by_segment.items():
            for period, chosen in per.items():
                used_entries.append((sid, period, chosen))
                conf = min((e[2] for e in chosen), key=lambda c: CONF_RANK[c])
                labels = [e[3].label for e in chosen]
                target = hist if period.endswith("A") else proj
                target.setdefault(sid, {})[period] = Val[float](
                    value=round(sum(e[0] for e in chosen), 6), unit=base_unit, period=period,
                    sources=[e[1] for e in chosen], confidence=conf, status="filled", set_by=self.name,
                    reasoning=("Sum of: " + " + ".join(labels)) if len(labels) > 1 else
                    f"Revenue stream '{segments.clean(labels[0])}' shown as {seg_plan.labels.get(sid, sid)}.")
        notes.extend(seg_plan.notes)

        periods_a = sorted({p for v in hist.values() for p in v})
        periods_e = sorted({p for v in proj.values() for p in v})
        dropped = [p for p in periods_e if p[:-1] + "A" in periods_a]
        if dropped:
            for v in proj.values():
                for p in dropped:
                    v.pop(p[:-1] + "E", None)
            periods_e = [p for p in periods_e if p not in dropped]
            notes.append(f"Projection columns for {', '.join(dropped)} ignored: actuals exist for those years.")

        if inside:
            notes.append(f"{len(inside)} line(s) left out because the client's own total beside them already "
                         "includes them, e.g. " + ", ".join(sorted(set(inside))[:3]) + ".")
        if same_doc_picks:
            notes.append(f"{len(same_doc_picks)} figure(s) appear on more than one page of the same document with "
                         "different amounts (a statement line and a line of its note): the statement page is used, "
                         "e.g. " + ", ".join(same_doc_picks[:3]) + ".")
        if restated:
            notes.append(f"{len(restated)} figure(s) for earlier years differ between annual reports; the later "
                         "report's figure (as restated) is used, e.g. " + ", ".join(restated[:3]) + ".")
        questions += self._conflict_questions([c for c in conflicts if c[1] not in dropped])

        # 6. reconcile
        flat = {fid: {p: v.value for p, v in per.items()} for fid, per in hist.items()}
        for fid, per in proj.items():
            flat.setdefault(fid, {}).update({p: v.value for p, v in per.items()})
        checks += reconcile.subtotal_checks(flat, _same_table_totals(source_totals, total_src, hist, proj),
                                            periods_a + periods_e)
        checks += reconcile.period_checks(periods_a, periods_e)
        zero_lines = sorted({r.label for t in fin_tables for r in t.rows
                             if r.values and all(v == 0 for v in r.values.values())
                             and row_map.get(r.key) and fsa.by_id().get(row_map[r.key].fsa_id or "")
                             and fsa.by_id()[row_map[r.key].fsa_id].statement == "pnl"
                             and fsa.by_id()[row_map[r.key].fsa_id].section in ("cogs", "operating_expenses")})
        explained_gaps: list[dict] = []
        self._unplaced = self._lines_above_profit(fin_tables, row_map, table_units, base_unit)
        questions += self._check_questions(checks, zero_lines, fin_tables, explained_gaps, notes)

        # 7. mapping questions (low confidence, or unmapped and material)
        questions += self._mapping_questions(decisions, fin_tables, flat, base_unit, table_units)
        reported_periods = self._reported_periods(hist, plan_groups)
        questions += self._plan_cross_check(fin_tables, row_map, table_units, base_unit, flat, reported_periods,
                                            plan_groups)

        n_rows = sum(len(t.rows) for t in fin_tables)
        good = sum(1 for d in decisions if d.id in face_keys and d.confidence in ("high", "medium") and d.fsa_id and (
            d.fsa_id != "unmapped" or reconcile.TOTAL_LABEL.match(d.source_label)))
        notes.insert(0, f"Read {len(fin_tables)} table(s), {n_rows} rows: {good} mapped with high/medium "
                        f"confidence ({good / max(n_rows, 1):.0%}).")
        if periods_a or periods_e:
            notes.insert(1, f"Periods: actuals {', '.join(periods_a) or '—'}; projections {', '.join(periods_e) or '—'}"
                            f" — values in {units.LABELS.get(base_unit, base_unit)}.")
        n_fail = sum(1 for c in checks if c.status == "fail")
        notes.insert(2, f"Checks: {sum(1 for c in checks if c.status == 'pass')} passed, {n_fail} failed.")

        if split_views:
            n_split = sum(1 for s in split_views if s["status"] != "kept")
            notes.insert(3, f"Notes to accounts: {n_split} face line(s) split into their constituents"
                            + (f", {len(split_views) - n_split} kept as one line (note doesn't add up)"
                               if len(split_views) > n_split else "") + ".")
        master = self._master_rows(used_entries, [t for t in fin_tables if not getattr(t, "closing_only", False)], row_map, table_units, base_unit, split_views,
                                   splits, checks, periods_a + periods_e, reported_periods, plan_groups)
        master += self._segment_rows(segment_tables, periods_a, periods_e)
        master += self._scenario_rows(scenario_tables, fin_tables, periods_a)
        for g in explained_gaps:         # client total less its own lines: linked to both in the workbook
            g["parts"] = {p: [client_totals[g["gap_of"]][p]] for p in g["values"] if p in client_totals[g["gap_of"]]}
        master += explained_gaps
        for r in master:
            r.setdefault("key", f"{r.get('statement', 'other')}:{mapper.normalise_label(r.get('label', ''))}:"
                         f"{r.get('sources', '')}")
        if segment_tables:
            notes.append("Revenue by segment listed in Master Data as reported ("
                         + ", ".join(sorted({units.LABELS.get(t.unit or "", t.unit or "unit not stated")
                                            for t in segment_tables})) + "), for reference; not added to the FSA.")
        statement_tables = [self._table_record(
                                t, next((f.fs_version for f in state.files if f.original_name == t.file), 1),
                                row_map, table_units.get(t.where), base_unit)
                            for t in statement_tab_tables if t.classification in ("pnl", "bs", "notes")]
        note_gaps = []
        for split in split_views:
            for period in split.get("kept_periods", []):
                vals = split.get("gap_values", {}).get(period, {})
                note_gaps.append({"note": split.get("note_ref"), "face_line": split.get("face_label"),
                                  "period": period, "note_total": vals.get("note"),
                                  "face_amount": vals.get("face"), "file": split.get("face_file"),
                                  "page": split.get("face_page")})
        fin = Financials(historicals=hist, projections=proj, periods_actual=periods_a, periods_estimate=periods_e,
                         unit=base_unit, checks=checks, tables=table_summaries, note_splits=split_views,
                         segment_labels=seg_plan.labels, master_rows=master,
                         statement_tables=statement_tables, note_gaps=note_gaps, client_totals=dict(client_totals),
                         source_tables=source_tables, source_files=[f.name for f, _, _ in read_files])
        found = {k: len(v) for k, v in supporting.items() if k in SUPPORTING_TYPES and v}
        if found:
            notes.append("Supporting schedules found: " + ", ".join(
                f"{k.replace('_', ' ')} ({n})" for k, n in found.items()) + ".")
        if self._model_failures:
            return self._stopped_on_model_failure(ctx, fin, decisions, supporting, questions, notes)
        return AgentResult(updates={"financials": fin, "mapping_log": decisions, "supporting": supporting},
                           questions=questions, notes=notes,
                           stopped=bool(questions) and not (fin.historicals or fin.projections))

    def _stopped_on_model_failure(self, ctx, fin, decisions, supporting, questions, notes) -> AgentResult:
        """A mapping call that failed (usage limit, authentication, network) leaves rows unmapped, so every
        total built from them is wrong while looking finished. The run stops here: no FSA figures (so no
        workbook is written from them), one blocking question, and the reason in the notes. Unit questions
        are kept (they do not depend on the model); questions raised from the incomplete mapping are not."""
        n_fail, n_calls = len(self._model_failures), self._model_calls
        reason = self._model_failures[0][1]
        stop = (f"Stopped: the model could not be reached for {n_fail} of {n_calls} mapping call(s) "
                f"(first error: {reason}). No FSA figures were written. Re-run once the model is available.")
        empty = Financials(unit=fin.unit, tables=fin.tables, periods_actual=fin.periods_actual,
                           periods_estimate=fin.periods_estimate, statement_tables=fin.statement_tables,
                           note_splits=fin.note_splits, note_gaps=fin.note_gaps)
        kept = [q for q in questions if q.id.startswith(_qid("unit"))]
        kept.append(Question(
            # a new id every run, so an answer given while the model was still down never unblocks a later run
            id=_qid("model_unavailable", uuid.uuid4().hex[:8]), agent=self.name, field_path="financials", blocking=True,
            title="The model could not be reached",
            text=(f"The model could not be reached for {n_fail} of {n_calls} mapping call(s). "
                  "Rows it would have mapped are unmapped, so the statements would not add up. Data entry has "
                  "stopped without writing figures. Re-run once the model is available."),
            options=["Re-run now"]))
        return AgentResult(updates={"financials": empty, "mapping_log": decisions, "supporting": supporting},
                           questions=kept, notes=[stop] + notes, stopped=True)

    @staticmethod
    def _table_record(t: SourceTable, version: int, row_map=None, table_unit=None, base_unit=None) -> dict:
        note_number, note_title = None, None
        for row in t.rows:
            m = re.match(r"\s*(?:note|schedule)?\s*(?:no\.?\s*)?(\d{1,2}(?:\.\d{1,2}){0,3})\s*[:.)\-–]?\s+(.+)",
                         row.heading or "", re.I)
            if m:
                note_number, note_title = m.group(1), m.group(2).strip()
                break
        flip = DataEntryAgent._sign_flips(t, row_map or {})
        factor = units.convert(1, table_unit or t.unit, base_unit) if table_unit and base_unit else 1.0
        rows = []
        for r in t.rows:
            dec = (row_map or {}).get(r.key)
            fid = dec.fsa_id if dec else None
            li = fsa.by_id().get(fid or "")
            sign = -1 if li and DataEntryAgent._flipped(flip, li) else 1
            target = li.writes_to if li and li.writes_to else fid
            write_sign = li.write_sign if li and li.writes_to else 1
            rows.append({"label": r.label, "heading": r.heading, "note": r.note,
                         "values": dict(r.values), "cells": dict(r.cells), "fsa_id": fid,
                         "master_fsa_id": target, "client_multiplier": factor * sign * write_sign,
                         "is_total": bool(li and li.is_subtotal) or bool(reconcile.TOTAL_LABEL.match(r.label))
                                     or bool(reconcile.RESULT_LABEL.match(r.label))})
        return {"file": t.file, "sheet": t.sheet, "page": t.page, "as_at": t.as_at, "kind": t.classification,
                "title": t.title, "note_number": note_number, "note_title": note_title, "unit": t.unit,
                "unit_text": t.unit_evidence or units.LABELS.get(t.unit or "", t.unit or "Unit not stated"),
                "periods": list(t.periods), "version": version,
                "rows": rows}

    @staticmethod
    def _one_figure_per_document(by_table, statement_groups, fid, period, picks) -> list:
        """Groups of entries for one FSA line and year, one per source table, most detailed first. Tables of
        the same document never conflict with each other when only one of them is a statement: where they
        disagree (a statement line and one line of its note, a note page read as a table) the statement page
        wins and no question is asked. Two statements of one document that disagree (standalone and
        consolidated, management and audited sheets) and different files are left for the conflict question."""
        by_file: dict[str, list] = defaultdict(list)
        for key, g in by_table.items():
            by_file[g[0][1].file].append((key, g))
        out = []
        for file, gs in by_file.items():
            gs.sort(key=lambda kg: -len(kg[1]))
            totals = [sum(e[0] for e in g) for _, g in gs]
            stmt = [g for k, g in gs if k in statement_groups]
            if len(gs) > 1 and len(stmt) == 1 and not all(reconcile.close(totals[0], x) for x in totals[1:]):
                # exactly one of them is a statement: the others are its notes or schedules
                out.append(stmt[0])
                picks.append(f"{fsa.by_id()[fid].label} {period}")
            else:
                out.extend(g for _, g in gs)
        return sorted(out, key=lambda g: -len(g))

    # ------------------------------------------------------------------ lease lines
    LEASE_PAIRS = (("rou_interest", "finance_costs"), ("rou_depreciation", "d_and_a"))

    @classmethod
    def _lease_lines_counted_once(cls, raw_inputs, notes) -> None:
        """GT's FSA deducts ROU interest and ROU depreciation on their own rows, and finance cost and
        depreciation on theirs. When the lease figure comes from another table (a lease note page) than the
        statement's single finance cost / depreciation line, that line already includes it: left alone, the
        lease amount is deducted twice. The statement line is then reduced by the lease figure, as a separate
        Master Data row; never below zero, and not when the statement shows the lease amount on its own line."""
        def group(e):
            return getattr(e[3], "group", None) or f"{e[1].file}|{e[1].sheet or e[1].page}"
        adjusted = []
        for lease_id, main_id in cls.LEASE_PAIRS:
            for p, lease in list(raw_inputs.get(lease_id, {}).items()):
                main = raw_inputs.get(main_id, {}).get(p)
                if not main or not lease:
                    continue
                main_groups, lease_groups = {group(e) for e in main}, {group(e) for e in lease}
                if main_groups & lease_groups or len(main) != 1:
                    continue          # same table (shown separately), or the statement line is already split
                if p.endswith("E") or {e[1].file for e in lease} != {main[0][1].file}:
                    continue          # a plan's interest may exclude leases; a lease note explains its own report
                if re.search(r"\b(other than|excluding|excl\.?|net of)\b", main[0][3].label, re.I):
                    continue          # the statement line already leaves leases out
                amount = sum(e[0] for e in lease)
                if amount <= 0 or amount > main[0][0]:
                    continue
                row = main[0][3]
                adj = SourceRow(key=f"{row.key}|less:{lease_id}",
                                label=f"Less: {fsa.by_id()[lease_id].label} shown on its own row",
                                values={p: -amount}, cells={}, heading=row.heading)
                adj.group = group(main[0])
                raw_inputs[main_id][p].append((-amount, lease[0][1], main[0][2], adj,
                                               [{**x, "sign": -x["sign"]} for e in lease for x in e[4]]))
                adjusted.append(f"{fsa.by_id()[main_id].label} {p}")
        if adjusted:
            notes.append("Lease amounts from the lease note are already inside the statement line; taken out of "
                         + ", ".join(adjusted) + " so they are deducted once.")

    # ------------------------------------------------------------------ entity scope
    @staticmethod
    def _group_only(tables, notes) -> None:
        """The statements are the reporting entity's own. A table titled as a disclosure about other entities
        (summarised financial information of subsidiaries, associates or joint ventures; interests in other
        entities) is a note, whatever its lines look like: its revenue and profit are not the group's."""
        for t in tables:
            if t.classification in ("pnl", "bs", "other", "projections") and _ABOUT_OTHERS.search(
                    " ".join(x for x in (t.title, t.sheet) if x)):
                t.classification = "notes"
                notes.append(f"{t.where}: read as a note, not as the statements (it is about other entities).")

    @staticmethod
    def _one_scope(tables, notes) -> list:
        """Statements of one entity scope only. When the files hold both consolidated and standalone
        statements (an annual report prints both), the preferred scope is read and every table of the other
        scope, notes included, is left out: the two are different entities, not rival figures for one line.
        Consolidated by default; PPA_STATEMENT_SCOPE=standalone reads the standalone set. When only one scope
        is present it is used, whichever it is."""
        preferred = (config.setting("PPA_STATEMENT_SCOPE", "consolidated") or "consolidated").strip().lower()
        scopes = {t.scope for t in tables if t.scope and t.classification in ("pnl", "bs")}
        if len(scopes) < 2:
            return tables
        use = preferred if preferred in scopes else sorted(scopes)[0]
        other = next(s for s in scopes if s != use)
        kept = [t for t in tables if t.scope != other]
        notes.append(f"Both {use} and {other} statements were uploaded: the {use} statements are used and the "
                     f"{other} ones ({len(tables) - len(kept)} table(s)) are left out.")
        return kept

    # ------------------------------------------------------------------ periods
    @staticmethod
    def _no_actuals_after_valuation(raw_inputs, valuation_date, notes) -> None:
        """A reported (actual) year cannot end more than a year after the valuation date. Such a column is
        a misread header (a day of the month taken for a year), so its figures are dropped."""
        try:
            limit = date.fromisoformat(str(valuation_date)[:10]).year + 1
        except ValueError:
            return
        bad: set[str] = set()
        for per in raw_inputs.values():
            for p in [p for p in per if p.endswith("A") and _fy_of(p) and _fy_of(p) > limit]:
                per.pop(p)
                bad.add(p)
        if bad:
            notes.append(f"Columns read as {', '.join(sorted(bad))} were left out: an actual year cannot be "
                         "after the valuation date.")

    # ------------------------------------------------------------------ reports of different years
    @staticmethod
    def _latest_report_year(fin_tables) -> dict[str, int]:
        """For each file that holds reported statements (a titled P&L or balance sheet page): the latest
        actual year it reports. Used to prefer a later annual report's restated comparatives."""
        out: dict[str, int] = {}
        for t in fin_tables:
            if not (t.in_statements and t.classification in ("pnl", "bs")):
                continue
            years = [_fy_of(p) for p in t.periods if p.endswith("A") and _fy_of(p)]
            if years:
                out[t.file] = max(out.get(t.file, 0), max(years))
        return out

    @staticmethod
    def _later_report_first(groups, latest_report) -> list:
        if len({g[0][1].file for g in groups}) < 2 or not latest_report:
            return groups
        return sorted(groups, key=lambda g: -latest_report.get(g[0][1].file, 0))

    @staticmethod
    def _is_restatement(groups, latest_report) -> bool:
        """Every disagreeing figure comes from a reported statement, and they are in different reports: the
        later report's comparative is the restated figure, which standard practice uses."""
        files = [g[0][1].file for g in groups]
        if not (all(f in latest_report for f in files) and len(set(files)) == len(files)):
            return False
        first, rest = latest_report[files[0]], [latest_report[f] for f in files[1:]]
        return all(first > y for y in rest)      # two reports of the same year are not a restatement

    # ------------------------------------------------------------------ conflicts
    def _conflict_questions(self, conflicts) -> list[Question]:
        """One question per set of files that disagree, listing the lines, not one per line and year."""
        by_files: dict[tuple, list] = defaultdict(list)
        for fid, period, groups, totals in conflicts:
            where = tuple(g[0][1].file + (f" › {g[0][1].sheet}" if g[0][1].sheet else
                                          f" p.{g[0][1].page}" if g[0][1].page else "") for g in groups)
            by_files[tuple(sorted(set(where)))].append((fid, period, where, totals))
        out = []
        for files, items in by_files.items():
            shown = "; ".join(f"{fsa.by_id()[fid].label} {period}: "
                              + ", ".join(f"{w} = {t:,.2f}" for w, t in zip(where, totals))
                              for fid, period, where, totals in items[:6])
            more = f" and {len(items) - 6} more" if len(items) > 6 else ""
            using = items[0][2][0]
            out.append(Question(
                id=_qid("conflict", *files), agent=self.name, field_path="financials.conflicts",
                text=(f"{len(items)} figure(s) differ between {' and '.join(files)}: {shown}{more}. "
                      f"Using {using}. Which file is correct?"),
                options=list(files)))
        return out

    USE, LEAVE = "Yes, use it", "No, leave it out"

    def _without_rejected(self, tables, row_map, answers, questions, notes) -> list:
        """A table the mapping step, seeing every row, says is not a statement is held: none of it is used until
        the analyst says so."""
        out = []
        for t in tables:
            qid = _qid("held_rows", t.where)
            if t.where not in self._rejected or answers.get(qid) == self.USE:
                out.append(t)
                continue
            for r in t.rows:
                d = row_map.get(r.key)
                if d and d.method != "user":
                    d.fsa_id, d.is_subtotal = mapper.IGNORE, False
            notes.append(f"{t.where}: not used: its rows are not lines of a P&L or balance sheet.")
            if qid not in answers:
                questions.append(Question(id=qid, agent=self.name, field_path="files", blocking=False,
                                          text=f"{t.where} was not used: its rows do not look like lines of a P&L or "
                                               "balance sheet. Is it the target's own statement?",
                                          options=[self.USE, self.LEAVE]))
        return out

    def _scanned_pages(self, ctx, f, found, notes, questions) -> list[SourceTable]:
        """Pages of a PDF that are pictures: the model transcribes them (ppa/intake/scanned.py). Without a model
        that reads images, the pages are named in a question."""
        from ppa.intake import scanned
        path = ctx.inputs.path(f.name)
        if path.suffix.lower() != ".pdf":
            return []
        try:
            pages = scanned.picture_pages(path)
        except Exception:
            return []
        if not pages:
            return []
        tables, failed = ([], pages) if ctx.llm is None else scanned.read(
            path, f.original_name, ctx.llm, self.name,
            ctx.llm_dir(self.name, "scanned_" + re.sub(r"[^A-Za-z0-9]+", "_", f.name)[:50]), pages)
        if failed:
            shown = ", ".join(str(p) for p in failed[:8]) + (" ..." if len(failed) > 8 else "")
            questions.append(Question(id=_qid("scanned", f.name), agent=self.name, field_path="files", blocking=False,
                                      text=f"{f.original_name}: pages {shown} are scanned images and could not be "
                                           "read. Upload a text PDF or an Excel copy if these pages hold statements."))
        return tables

    def _checked(self, ctx, state, f, found, file_notes, overrides, answers, questions):
        """Only tables that are the target's own statements go on. What a table is and whose it is comes from the
        table check; code overrules it when the rows do not look like statement lines. What cannot be settled is
        held and asked about, never used on a guess. A sheet the analyst has typed is left as they set it."""
        from ppa.llm.provider import LLMError, PolicyDenied
        path, notes = ctx.inputs.path(f.name), list(file_notes)
        self._model_calls += 1
        try:
            got = reading.read_file(path, f.original_name, found, ctx.llm, self.name,
                                    ctx.llm_dir(self.name, "tables_" + re.sub(r"[^A-Za-z0-9]+", "_", f.name)[:50]),
                                    ctx.log)
        except (LLMError, PolicyDenied) as exc:
            self._model_failures.append((f.original_name, str(exc)[:200]))
            return [], notes + [f"{f.original_name}: not used: its tables could not be identified."]
        if not got:
            return found, notes
        skip: dict[str, set[str]] = {}
        silent: dict[str, set[str]] = {}

        def used(t):
            return {m.group(0) for row in t.rows for c in row.cells.values() if (m := re.match(r"[A-Z]+", c))}
        for t in found:
            r = got.get(reading.ref(t))
            if r and t.sheet and t.sheet not in overrides and t.orientation == "columns":
                if r.reading.content in reading.STATEMENTS and (bad := reading.column_verdict(r, used(t))[0]):
                    skip[t.sheet] = bad
        if skip:
            found, again = tables_from_file(path, f.original_name, overrides, skip)
            notes = list(again)
            left = {t.sheet for t in found}
            for s in skip:
                if s not in left:
                    notes.append(f"{f.original_name} › {s}: not used: none of its columns holds amounts.")
            for t in found:             # another column may have taken the place of the one left out
                r = got.get(reading.ref(t))
                if r and t.sheet in skip and (rest := set().union(*reading.column_verdict(r, used(t)))):
                    silent[t.sheet] = rest
            notes += [f"{f.original_name} › {s}: column(s) {', '.join(sorted(c))} not used: not amounts, or amounts "
                      "with tax where the table also gives them without." for s, c in skip.items()]
        for t in found:
            r = got.get(reading.ref(t))
            if r and t.sheet and t.sheet not in overrides and t.orientation == "columns":
                if rest := reading.column_verdict(r, used(t))[1]:
                    silent.setdefault(t.sheet, set()).update(rest)
        out, assumed = [], []
        for t in found:
            r = got.get(reading.ref(t))
            if r is not None:
                self._mark_totals(t, r.reading.total_rows)
                t.owner = r.reading.entity or r.reading.owner
                if r.reading.owner == "not_stated" and r.reading.content in reading.STATEMENTS:
                    assumed.append(t.sheet or f"p.{t.page}")
            if (t.sheet and t.sheet in overrides) or not reading.is_checked(t):
                out.append(t)
                continue
            if r is None:
                notes.append(f"{t.where}: not used: it could not be identified.")
                continue
            what = r.reading.content
            if what not in reading.STATEMENTS:
                notes.append(f"{t.where}: not a financial statement.")
                continue
            use, why = reading.ownership(r)
            if use == "use" and what in ("pnl", "bs") and not self._has_statement_lines(t):
                use, why = "hold", "few of its lines are lines of a P&L or balance sheet"
            if use == "use" and t.sheet in silent:
                use, why = "hold", f"it is not clear what column {', '.join(sorted(silent[t.sheet]))} holds"
            qid = _qid("held", f.name, reading.ref(t))
            if use == "hold":
                given = answers.get(qid)
                if given is None:
                    questions.append(Question(id=qid, agent=self.name, field_path="files", blocking=False,
                                              text=f"{t.where} was not used: {why}. Is it the target's own statement?",
                                              options=[self.USE, self.LEAVE]))
                use = "use" if given == self.USE else "leave"
            if use != "use":
                notes.append(f"{t.where}: not used: {why}.")
                continue
            if what == "notes" and r.reading.confidence in ("high", "medium"):
                # notes break face lines down; they are never statements of their own, whatever their rows look like
                t.classification, t.classification_confidence = "notes", r.reading.confidence
            elif what in ("pnl", "bs") and t.classification not in ("projections", "notes", what):
                t.classification, t.classification_confidence = what, r.reading.confidence
            elif what in ("segments", "cashflow") and t.classification in ("pnl", "bs", "other"):
                t.classification = what
            out.append(t)
        self._companies[f.name] = reading.company_of(
            r for t in out if t.sheet not in overrides and (r := got.get(reading.ref(t))))
        used = {t.sheet or f"p.{t.page}" for t in out}
        if assumed := [a for a in assumed if a in used]:
            notes.append(f"{f.original_name}: no company is named for {', '.join(assumed)}; assumed to be the target's.")
        return out, notes

    @staticmethod
    def _mark_totals(t, numbers: list[int]) -> None:
        """Mark the rows the model called totals: sheet row numbers, or a PDF table's own line order."""
        if t.orientation != "columns":
            return
        by_no = defaultdict(list)
        for i, r in enumerate(t.rows, 1):
            m = re.search(r"(\d+)$", r.key) if t.sheet else None
            by_no[int(m.group(1)) if m else i].append(r)
        for n in numbers:
            if len(by_no.get(n, [])) == 1:         # both sides of a two-sided sheet share a row number
                by_no[n][0].said_total = True

    @staticmethod
    def _has_statement_lines(t) -> bool:
        lines = [r for r in t.rows if not (reconcile.TOTAL_LABEL.match(r.label) or reconcile.RESULT_LABEL.match(r.label))]
        known = sum(1 for r in lines if mapper.deterministic_match(r.label, None, {}) is not None)
        return not lines or known * 4 >= len(lines)

    @staticmethod
    def _at_year_end(tables, deal, notes) -> list:
        """Promote exact dated columns to annual periods only when they match the deal year-end."""
        from datetime import date
        fye = getattr(deal, "fiscal_year_end", None) or "03-31"
        try:
            month, day = map(int, fye.split("-"))
        except (TypeError, ValueError):
            month, day = 3, 31
        for table in tables:
            interim = dict(getattr(table, "interim", {}) or {})
            for key, iso in dict(getattr(table, "period_dates", {}) or {}).items():
                if key in getattr(table, "period_annual", set()):
                    continue
                try:
                    dated = date.fromisoformat(iso)
                    annual = (dated.month, dated.day) == (month, day)
                except ValueError:
                    annual = False
                if annual and f"I:{iso}" not in getattr(table, "interim_partial", []):
                    continue
                interim_key = f"I:{iso}"
                for row in table.rows:
                    if key in row.values:
                        row.values[interim_key] = row.values.pop(key)
                        row.cells[interim_key] = row.cells.pop(key, "")
                table.periods = [interim_key if p == key else p for p in table.periods]
                interim[interim_key] = iso
            for key, iso in list(interim.items()):
                if key in getattr(table, "interim_partial", set()):
                    continue
                try:
                    dated = date.fromisoformat(iso)
                    annual = date(dated.year, month, day) == dated
                except ValueError:
                    annual = False
                if not annual:
                    continue
                year = dated.year
                period = f"FY{year % 100:02d}A"
                for row in table.rows:
                    if key in row.values:
                        row.values[period] = row.values.pop(key)
                        row.cells[period] = row.cells.pop(key, "")
                table.periods = [period if p == key else p for p in table.periods]
                interim.pop(key, None)
            table.interim = interim
            table.periods = [p for p in table.periods if not p.startswith("I:")] + list(interim)
            for iso in interim.values():
                message = f"Statement column {iso} was kept as interim, not a full year."
                if message not in notes:
                    notes.append(message)
        out = []
        for t in tables:
            partial_one = t.one_period and t.as_at and f"I:{t.as_at[:10]}" in getattr(t, "interim_partial", [])
            if t.one_period and t.as_at and (int(t.as_at[5:7]) != month or partial_one):
                # a statement for part of a year is kept as that part year (the year-to-date column), never a year
                key = f"I:{t.as_at[:10]}"
                for row in t.rows:
                    row.values = {key: v for v in row.values.values()}
                    row.cells = {key: c for c in row.cells.values()}
                t.periods, t.interim = [key], {key: t.as_at[:10]}
            if t.classification == "bs" and t.periods and all(p.startswith("I:") for p in t.periods):
                t.closing_only = True
                notes.append(f"{t.where} is kept for the closing balance sheet only.")
            out.append(t)
        return out

    # ------------------------------------------------------------------ what counts as a statement
    @staticmethod
    def _drop_non_statements(tables, notes, memory: dict | None = None) -> list:
        """A table the classifier could not place ('other': no statement wording in its name or lines) feeds
        the FSA only if its content is statement lines: at least a quarter of its line rows are known FSA lines
        by synonym or close match. A customer summary, a headcount table or a list of entities is not, and
        its rows would otherwise go to the model and could land on revenue. Decided from the rows, in code."""
        out = []
        for t in tables:
            if t.classification != "other" and not t.one_period:
                out.append(t)
                continue
            lines = [r for r in t.rows if not (reconcile.TOTAL_LABEL.match(r.label) or reconcile.RESULT_LABEL.match(r.label))]
            known = sum(1 for r in lines if mapper.deterministic_match(r.label, None, memory or {}) is not None)
            # a quarter is enough: statement wording outside the synonyms (US GAAP, Ind AS) still goes to the
            # model; a list of customers, entities or employees has no statement line at all
            if lines and known * 4 >= len(lines):
                out.append(t)
            else:
                notes.append(f"Not read as a financial statement: {t.where} ({known} of {len(lines)} lines are "
                             "P&L or balance sheet lines). Set its type in the file panel to include it.")
        return out

    # ------------------------------------------------------------------ reported statements vs plan
    @staticmethod
    def _one_source_per_year(fin_tables, raw_inputs, notes, row_map=None) -> None:
        """Each statement takes each year from one source, so the same cost is never counted twice under two
        names (travel shown separately in the plan, inside other expenses in the accounts).

        A source is a file's statement: its reported tables (only actual years) or its plan tables (actuals and
        projections side by side, or projections only), whatever pages or sheets they run over. It is detailed
        when it has the lines that make up the statement: revenue and an operating cost, or asset lines. A
        source with only headline figures (an offer letter's revenue, profit and net worth) is a summary.
        Order: detailed reported, detailed plan, summary reported, summary plan. Whether the lines reconcile
        plays no part: a gap in our own mapping must not hand an audited year to a plan.
        A table that is only a part of a statement (a revenue split) is left to the line-by-line choice."""
        ends = {"pnl": {"pbt", "pat"}, "bs": {"total_assets", "total_equity_and_liabilities"}}
        by_id, row_map = fsa.by_id(), row_map or {}

        def is_plan(t) -> bool:
            est = any(p.endswith("E") for p in t.periods)
            return t.classification == "projections" or (est and any(p.endswith("A") for p in t.periods))
        source_of = {f"{t.file}|{t.sheet or t.page}": (t.file, is_plan(t)) for t in fin_tables}
        key_source = {r.key: (t.file, is_plan(t)) for t in fin_tables for r in t.rows}
        seen: dict[tuple, set[str]] = defaultdict(set)         # (statement, year, source) -> what it has
        for t in fin_tables:
            for r in t.rows:
                li = by_id.get((row_map.get(r.key).fsa_id if row_map.get(r.key) else None) or "")
                if li is None:
                    continue
                for p, v in r.values.items():
                    if p.startswith("I:") or not v:
                        continue
                    has = seen[(li.statement, p[2:4], source_of[f"{t.file}|{t.sheet or t.page}"])]
                    if li.id in ends[li.statement]:
                        has.add("end")
                    if li.statement == "pnl" and li.section == "income":
                        has.add("revenue")
                    if li.section in ("cogs", "operating_expenses"):
                        has.add("cost")
                    if li.section.endswith("_assets") and not li.is_subtotal:
                        has.add("assets")
                    if li.statement == "bs":
                        has.add("bs")
        choice: dict[tuple[str, str], tuple] = {}
        whole: dict[tuple[str, str], set] = defaultdict(set)
        for (stmt, yr, src), has in seen.items():
            detailed = {"revenue", "cost"} <= has if stmt == "pnl" else "assets" in has
            # a plan is a source even when it gives only some lines; a reported table must be a statement
            if not (detailed or "end" in has or src[1]):
                continue
            whole[(stmt, yr)].add(src)
            rank = (0 if detailed and not src[1] else 1 if detailed else 2 if not src[1] else 3)
            choice[(stmt, yr)] = min(choice.get((stmt, yr), (9,)), (rank,))
        left_out: dict[tuple[str, str], set[str]] = defaultdict(set)
        for fid, per in raw_inputs.items():
            stmt = by_id[fid].statement if fid in by_id else None
            for p in list(per):
                at = (stmt, p[2:4])
                if at not in choice:
                    continue
                best = choice[at][0]
                keep = []
                for e in per[p]:
                    src = key_source.get(getattr(e[3], "key", None)) or source_of.get(getattr(e[3], "group", None))
                    if src is None or src not in whole[at]:
                        keep.append(e)                 # a part of a statement
                        continue
                    has = seen[(stmt, p[2:4], src)]
                    detailed = {"revenue", "cost"} <= has if stmt == "pnl" else "assets" in has
                    if (0 if detailed and not src[1] else 1 if detailed else 2 if not src[1] else 3) == best:
                        keep.append(e)
                    else:
                        left_out[(stmt, "Plan" if src[1] else "Summary")].add(f"FY{p[2:4]}")
                if keep:
                    per[p] = keep
                else:
                    del per[p]
        for (stmt, what), years in sorted(left_out.items()):
            why = "the reported statements cover" if what == "Plan" else "a statement with its cost and asset lines covers"
            notes.append(f"{what} figures for {', '.join(sorted(years))} not used in the "
                         f"{'P&L' if stmt == 'pnl' else 'balance sheet'}: {why} "
                         f"{'that year' if len(years) == 1 else 'those years'}.")

    # ------------------------------------------------------------------ totals and lines that fit nowhere
    @staticmethod
    def _count_once(t, row_map) -> set[str]:
        """A total and its parts never both feed the FSA. Totals are proved from the figures, whatever the label
        ("Net sales" = three product lines). The parts are used, being the detail; the total is used when a part
        has no FSA line, or when a deduction turns a gross figure into it (gross sales, less tax, net sales).
        Lines an analyst has placed are left as they are. Returns the keys of the rows set aside."""
        by_id = fsa.by_id()
        aside: set[str] = set()

        def li(i):
            d = row_map.get(t.rows[i].key)
            return by_id.get(d.fsa_id or "") if d else None
        results = {i for i, r in enumerate(t.rows) if reconcile.RESULT_LABEL.match(r.label)
                   or (li(i) is not None and li(i).is_subtotal)}
        found = reconcile.proven_totals(t.rows, 0.5, results)
        for tot in found:
            head = li(tot.row)
            one = {li(i).id if li(i) is not None else None for i in tot.parts}
            if (tot.partial and head is not None and head.is_subtotal and len(one) == 1 and None not in one
                    and not by_id[next(iter(one))].is_subtotal
                    and row_map[t.rows[tot.row].key].method != "user"):
                # the parts all go to one line, and the total also covers a period they leave empty (a plan's
                # half-year column printed as a total only): the total is that line, the parts its detail
                d = row_map[t.rows[tot.row].key]
                d.fsa_id, d.is_subtotal, d.confidence, d.reasoning = next(iter(one)), False, "medium", ""
                head = li(tot.row)
            if head is None or head.is_subtotal:
                continue
            same = [i for i in tot.parts if li(i) is not None and li(i).section == head.section]
            if not same or any(li(i) is not None and li(i).section != head.section for i in tot.parts) and not tot.net:
                continue
            # the total is used when it holds more than its parts: a deduction, a part with no FSA line, or a
            # period only the total covers
            use_total = tot.net or len(same) < len(tot.parts) or tot.partial
            label = t.rows[tot.row].label
            for i in (tot.parts if use_total else [tot.row]):
                d = row_map[t.rows[i].key]
                if d.method == "user":
                    continue
                d.fsa_id, d.is_subtotal, d.confidence = mapper.IGNORE, False, "medium"
                aside.add(t.rows[i].key)
                d.reasoning = (f"Already inside '{label}', which is used." if use_total else
                               f"Equals the sum of the {len(tot.parts)} lines beside it, which are used.")
        proved = {t.rows[x].key for tot in found for x in (tot.row, *tot.parts)}
        for r in t.rows:
            d = row_map.get(r.key)
            x = by_id.get(d.fsa_id or "") if d else None
            if r.said_total and r.key not in proved and x is not None and not x.is_subtotal and d.method != "user" \
                    and any(li(i) is not None and li(i).section == x.section and t.rows[i] is not r
                            for i in range(len(t.rows))):
                d.confidence = "low"
                d.reasoning = "Looks like a total, but the lines beside it do not add up to it. " + (d.reasoning or "")
        return aside

    @staticmethod
    def _total_as_line(t, row_map) -> None:
        """A total whose parts are not in the table ("Total employee cost" in a plan) is that line, when it
        names one FSA line and nothing else in the table feeds it. A total of mixed lines names none."""
        by_id = fsa.by_id()
        taken = {row_map[r.key].fsa_id for r in t.rows if r.key in row_map}
        hint = t.classification if t.classification in ("pnl", "bs") else None
        for r in t.rows:
            d = row_map.get(r.key)
            if d is None or d.method != "none" or not reconcile.TOTAL_LABEL.match(r.label):
                continue
            name = re.sub(r"^\s*(?:sub[\s-]?)?total\s*(?:of\s+)?[:\-]?\s*", "", r.label, flags=re.I)
            if re.fullmatch(r"(?:other |operating )?(?:expenses?|expenditure|costs?|income|assets|liabilities)\W*", name, re.I):
                continue
            m = mapper.deterministic_match(name, hint, {})
            li = by_id.get(m.fsa_id) if m else None
            if li is None or li.is_subtotal or li.id in taken:
                continue
            d.fsa_id, d.method, d.confidence, d.statement = li.id, m.method, "medium", li.statement
            d.reasoning = f"Only the total is given in this table; used as {li.label}."
            taken.add(li.id)

    @staticmethod
    def _place_leftovers(t, row_map, aside: set[str]) -> None:
        """A line that fits no single FSA row ("Deposits, deferred tax and long-term provisions") but is needed
        for the client's own printed total goes to the 'other' row of its section, marked for review. Proved from
        the figures: the lines already placed fall short of the total by exactly it."""
        by_id = fsa.by_id()

        def li(r):
            d = row_map.get(r.key)
            return by_id.get(d.fsa_id or "") if d else None
        placed = {r.key: li(r) for r in t.rows}
        loose = [(i, r) for i, r in enumerate(t.rows)
                 if placed[r.key] is None and r.values and row_map.get(r.key) and row_map[r.key].method == "llm"
                 and not reconcile.TOTAL_LABEL.match(r.label) and not reconcile.RESULT_LABEL.match(r.label)
                 and r.key not in aside]
        if not loose:
            return

        def home(i, r) -> str | None:
            """The 'other' row for row i, from its headings, its wording and the lines printed next to it."""
            near = sorted(((abs(j - i), j) for j, x in enumerate(t.rows)
                           if placed[x.key] is not None and not placed[x.key].is_subtotal))
            by_heading = [placed[t.rows[j].key] for _, j in near if t.rows[j].heading == r.heading]
            beside = by_heading or [placed[t.rows[j].key] for _, j in near]
            if not beside or beside[0].statement == "pnl":
                return "other_expenses" if beside and fsa.is_expense(beside[0].id) else None
            words = f"{r.section} {r.heading}".lower()
            side = ("liabilities" if "liabilit" in words and "asset" not in words else
                    "assets" if "asset" in words and "liabilit" not in words else
                    "assets" if beside[0].section.endswith("assets") else "liabilities")
            text = f"{r.section} {r.label}".lower()
            if re.search(r"non[\s-]?current|long[\s-]?term", text):
                return f"other_non_current_{side}"
            if re.search(r"\bcurrent|short[\s-]?term|held for sale", text):
                return f"other_current_{side}"
            pos = next((x.section for x in beside if x.section.endswith(side)), "")
            return f"other_non_current_{side}" if pos.startswith("non_current") else f"other_current_{side}"

        def short_by(target, members) -> dict[str, float]:
            out = {}
            for p, v in target.values.items():
                if p.startswith("I:"):
                    continue
                parts = [abs(x.values[p]) if placed[x.key].statement == "pnl" else x.values[p]
                         for x in members if x.values.get(p) is not None]
                out[p] = abs(v) - abs(sum(parts))
            return out
        homes = {r.key: home(i, r) for i, r in loose}
        targets = []
        funding = {"equity", "non_current_liabilities", "current_liabilities"}
        assets = next((r for r in t.rows if placed[r.key] is not None and placed[r.key].id == "total_assets"), None)
        for i, r in enumerate(t.rows):
            s = placed[r.key]
            if (s is None and assets is not None and any(r.values.values()) and r.values.keys() == assets.values.keys()
                    and reconcile.TOTAL_LABEL.match(r.label)
                    and all(reconcile.close(v, assets.values[p], 0.5) for p, v in r.values.items())):
                # "Total funding", "Total sources": a total equal to total assets in every year is the other side
                targets.append((r, [x for x in t.rows if placed[x.key] is not None and not placed[x.key].is_subtotal
                                    and placed[x.key].section in funding], funding))
            elif s is not None and s.is_subtotal and s.statement == "bs":
                secs = {"total_assets": {"non_current_assets", "current_assets"},
                        "total_equity_and_liabilities": funding
                        }.get(s.id, {s.section})
                if s.id in ("total_assets", "total_equity_and_liabilities") or s.id == f"total_{s.section}":
                    targets.append((r, [x for x in t.rows if placed[x.key] is not None and not placed[x.key].is_subtotal
                                        and placed[x.key].section in secs], secs))
            elif re.match(r"^\s*total\s+(?:operating\s+)?(?:expenses?|expenditure|costs?)\b", r.label, re.I):
                targets.append((r, [x for x in t.rows[:i] if placed[x.key] is not None
                                    and not placed[x.key].is_subtotal and fsa.is_expense(placed[x.key].id)], {"operating_expenses"}))
        for target, members, secs in targets:
            cands = [r for _, r in loose if homes[r.key] in by_id and by_id[homes[r.key]].section in secs
                     and (row_map[r.key].fsa_id not in by_id)]
            gap = short_by(target, members)
            for group in ([cands] if cands else []) + [[c] for c in cands if len(cands) > 1]:
                hit = [p for p, g in gap.items() if any(r.values.get(p) for r in group)
                       and reconcile.close(g, sum(abs(r.values.get(p, 0.0)) if by_id[homes[r.key]].statement == "pnl"
                                                  else r.values.get(p, 0.0) for r in group), 0.5)]
                if not hit:
                    continue
                for r in group:
                    d, to = row_map[r.key], by_id[homes[r.key]]
                    d.fsa_id, d.statement, d.confidence = to.id, to.statement, "low"
                    d.reasoning = (f"No row of its own on GT's sheet. '{target.label}' adds up only with it, so it is "
                                   f"on {to.label}.")
                break

    # ------------------------------------------------------------------ Master Data sheet
    @staticmethod
    def _master_rows(used_entries, fin_tables, row_map, table_units, base_unit, split_views, splits, checks,
                     periods, reported_periods: set | None = None, plan_groups: set | None = None) -> list[dict]:
        """Every client line item, as reported, with the FSA line it feeds and year-wise figures in the deal
        unit (GT's sign: expenses positive). The FSA input cells sum these rows by FSA line (SUMIFS), so
        the FSA sheets can never disagree with this sheet. Lines that feed nothing are listed too."""
        by_id = fsa.by_id()
        rows: dict[tuple, dict] = {}
        order: list[tuple] = []
        used_keys: set[str] = set()

        def where(ref: SourceRef) -> str:
            return ref.file + (f" › {ref.sheet}" if ref.sheet else "") + (f" p.{ref.page}" if ref.page and not ref.sheet else "")

        for fid, period, entries in used_entries:
            li = by_id[fid]
            target, sign = (li.writes_to, li.write_sign) if li.writes_to else (fid, 1)
            for val, ref, conf, row, parts in entries:
                key = (li.statement, target, mapper.normalise_label(segments.clean(row.label)) or row.label)
                r = rows.get(key)
                if r is None:
                    r = rows[key] = {"statement": li.statement, "fsa_id": target, "label": row.label,
                                     "heading": getattr(row, "heading", "") or "", "sources": [], "review": [],
                                     "values": {}, "parts": {}, "role": "input"}
                    order.append(key)
                r["values"][period] = round(r["values"].get(period, 0.0) + sign * val, 6)
                r["parts"].setdefault(period, []).extend({**x, "sign": x["sign"] * sign} for x in parts)
                w = where(ref)
                if w not in r["sources"]:
                    r["sources"].append(w)
                d = row_map.get(row.key)
                if conf == "low" or (d and d.confidence == "low"):
                    msg = "Check the FSA line."
                    if msg not in r["review"]:
                        r["review"].append(msg)
                if li.writes_to:
                    note = f"No {li.label} row on GT's sheet: shown on {by_id[target].label}" + (" as a negative." if sign < 0 else ".")
                    if note not in r["review"]:
                        r["review"].append(note)
                used_keys.add(getattr(row, "key", ""))

        out = [rows[k] for k in order]
        # the level of each line: a note line is the smallest level and is what the FSA sheets add up; a face
        # line broken down by its note is shown for the check only; a face line with no note is used as it is
        note_keys = {sb.key for plan in splits.values() for sb, _ in plan["subs"]}
        note_labels = {mapper.normalise_label(segments.clean(sb.label)) for plan in splits.values() for sb, _ in plan["subs"]}
        for r in out:
            r["level"] = "Note" if mapper.normalise_label(segments.clean(r["label"])) in note_labels else "Face"
        # client lines that feed no FSA line: totals (check only), split face lines, ignored / unmapped lines
        kept_flag = {v["face_key"]: v["review"] for v in split_views if v.get("review")}
        split_keys = {k for k, plan in splits.items() if plan["ok"]}
        src_fail = defaultdict(list)
        for c in checks:
            if c.id.startswith("src:") and c.status == "fail":
                src_fail[c.id.split(":", 1)[1].rsplit(":", 1)[0]].append(c.period)
        for t in fin_tables:
            unit = table_units.get(t.where)
            if unit is None:
                continue
            stmt = "bs" if t.classification == "bs" else "pnl"
            # a plan's columns for years the reported statements give are not shown: the plan is not their source
            skip = (reported_periods or set()) if f"{t.file}|{t.sheet or t.page}" in (plan_groups or set()) else set()
            for row in t.rows:
                if row.key in used_keys and row.key not in kept_flag:
                    continue
                d = row_map.get(row.key)
                vals, parts = {}, {}
                for p_, v in row.values.items():
                    if p_.startswith("I:") or p_ in skip:
                        continue
                    # a plan column for a year that is actual elsewhere is shown in that year's column
                    col = p_[:-1] + "A" if p_ not in periods and p_[:-1] + "A" in periods \
                        and p_[:-1] + "A" not in row.values else p_
                    try:
                        vals[col] = round(units.convert(v, unit, base_unit), 6)
                        parts[col] = [_part(t, row, p_, unit, 1)]
                    except ValueError:
                        pass
                if row.key in kept_flag:      # used on the face; attach the note flag to its Master row
                    for r in out:
                        if row.label == r["label"] and kept_flag[row.key] not in r["review"]:
                            r["review"].append(kept_flag[row.key])
                    continue
                li = by_id.get(d.fsa_id) if d and d.fsa_id else None
                if row.key in split_keys:
                    role, why = "split", ""
                elif li and li.is_subtotal:
                    role, why = "total", "Check only."
                elif d and d.fsa_id == mapper.IGNORE:
                    role, why = "unused", "Not used."
                elif reconcile.TOTAL_LABEL.match(row.label) or reconcile.RESULT_LABEL.match(row.label):
                    role, why = "total", "Check only."
                else:
                    role, why = "unused", "Choose an FSA line."
                review = [why]
                if row.key in src_fail:
                    review.append(f"Client total does not equal the lines above it ({', '.join(src_fail[row.key])}).")
                out.append({"statement": stmt, "fsa_id": d.fsa_id if role == "split" and li else None,
                            "label": row.label, "heading": row.heading or "",
                            "sources": [f"{t.where}"], "review": [x for x in review if x], "values": vals, "parts": parts,
                            "role": role, "level": "Face total" if role == "split" else
                            ("Note" if row.key in note_keys else "Face")})
        for r in out:
            r["review"] = " ".join(r["review"])
            r["sources"] = "; ".join(r["sources"])
        stmt_order = {"pnl": 0, "bs": 1}
        pos = {li.id: i for i, li in enumerate(fsa.catalog())}
        out.sort(key=lambda r: (stmt_order.get(r["statement"], 2), r["role"] != "input",
                                pos.get(r["fsa_id"] or "", 999)))
        return out

    @staticmethod
    def _segment_rows(segment_tables, periods_a, periods_e) -> list[dict]:
        """Revenue / results by segment, kept in the unit and currency the file uses (e.g. USD mn), as
        reference rows. They feed no FSA cell: GT's revenue rows stay in the deal's currency."""
        out, seen = [], set()
        actual_years = {p[:-1] for p in periods_a}
        for t in segment_tables:
            unit = units.LABELS.get(t.unit or "", t.unit or "unit not stated")
            part = "Revenue by segment"       # exchange filings list segment revenue, then segment results
            for row in t.rows:
                this_part = part
                if re.match(r"^\s*(total\s+)?(revenue from operations|segment revenue|total revenue)\b",
                            segments.clean(row.label), re.I):
                    part = "Segment results"     # rows after the revenue total are results
                vals, parts = {}, {}
                for p_, v in row.values.items():
                    if v is None:
                        continue
                    col = p_[:-1] + "A" if p_.endswith("E") and p_[:-1] in actual_years else p_
                    vals[col], parts[col] = v, [_part(t, row, p_, t.unit, 1)]
                key = (this_part, row.label, tuple(sorted(vals.items())))
                if not vals or key in seen:
                    continue
                seen.add(key)
                is_rate = bool(re.search(r"\b(usd|inr|eur|gbp)\s*/\s*(usd|inr|eur|gbp)|exchange rate|fx\b", row.label, re.I))
                out.append({"statement": "pnl", "fsa_id": None, "role": "reference",
                            "label": f"{segments.clean(row.label)} ({'rate' if is_rate else unit})",
                            "heading": this_part,
                            "sources": t.where, "values": vals, "parts": parts,
                            "review": ("Exchange rate assumed in the file (reference)." if is_rate else
                                       f"Segment figure as reported, in {unit}; reference only, not added to the FSA.")})
        return out

    # ------------------------------------------------------------------ scenarios
    @staticmethod
    def scenario_of(t: SourceTable) -> str | None:
        """'base', 'bear'... when a table is labelled as one case of a plan (sheet name first, then title)."""
        for text in (t.sheet or "", t.title or ""):
            m = _SCENARIO.search(text)
            if m:
                return next(g for g in m.groups() if g).lower()
        return None

    def _pick_scenario(self, tables, answers, questions, notes):
        """A plan with several cases (Base / Bear / Upside...) has one statement per case for the same years.
        GT's FSA holds one: the base case. The others stay visible in Master Data as reference rows.
        Only when no case is called 'base' is the analyst asked which one feeds the FSA."""
        groups = defaultdict(list)
        for t in tables:
            sc = self.scenario_of(t)
            if sc:
                groups[(t.file, t.classification)].append((sc, t))
        drop: list = []
        for (file, cls), items in groups.items():
            if len({sc for sc, _ in items}) < 2:
                continue
            names = [f"{t.sheet or t.title} ({sc})" for sc, t in items]
            qid = _qid("scenario", file, cls)
            ans = answers.get(qid)
            chosen = None
            if ans:
                chosen = next((t for sc, t in items if (t.sheet or t.title) and (t.sheet or t.title) in ans), None)
            if chosen is None:
                chosen = next((t for sc, t in items if sc == "base"), None)
            if chosen is None:
                chosen = items[0][1]
                questions.append(Question(
                    id=qid, agent=self.name, field_path="financials.scenario", blocking=False,
                    title=f"Which case of the {cls.upper()} to use",
                    text=f"{file} has {len(items)} cases of the {cls.upper()} ({', '.join(names)}). GT's FSA "
                         f"holds one; '{chosen.sheet or chosen.title}' is used for now. Which case should feed it?",
                    options=[t.sheet or t.title for _, t in items]))
            others = [t for _, t in items if t is not chosen]
            drop += others
            notes.append(f"{file}: {cls.upper()} uses '{chosen.sheet or chosen.title}'; "
                         + ", ".join(f"'{t.sheet or t.title}'" for t in others)
                         + " listed in Master Data for reference only.")
        return [t for t in tables if t not in drop], drop

    @staticmethod
    def _scenario_rows(scenario_tables, fin_tables, periods_a) -> list[dict]:
        """The cases not used, as reported (own unit), so the analyst can compare without them being summed."""
        out = []
        actual_years = {p[:-1] for p in periods_a}
        used = {(t.file, t.classification, r.label.strip().lower()): r.values for t in fin_tables for r in t.rows}
        for t in scenario_tables:
            unit = units.LABELS.get(t.unit or "", t.unit or "unit not stated")
            case = DataEntryAgent.scenario_of(t) or (t.sheet or t.title)
            for row in t.rows:
                vals, parts = {}, {}
                for p_, v in row.values.items():
                    if v is not None:
                        col = p_[:-1] + "A" if p_.endswith("E") and p_[:-1] in actual_years else p_
                        vals[col], parts[col] = v, [_part(t, row, p_, t.unit, 1)]
                if not vals:
                    continue
                review = f"{case.title()} case as reported, in {unit}; reference only, not added to the FSA."
                base_vals = used.get((t.file, t.classification, row.label.strip().lower())) or {}
                moved = [p_ for p_ in vals if p_.endswith("A") and p_ in base_vals and abs(base_vals[p_] - vals[p_]) > 0.5]
                if moved:
                    review += f" Differs from the case used in actual year(s) {', '.join(moved)}."
                out.append({"statement": "bs" if t.classification == "bs" else "pnl", "fsa_id": None,
                            "role": "reference", "label": f"{row.label.strip()} ({unit})",
                            "heading": f"{case.title()} case (not used)", "sources": t.where,
                            "values": vals, "parts": parts, "review": review})
        return out

    # ------------------------------------------------------------------ duplicate statements
    @staticmethod
    def _side_not_stated(tables, row_map) -> None:
        """A balance sheet line with nothing to say which side of the 12-month line it sits on (a plan's
        'Borrowings' or 'Other liabilities', with no current / non-current heading) gives the model no basis
        for a side, so it came back unmapped and the balance sheet could not balance. Such a line is placed
        in code: on the side the same line takes in a balance sheet that does state it (the side holding
        more of it in that table's latest year), else on the current side. Confidence is low, so Master Data
        flags it for review; the figure itself is never changed or split."""
        by_id = fsa.by_id()

        def sided(r) -> bool:
            return any(SECTION_HEAD.search(x or "") for x in (r.heading, getattr(r, "section", ""), r.label))

        seen: dict[str, dict[str, float]] = defaultdict(dict)
        for t in tables:
            annual_periods = [p for p in t.periods if not p.startswith("I:")]
            latest = max(annual_periods, key=lambda p: (p[2:4], p[-1] == "A"), default=None)
            for r in t.rows:
                d = row_map.get(r.key)
                li = by_id.get(d.fsa_id or "") if d else None
                if li and li.statement == "bs" and not li.is_subtotal and "current_" in li.section and sided(r):
                    k = mapper.normalise_label(r.label)
                    seen[k][li.id] = seen[k].get(li.id, 0.0) + abs(r.values.get(latest) or 0.0)
        for t in tables:
            if t.classification not in ("bs", "projections", "other"):
                continue
            for r in t.rows:
                d = row_map.get(r.key)
                if (not d or d.fsa_id not in (None, "unmapped") or d.method == "user" or sided(r)
                        or reconcile.TOTAL_LABEL.match(r.label) or reconcile.RESULT_LABEL.match(r.label)):
                    continue
                fid, why = None, ""
                cands = seen.get(mapper.normalise_label(r.label))
                if cands:
                    fid, why = max(cands, key=cands.get), "the side most of it sits on in the balance sheet that states it"
                else:
                    for prefix in ("short term ", "current "):
                        m = mapper.deterministic_match(prefix + r.label, "bs", {})
                        if m and m.fsa_id in by_id and by_id[m.fsa_id].section.startswith("current_"):
                            fid = m.fsa_id
                            break
                    if fid is None:
                        side = ("liabilities" if re.search(r"liabilit|payable|borrowing|provision", r.label, re.I) else
                                "assets" if re.search(r"asset|receivable|inventor|cash|investment", r.label, re.I)
                                else None)
                        fid = f"other_current_{side}" if side else None
                    why = "the current side, as nothing on the statement says otherwise"
                if fid not in by_id:
                    continue
                d.fsa_id, d.confidence, d.statement = fid, "low", "bs"
                d.reasoning = (f"The statement does not say whether '{r.label}' is current or non-current; shown "
                               f"as {by_id[fid].label}, {why}. Check the side.")

    @staticmethod
    def _reported_periods(hist, plan_groups) -> set[str]:
        """Actual years for which some FSA figure comes from a reported statement (not a plan table)."""
        return {p for per in hist.values() for p, v in per.items()
                if any(f"{s.file}|{s.sheet or s.page}" not in plan_groups for s in v.sources)}

    def _plan_cross_check(self, tables, row_map, table_units, base_unit, flat, reported_periods,
                          plan_groups) -> list[Question]:
        """A plan's 'actual' column for a year the reported statements give is never a source; it is only
        compared. Its totals, results and revenue are checked against the line of the same name in a reported
        statement for that year, as the client printed it (not as rebuilt on GT's FSA); any difference is one
        question."""
        def key(t):
            return f"{t.file}|{t.sheet or t.page}"

        def norm(label):
            return mapper.normalise_label(segments.clean(label))

        reported: dict[tuple[str, str], list[float]] = defaultdict(list)
        for t in tables:
            unit = table_units.get(t.where)
            if unit is None or key(t) in plan_groups:
                continue
            for r in t.rows:
                for p, v in r.values.items():
                    try:
                        reported[(norm(r.label), p)].append(units.convert(v, unit, base_unit))
                    except ValueError:
                        pass
        # a name printed twice for one year (borrowings under non-current and current) has no single figure
        reported = {k: v[0] for k, v in reported.items() if len(v) == 1}
        diffs = []
        for t in tables:
            unit = table_units.get(t.where)
            if unit is None or key(t) not in plan_groups:
                continue
            for r in t.rows:
                # totals, results and revenue: a plan groups its other lines its own way (cost of materials
                # with the change in inventories, PPE with work in progress), which is not a difference
                d = row_map.get(r.key)
                if not (reconcile.TOTAL_LABEL.match(r.label) or reconcile.RESULT_LABEL.match(r.label)
                        or (d and (d.fsa_id or "").startswith("revenue"))):
                    continue
                for p, v in r.values.items():
                    if p.startswith("I:"):
                        continue
                    ours = reported.get((norm(r.label), p)) if p in reported_periods else None
                    if ours is None:
                        continue
                    try:
                        theirs = units.convert(v, unit, base_unit)
                    except ValueError:
                        continue
                    if not reconcile.close(theirs, ours):
                        diffs.append(f"{r.label} {p}: plan {reconcile.fmt(theirs)} vs reported {reconcile.fmt(ours)}")
        if not diffs:
            return []
        return [Question(
            id=_qid("plan_vs_reported"), agent=self.name, field_path="financials.checks",
            text=("The plan's figures for years the reported statements cover differ from them ("
                  + "; ".join(diffs[:6]) + (f"; and {len(diffs) - 6} more" if len(diffs) > 6 else "")
                  + "). The reported statements are used for those years; the plan only for its projections."),
            options=["Noted", "I will upload a corrected plan"])]

    @staticmethod
    def _reported_first(groups: list, plan_groups: set[str]) -> list:
        """For an actual year, figures from a reported statement (a table with actual columns only, e.g. the
        audited accounts) come before a plan's column for the same year, however many lines each has. A plan
        figure is used for an actual year only when no reported statement gives that line. Where the two
        disagree, the conflict question still lists both, with the reported figure in use."""
        def key(g) -> str:
            e = g[0]
            return getattr(e[3], "group", None) or (e[1].file + "|" + str(e[1].sheet or e[1].page))
        return sorted(groups, key=lambda g: key(g) in plan_groups)

    @staticmethod
    def _drop_duplicate_statements(tables, files_with_notes: set[str], notes: list[str]):
        """The same statement often arrives twice (a face-only PDF and the same accounts with notes).
        A table whose periods and figures all appear in another table of the same kind is read once:
        the copy from a file with notes (else the longer one) is kept."""
        def sig(t):
            return {(round(v, 2), p) for r in t.rows for p, v in r.values.items() if v is not None}
        order = sorted(tables, key=lambda t: (t.file not in files_with_notes, -len(t.rows)))
        kept: list = []
        for t in order:
            st = sig(t)
            dup = next((k for k in kept if k.classification == t.classification and k.file != t.file
                        and set(t.periods) <= set(k.periods) and st and len(st & sig(k)) >= 0.9 * len(st)), None)
            if dup is not None:
                notes.append(f"Skipped {t.where}: same figures as {dup.where}.")
                continue
            kept.append(t)
        return [t for t in tables if t in kept]

    # ------------------------------------------------------------------ notes to accounts
    def _note_splits(self, state, ctx, fin_tables, note_tables, row_map, table_units, answers, decisions,
                     questions, notes, base_unit):
        """Plan which face lines are replaced by their note lines. Returns ({face row key: plan}, views).
        A period is split only if the note lines add up to the face amount (Python, within tolerance)."""
        if not note_tables:
            return {}, []
        face_tables = [t for t in fin_tables if any(p.endswith("A") for p in t.periods)]
        linked = notes_mod.link(face_tables, notes_mod.blocks(note_tables))
        if not linked:
            notes.append(f"Read {len(note_tables)} notes table(s); no note matched a line on the face.")
            return {}, []
        memory = mapper.load_client_memory(state.deal.client)
        user_overrides = {m.id: m for m in state.mapping_log if m.method == "user"}
        face_of = {r.key: (t, r) for t in face_tables for r in t.rows}
        plans: dict[str, dict] = {}
        views: list[dict] = []
        # the same note line in another year's file gets the same FSA line (one Master Data row, not two)
        seen: dict[tuple[str, str], tuple[str, str, str, str]] = {}
        for key, blk in linked.items():
            t, row = face_of[key]
            d = row_map.get(key)
            li = fsa.by_id().get(d.fsa_id or "") if d else None
            if li is None or li.is_subtotal:
                continue
            if self._is_movement_schedule(blk, row):
                notes.append(f"{blk.ref} of '{row.label}' is a movement schedule (it opens with last year's "
                             "balance), not a breakdown: the face amount is used.")
                continue
            face_unit = table_units.get(t.where)
            note_unit = blk.table.unit or face_unit
            if face_unit is None or note_unit is None:
                continue
            # where each note line goes: same statement and section as the face line
            allowed = {x.id for x in fsa.items(li.statement, inputs_only=True) if x.section == li.section}
            allowed.add(li.id)
            subs, pending = [], []
            for sub in blk.lines:
                if sub.key in user_overrides and user_overrides[sub.key].fsa_id in fsa.by_id():
                    subs.append((sub, user_overrides[sub.key]))
                    continue
                sk = (li.id, mapper.normalise_label(segments.clean(sub.label)))
                if sk in seen and seen[sk][0] in allowed:
                    fid, conf, why, method = seen[sk]
                    subs.append((sub, self._decision(sub, blk.table, fid, method, conf,
                                                     f"{blk.ref} of '{row.label}': {why}", li.statement)))
                    continue
                m = mapper.deterministic_match(sub.label, li.statement, memory,
                                               getattr(sub, "section", "") or sub.heading)
                if m and (m.method == "client_memory" or m.fsa_id in allowed):
                    seen[sk] = (m.fsa_id, m.confidence, m.reasoning, m.method)
                    subs.append((sub, self._decision(sub, blk.table, m.fsa_id, m.method, m.confidence,
                                                     f"{blk.ref} of '{row.label}': {m.reasoning}", li.statement)))
                else:
                    pending.append(sub)
            if pending:
                res = self._llm_map(ctx, blk.table, pending, notes, state, allowed_ids=allowed,
                                    context=(f"These rows are the breakdown, in {blk.ref} ('{blk.title}'), of the "
                                             f"face line '{row.label}', which is mapped to '{li.label}' ({li.id}). "
                                             f"Pick the closest line for each; if none is closer, use {li.id}."))
                for sub, (fid, conf, why, method) in zip(pending, res):
                    if fid not in allowed or conf == "low":
                        why = (f"Kept on {li.label}" + (f" (model suggested {fid}, low confidence)" if fid in allowed
                                                         and fid != li.id else "") + ".")
                        fid, conf, method = li.id, "medium", method if method != "none" else "none"
                    seen[(li.id, mapper.normalise_label(segments.clean(sub.label)))] = (fid, conf, why, method)
                    subs.append((sub, self._decision(sub, blk.table, fid, method, conf,
                                                     f"{blk.ref} of '{row.label}': {why}", li.statement)))
            # only lines that land on an FSA input line can replace the face amount: a line left unmapped or
            # ignored would drop out of the statement, so it never counts towards the note adding up
            by_id = fsa.by_id()
            subs = [(sb, sd) for sb, sd in subs if sd.fsa_id in by_id and not by_id[sd.fsa_id].is_subtotal]
            # do the mapped lines add up to the face, period by period? Within checks.yaml tolerance, and never
            # less than rounding (half a unit of the face figure)
            ok, note_sum, mismatch = set(), {}, {}
            tol = units.convert(0.5, face_unit, base_unit)

            def same(a, b):
                return reconcile.close(abs(a), abs(b), scale_abs=tol)

            def adds_up(lines, p, fv):
                vals = [sb.values[p] for sb, _ in lines if p in sb.values]
                return bool(vals) and same(units.convert(sum(vals), note_unit, base_unit),
                                           units.convert(fv, face_unit, base_unit))
            # lines printed after the breakdown is complete (an ageing table, a maturity analysis) are not part
            # of it: when the first k lines already equal the face amount in every year, the rest are left out
            face_ps = [p for p in row.values if any(p in sb.values for sb, _ in subs)]
            if face_ps and not all(adds_up(subs, p, row.values[p]) for p in face_ps):
                for k in range(2, len(subs)):
                    if all(adds_up(subs[:k], p, row.values[p]) for p in face_ps):
                        cut = [sb.label for sb, _ in subs[k:]]
                        notes.append(f"{blk.ref} of '{row.label}': the breakdown is complete after {k} line(s); "
                                     f"{len(cut)} line(s) printed after it (e.g. '{cut[0]}') are not part of it.")
                        subs = subs[:k]
                        break
            for p, fv in row.values.items():
                if p.startswith("I:"):
                    continue
                vals = [s.values[p] for s, _ in subs if p in s.values]
                if not vals:
                    continue
                ns = units.convert(sum(vals), note_unit, base_unit)
                fb = units.convert(fv, face_unit, base_unit)
                note_sum[p] = ns
                if same(ns, fb):
                    ok.add(p)
                else:
                    mismatch[p] = (ns, fb)
            qid = _qid("note", t.where, row.label)
            if mismatch and answers.get(qid, "").startswith("Use the note"):
                ok |= set(mismatch)
                mismatch = {}
            if mismatch and not ok and all(abs(a - b) > 0.1 * abs(b) for a, b in mismatch.values()):
                # nowhere near the face amount in any year (16 against 2,144): this is another table of the
                # note (a reconciliation, a sub-analysis), not the breakdown of this line. The face amount is
                # used, as for any unsplit line, without a flag that would send a reviewer to the wrong table.
                continue
            review = None
            if mismatch:      # not a question: the face amount is used and the Master Data row is flagged
                lab = units.LABELS.get(base_unit, base_unit)
                review = (f"{blk.ref} does not add up to this line ("
                          + "; ".join(f"{p}: note {a:,.2f} vs face {b:,.2f} {lab}" for p, (a, b) in sorted(mismatch.items()))
                          + "); face amount used.")
            for _, sd in subs:
                decisions.append(sd)
                row_map[sd.id] = sd
            if ok:
                plans[key] = {"block": blk, "subs": subs, "ok": ok, "unit": note_unit, "note_sum": note_sum}
            views.append({
                "face_key": key, "review": review,
                "face_label": row.label, "face_fsa": li.id, "face_fsa_label": li.label, "face_where": t.where,
                "face_file": t.file, "face_page": t.page,
                "note_ref": blk.ref, "note_title": blk.title, "note_where": blk.table.where,
                "status": "split" if ok and not mismatch else ("partial" if ok else "kept"),
                "split_periods": sorted(ok), "kept_periods": sorted(mismatch),
                "gap_values": {p: {"note": a, "face": b} for p, (a, b) in mismatch.items()},
                "lines": [{"label": s.label, "fsa_id": sd.fsa_id, "fsa_label": fsa.by_id()[sd.fsa_id].label,
                           "method": sd.method, "confidence": sd.confidence,
                           "values": {p: round(units.convert(v, note_unit, base_unit), 4) for p, v in s.values.items()}}
                          for s, sd in subs]})
        return plans, views

    @staticmethod
    def _is_movement_schedule(blk, row) -> bool:
        """A roll-forward (opening balance, additions, disposals, closing) adds up to the face amount but its
        lines are movements, not parts of the balance. Told from the figures: its first line equals the face
        amount of the year before, in every year where both are given."""
        first = blk.lines[0].values if blk.lines else {}
        hits = 0
        for p, v in first.items():
            prev = f"FY{int(p[2:4]) - 1:02d}{p[-1]}"
            if prev in row.values:
                if abs(abs(v) - abs(row.values[prev])) > 0.5:
                    return False
                # an opening balance differs from the year's own closing; a part that did not change (a
                # term loan at 100 both years) equals it, and is a breakdown line, not an opening balance
                if prev in first and abs(abs(first[prev]) - abs(row.values[prev])) <= 0.5:
                    return False
                hits += 1
        return hits > 0 and any(v for v in first.values())

    # ------------------------------------------------------------------ supporting schedules
    @staticmethod
    def _supporting(state: DealState) -> dict:
        """Inventory of non-financial client sheets that downstream agents parse: customer list
        (Identification, MPEEM attrition), order book (Identification, MPEEM backlog), headcount
        (MPEEM assembled workforce) and fixed asset register (Fair value, MPEEM CAC). Only where each
        one is; no values are read here."""
        inv: dict = {k: [] for k in SUPPORTING_TYPES}
        for f in state.files:
            if not f.uses & {"client_data", "customer_list", "order_book", "headcount"}:
                continue
            for sh in f.sheets:
                if sh.classification in SUPPORTING_TYPES:
                    inv[sh.classification].append({
                        "file": f.original_name, "stored_as": f.name, "sheet": sh.name,
                        "used_range": sh.used_range, "periods": sh.periods, "unit_hint": sh.unit_hint,
                        "confidence": sh.classification_confidence,
                        "set_by": "user" if sh.classification_overridden else "data_entry"})
        inv["missing"] = [k for k in SUPPORTING_TYPES if not inv[k]]
        return inv

    # ------------------------------------------------------------------ mapping
    def _map(self, state, ctx, tables, answers, notes):
        memory = mapper.load_client_memory(state.deal.client)
        user_overrides = {m.id: m for m in state.mapping_log if m.method == "user"}
        self._label_keys: dict[str, str] = {}
        learned: dict[str, str] = {}
        decisions: list[MappingDecision] = []
        row_map: dict[str, MappingDecision] = {}
        for t in tables:
            hint = t.classification if t.classification in ("pnl", "bs") else None
            pending: list[SourceRow] = []
            counts: dict[str, int] = defaultdict(int)
            for r in t.rows:
                counts[mapper.normalise_label(r.label)] += 1
            # rows under an 'Exceptional item(s)' heading, up to the first total or profit line after it
            exceptional, open_, last_heading = set(), False, None
            for r in t.rows:
                if r.heading != last_heading:
                    last_heading, open_ = r.heading, bool(re.search(r"\bexceptional\b", r.heading or "", re.I))
                if reconcile.TOTAL_LABEL.match(r.label) or reconcile.RESULT_LABEL.match(r.label):
                    open_ = False
                elif open_:
                    exceptional.add(r.key)
            for row in t.rows:
                # The same label twice in one table ("Borrowings" under non-current and current
                # liabilities) is decided by its heading, never by the bare label.
                dup = counts[mapper.normalise_label(row.label)] > 1
                label_key = _qualified(row) if dup else row.label
                if row.key in user_overrides:
                    d = user_overrides[row.key]
                    row_map[row.key] = d
                    decisions.append(d)
                    continue
                self._label_keys[row.key] = label_key or row.label
                ans = answers.get(_map_qid(label_key or row.label, hint))
                if ans:
                    fid = _option_id(ans) or ("ignore" if ans.lower().startswith("ignore") else None)
                    if fid:
                        learned[mapper.normalise_label(label_key)] = fid
                        d = self._decision(row, t, fid, "user", "high", "Answered by analyst.", hint)
                        d.status = "overridden"
                        row_map[row.key] = d
                        decisions.append(d)
                        continue
                if getattr(row, "unlabelled", False):
                    # the statement's uncaptioned subtotal: checks the client's arithmetic, never an input
                    d = self._decision(row, t, "unmapped", "none", "high", "", hint)
                    row_map[row.key] = d
                    decisions.append(d)
                    continue
                m = mapper.deterministic_match(label_key, hint, memory,
                                               getattr(row, "section", "") or row.heading) if label_key else None
                if m is None and hint in ("pnl", None) and row.key in exceptional:
                    # a line printed under the statement's 'Exceptional item(s)' heading is that exceptional item
                    m = mapper.Match("exceptional_items", "synonym", "high",
                                     f"Listed under '{row.heading}' on the statement.")
                if m and dup:
                    m.reasoning = f"'{row.label}' under '{row.heading}': {m.reasoning}"
                if m is None and reconcile.TOTAL_LABEL.match(row.label):
                    m = mapper.Match("unmapped", "none", "medium",
                                     "Client total with no identical FSA subtotal: used only to check the "
                                     "client's arithmetic, never as an input.")
                if m:
                    d = self._keep_section(row, self._decision(row, t, m.fsa_id, m.method, m.confidence,
                                                               m.reasoning, hint))
                    row_map[row.key] = d
                    decisions.append(d)
                else:
                    pending.append(row)
            if pending:
                for row, (fid, conf, why, method) in zip(pending, self._llm_map(
                        ctx, t, pending, notes, state, outline=self._outline(t, row_map))):
                    d = self._keep_section(row, self._decision(row, t, fid, method, conf, why, hint))
                    row_map[row.key] = d
                    decisions.append(d)
            self._total_as_line(t, row_map)
            self._place_leftovers(t, row_map, self._count_once(t, row_map))
        mapper.save_client_memory(state.deal.client, learned)
        return decisions, row_map

    @staticmethod
    def _outline(t, row_map) -> str:
        """Every row label of the table in order, with the FSA line already settled: sent with each batch, so a
        row is read against the whole table (its totals above all), not only against its own batch."""
        out = []
        for r in t.rows[:400]:
            d = row_map.get(r.key)
            out.append(f"- {r.label[:80]}" + (f" -> {d.fsa_id}" if d and d.fsa_id in fsa.by_id() else ""))
        return "\n".join(out)

    @staticmethod
    def _keep_section(row: SourceRow, d: MappingDecision) -> MappingDecision:
        """A balance sheet line printed under a non-current heading stays non-current (and a current one
        current), whatever its label matched: 'Income tax assets (net)' under 'Non-current assets' is not the
        current tax asset. When the matched FSA line sits on the other side, the line goes to that side's
        'other' row, and the reasoning says why."""
        li = fsa.by_id().get(d.fsa_id or "")
        sec = (getattr(row, "section", "") or "").lower()
        if li is None or li.is_subtotal or li.statement != "bs" or not sec:
            return d
        non_current = bool(re.search(r"non[\s-]?current|long[\s-]?term", sec))
        side = "assets" if li.section.endswith("assets") else ("liabilities" if li.section.endswith("liabilities") else None)
        if side is None or li.section.startswith("non_current") == non_current:
            return d
        target = {("assets", True): "other_non_current_assets", ("assets", False): "other_current_assets",
                  ("liabilities", True): "other_non_current_liabilities",
                  ("liabilities", False): "other_current_liabilities"}[(side, non_current)]
        # the same line on the right side, when GT has one ('long term investments')
        twin = mapper.deterministic_match(("long term " if non_current else "short term ") + row.label, "bs", {})
        if twin and twin.fsa_id in fsa.by_id() and fsa.by_id()[twin.fsa_id].section ==                 f"{'non_' if non_current else ''}current_{side}":
            target = twin.fsa_id
        d.fsa_id = target
        d.reasoning = (f"Under '{row.section}' on the statement, so kept on {fsa.by_id()[target].label} "
                       f"rather than {li.label}. " + (d.reasoning or ""))
        return d

    def _decision(self, row: SourceRow, t: SourceTable, fid, method, conf, why, hint) -> MappingDecision:
        li = fsa.by_id().get(fid or "")
        first = next(((p, v) for p, v in row.values.items() if not p.startswith("I:")), None)
        return MappingDecision(
            id=row.key, source=SourceRef(file=t.file, sheet=t.sheet, page=t.page,
                                         cell=row.key.rsplit("|", 1)[-1] if t.sheet else None),
            source_label=row.label, fsa_id=fid, method=method, confidence=conf, reasoning=why,
            statement=(li.statement if li else hint), is_subtotal=bool(li and li.is_subtotal),
            sample=(f"{first[0]}: {first[1]:,.2f}" if first else None))

    def _llm_map(self, ctx, t: SourceTable, rows: list[SourceRow], notes: list[str], state,
                 allowed_ids: set[str] | None = None, context: str = "", outline: str = ""):
        from ppa.llm import budget
        from ppa.llm.provider import LLMError, LLMRequest, PolicyDenied
        from ppa.agents.data_entry.schema import RowMapping
        chunks = budget.batches(rows, RowMapping)
        if len(chunks) > 1:
            return [m for chunk in chunks for m in self._llm_map(ctx, t, chunk, notes, state, allowed_ids, context, outline)]
        if allowed_ids is not None:
            allowed = [li for li in fsa.catalog() if li.id in allowed_ids]
        else:
            allowed = [li for li in fsa.catalog()
                       if t.classification not in ("pnl", "bs") or li.statement == t.classification or li.memo]
        canon = "\n".join(f"{li.id} | {li.label} | {li.statement} | {li.section}" + (" | subtotal" if li.is_subtotal else "")
                          for li in allowed)
        # Answers are isolated by client and by every item of source/catalogue/prompt context that can
        # affect the decision. Client choices are applied earlier in _map and therefore always win.
        client_identity = state.deal.client or state.deal.id
        client_slug = re.sub(r"[^A-Za-z0-9._-]+", "_", client_identity).strip("._-") or "client"
        client = f"{client_slug}-{hashlib.sha256(client_identity.casefold().encode('utf-8')).hexdigest()[:12]}"
        store_path = config.DATA_DIR / "clients" / client / "mapping_answers.json"
        try:
            saved = json.loads(store_path.read_text(encoding="utf-8")) if store_path.exists() else {}
        except (OSError, ValueError):
            saved = {}
        prompt_version = hashlib.sha256(PROMPT.read_bytes()).hexdigest()
        catalogue_version = hashlib.sha256(canon.encode("utf-8")).hexdigest()
        def answer_key(row):
            source = "\0".join((t.classification, mapper.normalise_label(row.label),
                                 mapper.normalise_label(row.heading), mapper.normalise_label(getattr(row, "section", "")),
                                 ",".join(sorted(li.id for li in allowed)), catalogue_version, prompt_version))
            return hashlib.sha256(source.encode("utf-8")).hexdigest()
        keys = [answer_key(row) for row in rows]
        reused = {}
        for i, key in enumerate(keys):
            item = saved.get(key)
            if isinstance(item, dict) and item.get("fsa_id") in {li.id for li in allowed} | {"unmapped", mapper.IGNORE}:
                reused[i] = (item["fsa_id"], item.get("confidence", "low"), item.get("reasoning", ""), "llm")
        if len(reused) == len(rows):
            return [reused[i] for i in range(len(rows))]
        pending_indexes = [i for i in range(len(rows)) if i not in reused]
        pending_rows = [rows[i] for i in pending_indexes]
        def describe(r):
            vals = ", ".join(f"{p}={v:,.1f}" for p, v in list(r.values.items())[:3])
            head = r.heading or "—"
            sec = getattr(r, "section", "")
            if sec and sec != r.heading:
                head = f"{sec} › {head}"
            return (f"{r.label} | heading: {head} | before: {r.prev_label or '—'} | "
                    f"after: {r.next_label or '—'} | {vals}")

        def ask(batch: list[int]) -> str:
            return (f"Table: {t.where} (looks like: {t.classification}; periods {', '.join(t.periods)}; "
                    f"unit: {t.unit_evidence or t.unit or 'not stated'})\nTitle: {t.title[:200]}\n"
                    + (f"Column headings: {t.heads[:400]}\n" if t.heads else "")
                    + (f"Whose figures: {t.owner}\n" if t.owner else "") + "\n"
                    + (f"{context}\n\n" if context else "") +
                    f"Canonical list:\n{canon}\n\n"
                    + self._schedule_context(t, [pending_rows[k] for k in batch], allowed_ids)
                    + "Source rows to map:\n"
                    + "\n".join(f"#{n} | {describe(pending_rows[k])}" for n, k in enumerate(batch, 1))
                    + (f"\n\nThe whole table, in order, for context only:\n{outline}" if outline else ""))

        def pair(batch: list[int], answers) -> dict[int, object]:
            """Answers back to rows. An answer counts only when its number and its label both name the same row
            sent; an answer whose label names another row of the batch is moved to that row. A shifted or
            renumbered reply can therefore never land on the wrong row: what cannot be paired is left out."""
            norm = mapper.normalise_label
            by_label: dict[str, list[int]] = defaultdict(list)
            for n, k in enumerate(batch, 1):
                by_label[norm(pending_rows[k].label)].append(n)
            got: dict[int, object] = {}
            for m in answers:
                lab = norm(m.label or "")
                if 1 <= m.row <= len(batch) and norm(pending_rows[batch[m.row - 1]].label) == lab:
                    n = m.row
                elif len(by_label.get(lab, [])) == 1:
                    n = by_label[lab][0]
                else:
                    continue
                got.setdefault(batch[n - 1], m)
            return got

        fallback = [("unmapped", "low", "", "none") for _ in pending_rows]
        valid_for_store = [False] * len(pending_rows)
        if ctx.llm is None:
            result = fallback
        else:
            valid = {li.id for li in allowed}
            answered: dict[int, object] = {}
            todo = list(range(len(pending_rows)))
            for attempt in range(2):           # rows not paired on the first reply are asked once more
                if not todo:
                    break
                self._model_calls = getattr(self, "_model_calls", 0) + 1
                try:
                    res = ctx.llm.complete(LLMRequest(
                        agent=self.name, purpose=f"map {len(todo)} rows · {t.where}", role="mapping",
                        system_prompt_file=PROMPT, user_content=ask(todo), schema=MappingBatch,
                        cwd=ctx.llm_dir(self.name, re.sub(r"[^A-Za-z0-9]+", "_", t.where)[:60])))
                except PolicyDenied as exc:
                    notes.append(f"Model call blocked by policy for {t.where}: {exc}. Rows left for the analyst.")
                    break
                except LLMError as exc:
                    notes.append(f"Model unavailable for {t.where} ({exc}). Rows left for the analyst.")
                    if not hasattr(self, "_model_failures"):
                        self._model_failures = []
                    self._model_failures.append((t.where, str(exc)[:200]))
                    break
                if (attempt == 0 and res.data.table_is == "not_a_statement" and allowed_ids is None
                        and not _classed_statement(state, t)):
                    self._rejected.add(t.where)
                answered.update(pair(todo, res.data.mappings))
                todo = [k for k in todo if k not in answered]
            result = []
            for k in range(len(pending_rows)):
                m = answered.get(k)
                if m is None:
                    result.append(("unmapped", "low", "", "llm" if answered else "none"))
                elif m.fsa_id in valid or m.fsa_id in ("unmapped", mapper.IGNORE):
                    result.append((m.fsa_id, m.confidence, "", "llm"))
                    valid_for_store[k] = True
                else:
                    result.append(("unmapped", "low", "", "llm"))
            # Only validated model answers are persisted. Missing/invalid responses remain eligible next run.
            for row, key, answer, valid_answer in zip(pending_rows, [keys[i] for i in pending_indexes], result, valid_for_store):
                fid, conf, why, method = answer
                if valid_answer and method == "llm":
                    saved[key] = {"fsa_id": fid, "confidence": conf, "reasoning": why}
            if len(saved) and any(method == "llm" for _, _, _, method in result):
                try:
                    store_path.parent.mkdir(parents=True, exist_ok=True)
                    temp = store_path.with_suffix(".tmp")
                    temp.write_text(json.dumps(saved, ensure_ascii=False, sort_keys=True), encoding="utf-8")
                    temp.replace(store_path)
                except OSError:
                    pass
        mapped = dict(reused)
        for i, item in zip(pending_indexes, result):
            mapped[i] = item
        return [mapped[i] for i in range(len(rows))]

    @staticmethod
    def _schedule_context(t, rows, allowed_ids):
        sections = {mapper.schedule_section(getattr(r, "section", "") or r.heading, t.classification)
                    for r in rows}
        sections.discard(None)
        lines = []
        for section in sorted(sections):
            for item in mapper.schedule_items(t.classification, section):
                if allowed_ids is not None and item.get("fsa_id") not in allowed_ids:
                    continue
                lines.append(f"{item['label']} | {item['section']} | {item['fsa_id']}")
        return "Schedule III reference (use only when the statement section fits):\n" + "\n".join(lines) + "\n\n" if lines else ""

    @staticmethod
    def _sign_flips(t: SourceTable, row_map: dict[str, MappingDecision]) -> dict[str, bool]:
        """GT stores expenses and liabilities as positive magnitudes. If most of a table's expense
        (or liability) rows are negative, the client shows them negative: flip that group."""
        votes: dict[str, list[float]] = defaultdict(list)
        for row in t.rows:
            d = row_map.get(row.key)
            li = fsa.by_id().get(d.fsa_id) if d and d.fsa_id else None
            if not li or li.is_subtotal or re.search(r"change[sd]? in (?:inventor|stock)", row.label, re.I):
                continue
            v = next(iter(row.values.values()), None)
            if v is None or v == 0:
                continue
            if fsa.is_expense(li.id):
                votes["_expenses"].append(v)
            elif li.section in fsa.LIABILITY_SECTIONS:
                votes[li.section].append(v)
        flips = {}
        for group, vs in votes.items():
            if len(vs) >= 2 and sum(1 for v in vs if v < 0) > len(vs) / 2:
                flips[group] = True
        # one tax line alone cannot vote: the client's own profit before and after tax says which way it goes
        def line(fid):
            return next((r for r in t.rows if (d := row_map.get(r.key)) and d.fsa_id == fid), None)
        before, after = line("pbt"), line("pat")
        taxes = [r for r in t.rows if (d := row_map.get(r.key)) and d.fsa_id in ("current_tax", "deferred_tax_expense")]
        if before and after and taxes and not flips.get("_expenses"):
            ways = []
            for p in before.values:
                tax = sum(r.values.get(p, 0.0) for r in taxes)
                if p in after.values and tax:
                    b, a = before.values[p], after.values[p]
                    ways.append(reconcile.close(b + tax, a, 0.5) and not reconcile.close(b - tax, a, 0.5))
            if ways and all(ways):
                flips["tax"] = True
        if flips.get("_expenses") is None:
            flips.pop("_expenses", None)
        one_offs = [r for r in t.rows if (d := row_map.get(r.key)) and d.fsa_id == "exceptional_items"]
        if one_offs:
            flips["id:exceptional_items"] = DataEntryAgent._gains_positive(t, one_offs, before)
        return flips

    @staticmethod
    def _gains_positive(t: SourceTable, rows: list, pbt) -> bool:
        """Whether a statement prints exceptional items with gains positive (GT's convention has a cost positive).
        The statement's own profit before and after them says so; failing that, what each line is called."""
        before = next((r for r in t.rows if re.search(r"\b(?:profit|loss|income)\b.*\bbefore\b.*\bexceptional\b", r.label, re.I)), None)
        if before and pbt:
            ways = []
            for p, after in pbt.values.items():
                total = sum(r.values.get(p) or 0.0 for r in rows)
                if total and before.values.get(p) is not None and after is not None:
                    up = reconcile.close(before.values[p] + total, after, 0.5)
                    down = reconcile.close(before.values[p] - total, after, 0.5)
                    if up != down:
                        ways.append(up)
            if ways:
                return sum(ways) * 2 > len(ways)
        votes = 0
        for r in rows:
            v = next((v for v in r.values.values() if v), 0)
            gain = bool(re.search(r"\b(?:profit|gain|income|claim|reversal|write[- ]?back)\b", r.label, re.I))
            loss = bool(re.search(r"\b(?:loss|expenses?|impairment|provision|cost|write[- ]?off|penalty)\b", r.label, re.I))
            if v and gain != loss:
                votes += 1 if gain == (v > 0) else -1
        return votes > 0

    @staticmethod
    def _flipped(flip: dict[str, bool], li) -> bool:
        if f"id:{li.id}" in flip:
            return flip[f"id:{li.id}"]
        return bool(flip.get(li.section) or (fsa.is_expense(li.id) and flip.get("_expenses")))

    @staticmethod
    def _footnote_for(sid: str, periods: list[str], fin_tables) -> tuple[str, str] | None:
        """The client's own footnote explaining a gap in a total: it names a one-off / exceptional item, the
        total (or 'profit'), and every year in question (or no year at all). Returns (note, where)."""
        li = fsa.by_id().get(sid)
        names = {"pat": r"\b(pat|profit after tax|net profit|profit for the (?:year|period))\b",
                 "pbt": r"\b(pbt|profit before tax)\b", "ebitda": r"\bebitda\b", "ebit": r"\bebit\b"}
        name_re = names.get(sid) or (re.escape(li.label.lower()) if li else None)
        if not name_re:
            return None
        for t in fin_tables:
            for note in getattr(t, "footnotes", []) or []:
                low = note.lower()
                if not re.search(r"\b(one[- ]?off|one[- ]time|non[- ]recurring|exceptional|extraordinary)\b", low):
                    continue
                if not re.search(name_re, low):
                    continue
                years = {int(y) % 100 for y in re.findall(r"\bfy\s*'?(\d{2}|\d{4})\b", low)}
                if years and not all(int(p[2:4]) in years for p in periods):
                    continue
                if not set(periods) <= set(t.periods):
                    continue
                return note, t.where
        return None

    @staticmethod
    def _lines_above_profit(tables, row_map, table_units, base_unit) -> list[tuple[str, dict[str, float]]]:
        """P&L lines a reported statement prints above its profit before tax that feed no FSA line (no row
        on GT's sheet for them, e.g. a share of an associate's result): (label, {period: amount in the
        deal unit}). Used to name the line when the client's profit and the FSA's differ by exactly it."""
        out = []
        by_id = fsa.by_id()
        for t in tables:
            unit = table_units.get(t.where)
            pbt_at = next((i for i, r in enumerate(t.rows) if (d := row_map.get(r.key)) and d.fsa_id == "pbt"), None)
            if unit is None or pbt_at is None or any(p.endswith("E") for p in t.periods):
                continue
            for r in t.rows[:pbt_at]:
                d = row_map.get(r.key)
                fid = d.fsa_id if d else None
                if (fid in by_id or reconcile.TOTAL_LABEL.match(r.label) or reconcile.RESULT_LABEL.match(r.label)
                        or not r.values):
                    continue
                try:
                    out.append((r.label, {p: units.convert(v, unit, base_unit) for p, v in r.values.items()}))
                except ValueError:
                    continue
        return out

    def _unplaced_gap(self, cs) -> list[str]:
        """The lines from _lines_above_profit whose amounts make up the whole gap in every failing year."""
        lines = getattr(self, "_unplaced", [])
        if not lines or not cs:
            return []
        for c in cs:
            gap = (c.expected or 0.0) - (c.actual or 0.0)
            if not reconcile.close(sum(v.get(c.period, 0.0) for _, v in lines), gap):
                return []
        return [lab for lab, _ in lines]

    def _check_questions(self, checks, zero_lines: list[str] | None = None, fin_tables=None,
                         explained_gaps: list | None = None, notes: list | None = None) -> list[Question]:
        """One question per problem, not per period; skip subtotals whose difference is fully
        explained by a failing subtotal inside them (PAT fails only because PBT fails)."""
        out: list[Question] = []
        zero_lines = zero_lines or []
        fails = [c for c in checks if c.status == "fail"]
        ack = ["Noted: the client's total is a typo, use the line items",
               "Investigate: I will upload corrected figures"]
        # client arithmetic, grouped by source row
        by_row: dict[str, list] = defaultdict(list)
        for c in fails:
            if c.id.startswith("src:"):
                by_row[c.id.rsplit(":", 1)[0]].append(c)
        for key, cs in ([] if self.FEW_QUESTIONS else by_row.items()):
            head = cs[0].message.split(" for ")[0]
            detail = "; ".join(f"{c.period}: shown {reconcile.fmt(c.actual)} vs lines {reconcile.fmt(c.expected)} "
                               f"(diff {reconcile.fmt(c.diff)})" for c in cs)
            out.append(Question(id=_qid("check", key), agent=self.name, field_path="financials.checks",
                                title=f"{head} does not add up",
                                text=f"{head} does not add up. {detail}, in source units. The line items are "
                                     "used and the client's total is ignored. Please confirm.", options=ack))
        # rebuilt subtotals vs client totals, grouped by subtotal
        by_sub: dict[str, dict[str, float]] = defaultdict(dict)
        msgs: dict[str, list] = defaultdict(list)
        for c in fails:
            if c.id.startswith("sub:"):
                sid = c.id.split(":")[1]
                by_sub[sid][c.period] = c.diff or 0.0
                msgs[sid].append(c)

        def parts(sid: str) -> set[str]:
            li = fsa.by_id().get(sid)
            found: set[str] = set()
            for _, t in (li.formula if li else ()):
                if fsa.by_id()[t].is_subtotal:
                    found |= {t} | parts(t)
            return found

        if self.FEW_QUESTIONS:
            # one question, about the first P&L total (in GT's order) where the client's figure and the lines
            # part ways; everything below it inherits the same gap
            pos = {li.id: i for i, li in enumerate(fsa.catalog())}
            pl = sorted((sid for sid in by_sub if fsa.by_id()[sid].statement == "pnl"), key=pos.get)
            if pl:
                sid = pl[0]
                cs = sorted(msgs[sid], key=lambda c: c.period)
                lab = fsa.by_id()[sid].label
                fn = self._footnote_for(sid, [c.period for c in cs], fin_tables or [])
                if fn is not None and explained_gaps is not None:
                    # the client says why its total differs: record the gap (worked out from the client's own
                    # figures) next to its note, instead of asking
                    note, where = fn
                    explained_gaps.append({
                        "statement": "pnl", "fsa_id": None, "role": "reference", "gap_of": sid,
                        "label": f"{lab}: client's figure less its lines (one-off per client's note)",
                        "heading": "Explained by the client's note", "sources": where,
                        "values": {c.period: round((c.expected or 0) - (c.actual or 0), 6) for c in cs},
                        "review": (f"Client's {lab} differs from its own lines; its note says: \"{note[:160]}\". "
                                   f"The FSA shows {lab} from the lines (before the one-off); the client's "
                                   f"reported figure is {'lower' if sum((c.expected or 0) - (c.actual or 0) for c in cs) < 0 else 'higher'} "
                                   "by the amount shown (negative = lower).")})
                    if notes is not None:
                        notes.append(f"{lab} gap in {', '.join(c.period for c in cs)} is explained by the client's "
                                     f"note ({where}); listed in Master Data, no question raised.")
                    pl = []
            if pl:
                detail = ("| Year | Client's lines add to | Client's own figure | Difference |\n|---|--:|--:|--:|\n"
                          + "\n".join(f"| {c.period} | {reconcile.fmt(c.actual)} | {reconcile.fmt(c.expected)} | "
                                      f"{reconcile.fmt(c.diff)} |" for c in cs))
                hint = (f" Lines shown as zero: {', '.join(zero_lines)}." if zero_lines else "")
                unplaced = self._unplaced_gap(cs)
                if unplaced:
                    out.append(Question(
                        id=_qid("check", "sub", sid), agent=self.name, field_path=f"financials.checks.{sid}",
                        text=(f"The client's {lab} includes "
                              + ", ".join(f"'{x}'" for x in dict.fromkeys(unplaced))
                              + (", which have no row" if len(set(unplaced)) > 1 else ", which has no row")
                              + f" on GT's FSA, so the FSA's {lab} differs from the client's by that amount "
                              f"({detail}). Listed in Master Data. Add to an FSA row, or accept the difference."),
                        options=["Accept the difference", "I will add it to an FSA row"]))
                    pl = []
            if pl:
                out.append(Question(
                    id=_qid("check", "sub", sid), agent=self.name, field_path=f"financials.checks.{sid}",
                    title=f"The client's {lab} does not match its own lines",
                    text=(f"The client's {lab} does not match its own lines:\n\n{detail}\n\nA cost or income line is "
                          f"missing, shown as zero or mapped to the wrong FSA line.{hint} Everything below {lab} "
                          "carries the same gap."),
                    options=["I will upload corrected figures", "Accept the client's lines as they are"]))
            by_sub = {}
        for sid, diffs in by_sub.items():
            explained = any(inner in by_sub and all(reconcile.close(by_sub[inner].get(p, 0.0), d) for p, d in diffs.items())
                            for inner in parts(sid))
            if explained:
                continue
            cs = msgs[sid]
            detail = "; ".join(f"{c.period}: ours {reconcile.fmt(c.actual)} vs client {reconcile.fmt(c.expected)}"
                               for c in cs)
            out.append(Question(
                id=_qid("check", "sub", sid), agent=self.name, field_path=f"financials.checks.{sid}",
                title=f"{fsa.by_id()[sid].label} does not match the client's total",
                text=(f"{fsa.by_id()[sid].label} rebuilt from the mapped lines does not match the client's own "
                      f"total ({detail}). A line is probably unmapped, mapped to the wrong FSA line or mis-signed: "
                      "check the open mapping questions first."),
                options=["Re-check after I fix the mappings", "Accept the difference (explain in the notes)"]))
        bal = [c for c in fails if c.id.startswith("bal:")]
        # A plan year with only one side of the balance sheet (capex and working capital, no equity or
        # liabilities) is how business plans usually look, not a mis-read: noted, not blocking.
        half_plan = [c for c in bal if _is_plan_period(c.period) and (not c.actual or not c.expected)]
        bal = [c for c in bal if c not in half_plan]
        if half_plan:
            periods = ", ".join(c.period for c in half_plan)
            out.append(Question(
                id=_qid("check", "balance_plan"), agent=self.name, field_path="financials.checks.balance_plan",
                blocking=False,
                text=(f"The plan gives only one side of the balance sheet for {periods}, so those years do not "
                      "balance. The difference stays visible in the BS Check row."),
                options=["Accept as is", "I will upload a full projected balance sheet"]))
        if bal:
            detail = "; ".join(f"{c.period}: assets {reconcile.fmt(c.actual)} vs equity + liabilities "
                               f"{reconcile.fmt(c.expected)}" for c in bal)
            own = [c for c in fails if c.id.startswith("src:") and re.search(r"total (assets|liabilities|equity)",
                                                                              c.message, re.I)]
            cause = ("The client's own balance sheet lines do not add up to its totals ("
                     + "; ".join(sorted({c.message.split(", '")[1].split("'")[0] + f" {c.period} short by {reconcile.fmt(c.diff)}"
                                         for c in own})[:6])
                     + "), so a line is missing from the file. ") if own else \
                    "Check the lines flagged in Master Data's Review column. "
            # a side with nothing on it: the files hold only half of that year's balance sheet
            no_assets = [c.period for c in bal if not c.actual and c.expected]
            no_other = [c.period for c in bal if c.actual and not c.expected]
            for periods, side in ((no_assets, "asset"), (no_other, "equity or liability")):
                if periods:
                    cause = (f"No {side} lines were found for {', '.join(periods)}: the files hold only one side of "
                             f"the balance sheet for {'that year' if len(periods) == 1 else 'those years'}. ") + cause
            table = ("| Year | Total assets | Equity + liabilities | Difference |\n|---|--:|--:|--:|\n"
                     + "\n".join(f"| {c.period} | {reconcile.fmt(c.actual)} | {reconcile.fmt(c.expected)} | "
                                 f"**{reconcile.fmt(c.diff)}** |" for c in bal))
            out.append(Question(
                id=_qid("check", "balance"), agent=self.name, field_path="financials.checks.balance", blocking=True,
                title=f"The balance sheet does not balance in {len(bal)} year{'s' if len(bal) != 1 else ''}",
                text=f"The FSA balance sheet does not balance:\n\n{table}\n\n{cause}Upload corrected figures, or "
                     "accept and the difference stays visible in the BS Check row.",
                options=["Re-run after fixing mappings", "Accept as is (I will explain the difference)"]))
        return out

    def _mapping_questions(self, decisions, tables, flat, base_unit, table_units) -> list[Question]:
        out = []
        mat = float(reconcile.settings().get("materiality_pct", 0.005))
        unit_of = {t.where: table_units.get(t.where) for t in tables}
        where_of = {r.key: t for t in tables for r in t.rows}
        rows_of = {r.key: r for t in tables for r in t.rows}
        for d in decisions:
            if d.method == "user":
                continue
            row, t = rows_of.get(d.id), where_of.get(d.id)
            if row is None:
                continue
            is_total_row = bool(re.match(r"^\s*(total|sub[\s-]?total|profit|loss|net profit|ebitda|pbt|pat)\b",
                                         d.source_label, re.I))
            unmapped = d.fsa_id in (None, "unmapped")
            if d.fsa_id == mapper.IGNORE or (unmapped and is_total_row):
                continue
            material = False
            if unmapped and unit_of.get(t.where):
                stmt = d.statement or ("bs" if t.classification == "bs" else "pnl")
                for p, v in row.values.items():
                    base = units.convert(abs(v), unit_of[t.where], base_unit)
                    ref = (flat.get("revenue_from_operations", {}).get(p) if stmt == "pnl"
                           else fsa.compute_subtotals({k: x[p] for k, x in flat.items() if p in x}).get("total_assets"))
                    if ref and base >= mat * abs(ref):
                        material = True
                        break
            if not (unmapped and material) and (self.FEW_QUESTIONS or d.confidence != "low"):
                continue          # low-confidence mappings are flagged in Master Data, not asked
            if self.FEW_QUESTIONS and d.method == "llm" and d.reasoning:
                continue          # the model judged it not an input (subtotal, memo line): flagged, not asked
            stmt = d.statement if d.statement in ("pnl", "bs") else None
            cands = [li for li in fsa.items(stmt, inputs_only=True)]
            if d.fsa_id and d.fsa_id in fsa.by_id():
                cands.sort(key=lambda li: li.id != d.fsa_id)
            sug = fsa.by_id().get(d.fsa_id or "")
            text = (f"'{d.source_label}' ({t.where}{', ' + d.sample if d.sample else ''}): "
                    + (f"suggested {sug.label} — {d.reasoning}" if sug else f"not mapped — {d.reasoning}")
                    + " Which FSA line is it?")
            hint = t.classification if t.classification in ("pnl", "bs") else None
            qid = _map_qid(self._label_keys.get(d.id, d.source_label), hint)
            if any(q.id == qid for q in out):
                continue
            out.append(Question(id=qid, agent=self.name, field_path="mapping_log." + d.id,
                                title=f"Where '{d.source_label}' belongs",
                                text=text, blocking=False,
                                options=[f"{li.label} [{li.id}]" for li in cands] + ["Ignore this line [ignore]"]))
        return out


def _is_plan_period(period: str | None) -> bool:
    """FY26E, FY27B, FY28P, FY29F: a projected year. FY25A and dates are not."""
    return bool(period) and bool(re.fullmatch(r"(?:FY)?\d{2,4}[EPBF]", str(period).strip(), re.I))


def _fy_of(period: str) -> int | None:
    """2025 for 'FY25A' / 'FY2025E'; None for a label that is not a fiscal year."""
    m = re.fullmatch(r"FY(\d{2}|\d{4})[A-Z]?", str(period or "").strip(), re.I)
    if not m:
        return None
    y = int(m.group(1))
    return y + 2000 if y < 100 else y
