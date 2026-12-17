"""Customer revenue files of any layout: the model reads each file first and returns a plan, code applies the plan,
checks the figures, and a second model call reviews the result against the original.

1. `plan_file`   one model call per file. It sees the opening and closing rows of every sheet and says what the file
                 is (the customer revenue, the same revenue split another way, or something else) and, sheet by
                 sheet, the period, the unit caption, where the names are, which columns hold the amount and which
                 rows are totals. It copies and points; it never adds, converts or computes.
2. `apply_plan`  code reads every figure the plan points at, converts each sheet to one unit, keeps part-year sheets
                 aside (attrition is measured on full years) and assembles one row per customer label.
3. `check_plan`  code checks the figures: cells the plan names exist and hold numbers, the amount columns add to
                 the file's own total column, a row read as a customer is not the sum of the rows above it, a row
                 left out as a total is one, and a part-year label is not read as a full year.
4. `review`      a second model call, told to find what is wrong: the original rows beside what was taken. It names
                 rows and sheets; it changes nothing.

The rules in customers.py stay as the reader when no model is configured, and as the fallback when a plan fails its
figure checks. Both model calls go through the provider, which writes the prompt and reply to the run's folder.
"""
from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path
from typing import Literal

from openpyxl.utils import get_column_letter
from pydantic import BaseModel, Field

from ppa.intake import units
from ppa.intake.customers import (CREDIT_RE, PART_YEAR, REPORTED, CustomerRead, CustomerRow, Dropped, _text,
                                  load_grids, parse_number)
from ppa.intake.periods import parse_period

PLAN_PROMPT = Path(__file__).with_name("customer_plan_prompt.md")
REVIEW_PROMPT = Path(__file__).with_name("customer_review_prompt.md")
VERSION = 3                                  # raise when the plan or the reading of it changes
HEAD_ROWS, TAIL_ROWS, MAX_COLS, CELL_CHARS = 60, 12, 30, 80
REVIEW_ROWS = 250
MONTH_RANGE = re.compile(r"\b(jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)[a-z]*\.?\s*(?:-|–|to)\s*"
                         r"(jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)[a-z]*", re.I)


# ----------------------------------------------------------------------------- the plan
class YearColumn(BaseModel):
    col: int = Field(ge=1, description="1-based column holding one period's revenue")
    label: str = Field(max_length=60, description="The column heading, copied as written")
    months: int = Field(default=12, ge=1, le=24, description="Months the period covers; 12 for a full year")


class SheetPlan(BaseModel):
    sheet: str = Field(description="Sheet name exactly as listed")
    use: bool = Field(description="True when this sheet's rows are customer revenue to read")
    why_not: str | None = Field(default=None, max_length=200, description="When use is false: why, in a few words")
    layout: Literal["one_period", "year_columns"] = Field(
        default="one_period",
        description="one_period: the whole sheet is one period (named in a title or the sheet name); "
                    "year_columns: one column per period")
    header_row: int = Field(ge=1, description="1-based row of the column headings")
    first_row: int = Field(ge=1, description="1-based first row of customer data")
    last_row: int | None = Field(default=None, description="1-based last row of customer data; null = to the end")
    name_col: int = Field(ge=1, description="1-based column of customer names")
    type_col: int | None = Field(default=None, description="1-based column of the customer type or group, if any")
    unit_caption: str | None = Field(default=None, max_length=120,
                                     description="The unit as written on this sheet (title or heading); null if none")
    period_label: str | None = Field(default=None, max_length=80,
                                     description="one_period: the period as written (title, heading or sheet name)")
    period_months: int = Field(default=12, ge=1, le=24, description="one_period: months the period covers")
    amount_cols: list[int] = Field(default_factory=list,
                                   description="one_period: the column holding each customer's amount, or, when "
                                               "there is no total column, the columns that together make it")
    total_col: int | None = Field(default=None,
                                  description="A column the file gives as each row's total across the other "
                                              "amount columns (for checking), if any")
    parts_cols: list[int] = Field(default_factory=list,
                                  description="When total_col is used: the columns that should add to it")
    year_cols: list[YearColumn] = Field(default_factory=list, description="year_columns: one entry per period")
    skip_rows: list[int] = Field(default_factory=list,
                                 description="1-based rows inside the data that are not customers: subtotals, "
                                             "totals, headings, notes, the company's own reported revenue")
    skip_labels: list[str] = Field(default_factory=list,
                                   description="Words that mark such rows anywhere in the sheet")
    pooled_labels: list[str] = Field(default_factory=list,
                                     description="Labels, copied exactly, of rows that stand for many buyers under "
                                                 "one heading rather than one named counterparty")


class FilePlan(BaseModel):
    content: Literal["customer_revenue", "same_revenue_other_split", "not_customer_revenue"] = Field(
        description="customer_revenue: revenue by customer to measure attrition on; same_revenue_other_split: "
                    "revenue already given by customer in another file, cut another way; not_customer_revenue: anything else")
    same_as: str | None = Field(default=None, max_length=200,
                                description="For same_revenue_other_split: what it repeats, as the file says it")
    customers_are: str = Field(default="customers", max_length=60,
                               description="What the rows are called in the file")
    sheets: list[SheetPlan]
    remarks: str | None = Field(default=None, max_length=400,
                                description="Anything the reader must know: an acquisition inside the years, "
                                            "names that changed, a part-year, revenue left outside the file")
    confidence: Literal["high", "medium", "low"] = "medium"


class Problem(BaseModel):
    """A fault found in a reading. Code checks write `what`; the reviewing model only names a kind, a sheet and a
    row, and code writes the sentence, so no model wording reaches the screen."""
    sheet: str | None = None
    row: int | None = None
    what: str = Field(default="", max_length=300)


KINDS = {
    "total_read_as_customer": "a total or subtotal is read as a customer",
    "customer_left_out": "a customer is left out",
    "customer_missing": "a customer in the file is not read",
    "value_differs": "the value read differs from the file",
    "wrong_period": "the period is not the one the file gives",
    "part_year_as_full": "part of a year is read as a full year",
    "wrong_unit": "the unit is not the one written on the sheet",
    "wrong_name_column": "names are read from the wrong column",
    "repeated_sheet_read": "a sheet repeating another sheet's figures is read",
    "sheet_not_read": "a sheet of customer revenue is not read",
    "same_customer_two_names": "one customer is read under two names",
}


class Finding(BaseModel):
    kind: Literal[tuple(KINDS)] = Field(description="What is wrong")
    sheet: str | None = None
    row: int | None = Field(default=None, description="1-based row, when the fault is in one row")


class Review(BaseModel):
    problems: list[Finding] = Field(default_factory=list,
                                    description="Each thing the reading got wrong; empty when nothing is wrong")


def said(f: Finding) -> str:
    where = " ".join(x for x in (f.sheet or "", f"row {f.row}" if f.row else "") if x)
    return (where + ": " if where else "") + KINDS[f.kind]


# ----------------------------------------------------------------------------- what the model sees
def preview(path: Path) -> str:
    """Every sheet's opening and closing rows as `row | A:value | B:value` text, with column numbers."""
    out = []
    for sheet, grid in load_grids(path).items():
        out.append(f"## sheet: {sheet} ({len(grid)} rows)")
        shown = list(range(min(len(grid), HEAD_ROWS)))
        if len(grid) > HEAD_ROWS:
            out_tail = list(range(max(HEAD_ROWS, len(grid) - TAIL_ROWS), len(grid)))
            shown += out_tail
        last = -1
        for r in shown:
            if r != last + 1:
                out.append("…")
            last = r
            cells = [f"{c + 1}:{_text(v)[:CELL_CHARS]}" for c, v in enumerate(grid[r][:MAX_COLS]) if _text(v)]
            if cells:
                out.append(f"{r + 1} | " + " | ".join(cells))
    return "\n".join(out)


def digest(path: Path) -> str:
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()[:16]


def _cached(folder: Path | None, kind: str, key: str, model):
    if folder is None:
        return None
    p = folder / f"{kind}_{key}_v{VERSION}.json"
    try:
        return model.model_validate_json(p.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def _keep(folder: Path | None, kind: str, key: str, value: BaseModel) -> None:
    if folder is None:
        return
    folder.mkdir(parents=True, exist_ok=True)
    (folder / f"{kind}_{key}_v{VERSION}.json").write_text(value.model_dump_json(indent=1), encoding="utf-8")


def plan_file(llm, agent: str, path: Path, original: str, cwd: Path, cache: Path | None = None) -> FilePlan:
    """The model's plan for reading one file. Kept by the file's content, so a re-run does not ask again."""
    from ppa.llm.provider import LLMRequest
    # the plan is kept by the file's content and by the prompt and schema that produced it: a prompt change reads again
    key = digest(path) + hashlib.sha256((PLAN_PROMPT.read_text(encoding="utf-8")
                                         + json.dumps(FilePlan.model_json_schema(), sort_keys=True)).encode()).hexdigest()[:8]
    if (got := _cached(cache, "plan", key, FilePlan)) is not None:
        return got
    res = llm.complete(LLMRequest(agent=agent, purpose=f"customer plan · {original}", role="mapping",
                                  system_prompt_file=PLAN_PROMPT, schema=FilePlan, cwd=cwd,
                                  user_content=f"File: {original}\n\n{preview(path)}"))
    _keep(cache, "plan", key, res.data)
    return res.data


# ----------------------------------------------------------------------------- applying it
def _cell(grid, r: int, c: int):
    """1-based row and column; None outside the sheet."""
    if 1 <= r <= len(grid) and 1 <= c <= len(grid[r - 1]):
        return grid[r - 1][c - 1]
    return None


def _ref(sheet: str, r: int, c: int) -> str:
    from openpyxl.utils import get_column_letter
    return f"{sheet}!{get_column_letter(c)}{r}"


def _part_year(label: str | None) -> bool:
    return bool(label and (PART_YEAR.search(label) or MONTH_RANGE.search(label)))


def _fiscal_year(label: str | None, sheet: str, fye_month: int) -> int | None:
    """The fiscal year a period label falls in: "FY 2023-24" -> 2024; "Apr-Sep 2025" with a March year end -> 2026."""
    months = ("jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec")
    for text in (label, sheet):
        if not text:
            continue
        span = MONTH_RANGE.search(text)
        year = re.findall(r"(?<!\d)(20\d\d)(?!\d)", text)
        if span and year:
            end = months.index(span.group(2)[:3].lower()) + 1
            return int(year[-1]) + (0 if end <= fye_month else 1)
        p = parse_period(text, fye_month)
        if p is not None and getattr(p, "fy", None):
            return p.fy
        m = re.search(r"(?<!\d)(20\d\d)\s*[-–/]\s*(\d\d)(?!\d)", text)
        if m:
            return 2000 + int(m.group(2))
        if year:
            return int(year[-1])
    return None


class Applied:
    """What a plan produced, before it is handed on as a CustomerRead."""

    def __init__(self, original: str):
        self.read = CustomerRead(file=original, layout="plan")
        self.problems: list[Problem] = []
        self.stubs: list[dict] = []            # part-year sheets: {sheet, label, months, fy, unit, values {name: v}}
        self.taken: list[dict] = []            # every row read: {sheet, row, name, period, value, cell}
        self.sheet_units: dict[str, str | None] = {}


def apply_plan(plan: FilePlan, path: Path, original: str, fye_month: int = 3) -> Applied:
    """Read the figures the plan points at. Values end in one unit: the unit of the latest full-year sheet."""
    out = Applied(original)
    read = out.read
    grids = load_grids(path)
    if plan.content != "customer_revenue":
        read.notes.append(f"{original}: not read as customer revenue"
                          + (": it repeats revenue given in another file" if plan.content == "same_revenue_other_split"
                             else "") + ".")
        return out
    used = [s for s in plan.sheets if s.use]
    for s in plan.sheets:
        if not s.use:
            read.sheets_excluded.append({"sheet": s.sheet, "evidence": s.why_not or "not customer revenue",
                                         "ambiguous": False})
        if s.sheet not in grids:
            out.problems.append(Problem(sheet=s.sheet, what="This sheet is not in the file."))
    used = [s for s in used if s.sheet in grids]
    for s in used:
        captions = [s.unit_caption or ""] + [_text(v) for row in grids[s.sheet][:max(s.header_row, 1)] for v in row]
        out.sheet_units[s.sheet] = units.detect_unit([c for c in captions if c])
    full_units = [out.sheet_units[s.sheet] for s in used
                  if out.sheet_units.get(s.sheet) and not (s.layout == "one_period" and s.period_months < 12)]
    file_unit = full_units[-1] if full_units else next((u for u in out.sheet_units.values() if u), None)
    read.unit = file_unit
    read.unit_basis = ("as written in the file" if file_unit else "")

    by_name: dict[str, CustomerRow] = {}
    for s in used:
        grid = grids[s.sheet]
        unit = out.sheet_units.get(s.sheet) or file_unit
        factor = 1.0
        if unit and file_unit and unit != file_unit:
            try:
                factor = units.convert(1.0, unit, file_unit)
            except (ValueError, KeyError):
                out.problems.append(Problem(sheet=s.sheet, what=f"Its unit ({unit}) cannot be converted to the "
                                                                f"file's ({file_unit})."))
                continue
            read.notes.append(f"{original} › {s.sheet}: {units.LABELS.get(unit, unit)} converted to "
                              f"{units.LABELS.get(file_unit, file_unit)}.")
        periods = _periods(s, out, fye_month)
        if not periods:
            continue
        skip_words = [w.casefold() for w in s.skip_labels if w.strip()]
        last = min(s.last_row or len(grid), len(grid))
        for r in range(s.first_row, last + 1):
            label = _text(_cell(grid, r, s.name_col)).strip()
            amounts = {key: _amount(grid, r, cols) for key, (cols, *_rest) in periods.items()}
            figures = {k: v for k, v in amounts.items() if v is not None}
            if not label and not figures:
                read.blank_rows += 1
                continue
            reason = ("a total or heading in the reading plan" if r in s.skip_rows else
                      "a total by its label" if any(w in label.casefold() for w in skip_words) else
                      "the company's own reported revenue" if REPORTED.search(label) else
                      "no name" if not label else "no figures" if not figures else None)
            if reason:
                read.dropped.append(Dropped(original, s.sheet, r, label, reason))
                continue
            kind = _text(_cell(grid, r, s.type_col)).strip() if s.type_col else ""
            for key, v in figures.items():
                cols, fy, months, plabel = periods[key]
                value = v * factor
                out.taken.append({"sheet": s.sheet, "row": r, "name": label, "period": plabel, "months": months,
                                  "value": value, "cell": _ref(s.sheet, r, cols[0])})
                if months < 12:
                    stub = next((x for x in out.stubs if x["sheet"] == s.sheet and x["label"] == plabel), None)
                    if stub is None:
                        stub = {"sheet": s.sheet, "label": plabel, "months": months, "fy": fy, "unit": file_unit,
                                "values": {}}
                        out.stubs.append(stub)
                    stub["values"][label] = stub["values"].get(label, 0.0) + value
                    continue
                row = by_name.get(label)
                if row is None:
                    row = by_name[label] = CustomerRow(name=label, values={}, file=original, sheet=s.sheet, row=r,
                                                       flag="credit_note" if CREDIT_RE.search(label) else None)
                    if kind:
                        row.attrs["type"] = kind
                else:
                    row.n_rows += 1
                row.values[fy] = row.values.get(fy, 0.0) + value
                row.cells[fy] = _ref(s.sheet, r, cols[0])
                row.parts.setdefault(fy, []).extend(
                    (s.sheet, f"{get_column_letter(c)}{r}", factor) for c in cols
                    if parse_number(_cell(grid, r, c)) is not None)
    read.rows = list(by_name.values())
    read.years = sorted({y for r in read.rows for y in r.values})
    read.found = bool(read.rows and read.years)
    for st in out.stubs:
        read.notes.append(f"{original} › {st['sheet']}: {st['label']} covers {st['months']} months; kept aside, "
                          f"attrition is measured on full years.")
    # plan.remarks stays in the logged exchange only: model wording is not put on the screen
    return out


def _periods(s: SheetPlan, out: Applied, fye_month: int) -> dict:
    """key -> (amount columns, fiscal year, months, label)."""
    found = {}
    if s.layout == "year_columns":
        for yc in s.year_cols:
            fy = _fiscal_year(yc.label, "", fye_month)
            if fy is None:
                out.problems.append(Problem(sheet=s.sheet, what=f"Column {yc.col} heading '{yc.label}' is not a period."))
                continue
            months = yc.months if yc.months != 12 or not _part_year(yc.label) else 0
            if months == 0:
                out.problems.append(Problem(sheet=s.sheet, what=f"'{yc.label}' reads as part of a year, not a full year."))
                continue
            found[f"c{yc.col}"] = ([yc.col], fy, months, yc.label)
        return found
    fy = _fiscal_year(s.period_label, s.sheet, fye_month)
    if fy is None:
        out.problems.append(Problem(sheet=s.sheet, what=f"No period could be read from '{s.period_label or s.sheet}'."))
        return found
    if s.period_months >= 12 and (_part_year(s.period_label) or _part_year(s.sheet)):
        out.problems.append(Problem(sheet=s.sheet, what=f"'{s.period_label or s.sheet}' reads as part of a year, "
                                                        "not a full year."))
        return found
    cols = s.amount_cols or ([s.total_col] if s.total_col else [])
    if not cols:
        out.problems.append(Problem(sheet=s.sheet, what="No amount column was given."))
        return found
    found["p"] = (cols, fy, s.period_months, s.period_label or s.sheet)
    return found


def _amount(grid, r: int, cols: list[int]) -> float | None:
    vals = [parse_number(_cell(grid, r, c)) for c in cols]
    vals = [v for v in vals if v is not None]
    return sum(vals) if vals else None


# ----------------------------------------------------------------------------- checking it
def _close(a: float, b: float) -> bool:
    return abs(a - b) <= max(0.05, 1e-4 * max(abs(a), abs(b)))      # figures rounded to two places


def check_plan(plan: FilePlan, path: Path, applied: Applied) -> list[Problem]:
    """Figure checks on what the plan produced. Each problem names a sheet and, where it can, a row."""
    problems = list(applied.problems)
    if plan.content != "customer_revenue":
        return problems
    grids = load_grids(path)
    for s in (x for x in plan.sheets if x.use and x.sheet in grids):
        grid = grids[s.sheet]
        last = min(s.last_row or len(grid), len(grid))
        names = [_text(_cell(grid, r, s.name_col)).strip() for r in range(s.first_row, last + 1)]
        if sum(1 for n in names if n and parse_number(n) is None) < max(1, len(names) // 3):
            problems.append(Problem(sheet=s.sheet, what=f"Column {s.name_col} does not hold names."))
        cols = s.amount_cols if s.layout == "one_period" else [y.col for y in s.year_cols]
        for c in cols:
            filled = [parse_number(_cell(grid, r, c)) for r in range(s.first_row, last + 1)]
            if sum(1 for v in filled if v is not None) < max(1, len([n for n in names if n]) // 3):
                problems.append(Problem(sheet=s.sheet, what=f"Column {c} holds few figures for an amount column."))
        # the file's own total column against its parts
        if s.total_col and s.parts_cols:
            for r in range(s.first_row, last + 1):
                total, parts = parse_number(_cell(grid, r, s.total_col)), _amount(grid, r, s.parts_cols)
                if total is not None and parts is not None and not _close(total, parts):
                    problems.append(Problem(sheet=s.sheet, row=r, what=f"Columns {s.parts_cols} add to {parts:,.2f}, "
                                                                       f"not the row's total {total:,.2f}."))
        # rows taken and rows left out, against the runs of rows above them
        rows_taken = [t for t in applied.taken if t["sheet"] == s.sheet]
        if not rows_taken:
            continue
        key_cols = s.amount_cols or ([s.total_col] if s.total_col else [])
        if s.layout == "year_columns":
            key_cols = [s.year_cols[0].col] if s.year_cols else []
        if not key_cols:
            continue
        value_at = {r: _amount(grid, r, key_cols) for r in range(s.first_row, last + 1)}
        taken_rows = sorted({t["row"] for t in rows_taken})
        taken_set = set(taken_rows)
        for i, r in enumerate(taken_rows):
            v = value_at.get(r)
            if v is None or v == 0:
                continue
            run = 0.0
            for j in range(i - 1, -1, -1):
                above = value_at.get(taken_rows[j])
                run += above or 0.0
                if i - j >= 2 and _close(run, v):
                    problems.append(Problem(sheet=s.sheet, row=r, what=f"Read as a customer, but it equals the sum "
                                                                       f"of rows {taken_rows[j]}–{taken_rows[i - 1]}."))
                    break
        dropped = [d for d in applied.read.dropped if d.sheet == s.sheet]
        for d in dropped:
            v = value_at.get(d.row)
            if v is None or d.reason in ("no name", "no figures"):
                continue
            above = [value_at.get(r) or 0.0 for r in taken_rows if r < d.row]
            sums_a_run = any(_close(sum(above[k:]), v) for k in range(len(above)))
            sums_totals = _close(sum(value_at.get(x.row) or 0.0 for x in dropped
                                     if x.row < d.row and x.reason != "no name"), v)
            if not sums_a_run and not sums_totals and "total" not in d.label.casefold():
                problems.append(Problem(sheet=s.sheet, row=d.row, what=f"Left out as a total, but '{d.label}' "
                                                                       "does not add up rows above it."))
        sheet_total = sum(value_at.get(r) or 0.0 for r in taken_set)
        grand = [d for d in dropped if value_at.get(d.row) is not None and _close(value_at[d.row], sheet_total)]
        if grand:
            applied.read.notes.append(f"{applied.read.file} › {s.sheet}: the customers read add to the sheet's "
                                      f"total in row {grand[-1].row}.")
    # two sheets giving the same full year
    seen: dict[tuple, str] = {}
    for s in (x for x in plan.sheets if x.use and x.layout == "one_period" and x.period_months >= 12):
        fy = _fiscal_year(s.period_label, s.sheet, 3)
        if fy is not None and (fy, "full") in seen:
            problems.append(Problem(sheet=s.sheet, what=f"Gives the same year as sheet {seen[(fy, 'full')]}."))
        elif fy is not None:
            seen[(fy, "full")] = s.sheet
    return problems


# ----------------------------------------------------------------------------- reviewing it
def _reading_text(plan: FilePlan, applied: Applied) -> str:
    lines = [f"What the file is: {plan.content}" + (f" (repeats {plan.same_as})" if plan.same_as else "")]
    for s in plan.sheets:
        if not s.use:
            lines.append(f"- {s.sheet}: not read ({s.why_not or 'no reason given'})")
            continue
        unit = applied.sheet_units.get(s.sheet)
        if s.layout == "one_period":
            what = (f"one period '{s.period_label}', {s.period_months} months, amount from column(s) "
                    f"{s.amount_cols or [s.total_col]}")
        else:
            what = "periods by column: " + ", ".join(f"{y.col}='{y.label}' ({y.months} months)" for y in s.year_cols)
        lines.append(f"- {s.sheet}: rows {s.first_row}–{s.last_row or 'end'}, names in column {s.name_col}, {what}, "
                     f"unit {units.LABELS.get(unit, unit) if unit else 'not stated'}")
    lines.append(f"Values below are in {units.LABELS.get(applied.read.unit, applied.read.unit) or 'the file unit'}.")
    lines.append("")
    lines.append("Rows taken (sheet!row | name | period | value):")
    for t in applied.taken[:REVIEW_ROWS]:
        lines.append(f"{t['sheet']}!{t['row']} | {t['name']} | {t['period']} | {t['value']:,.2f}")
    if len(applied.taken) > REVIEW_ROWS:
        lines.append(f"… {len(applied.taken) - REVIEW_ROWS} more rows taken")
    lines.append("")
    lines.append("Rows left out (sheet!row | label | why):")
    for d in applied.read.dropped:
        lines.append(f"{d.sheet}!{d.row} | {d.label} | {d.reason}")
    for st in applied.stubs:
        lines.append(f"Kept aside as part of a year: {st['sheet']} '{st['label']}' ({st['months']} months)")
    return "\n".join(lines)


def review(llm, agent: str, path: Path, original: str, plan: FilePlan, applied: Applied, cwd: Path,
           cache: Path | None = None) -> Review:
    """The second look: the original rows beside the reading. Kept by file content and reading."""
    from ppa.llm.provider import LLMRequest
    text = _reading_text(plan, applied)
    key = digest(path) + hashlib.sha256(text.encode()).hexdigest()[:8]
    if (got := _cached(cache, "review", key, Review)) is not None:
        return got
    res = llm.complete(LLMRequest(agent=agent, purpose=f"customer review · {original}", role="judgement",
                                  system_prompt_file=REVIEW_PROMPT, schema=Review, cwd=cwd,
                                  user_content=f"File: {original}\n\n# The file\n{preview(path)}\n\n# The reading\n{text}"))
    _keep(cache, "review", key, res.data)
    return res.data


def summary(plan: FilePlan, applied: Applied) -> str:
    """One line on how the file was read, for the agent's notes."""
    used = [s for s in plan.sheets if s.use]
    parts = []
    for s in used:
        unit = applied.sheet_units.get(s.sheet)
        label = s.period_label if s.layout == "one_period" else ", ".join(y.label for y in s.year_cols)
        parts.append(f"{s.sheet} ({label}{', ' + units.LABELS.get(unit, unit) if unit else ''})")
    return (f"{applied.read.file}: {plan.customers_are} read from " + "; ".join(parts)
            + f"; {len(applied.read.rows)} names, {len(applied.read.dropped)} rows left out.")


def as_json(obj) -> str:
    return json.dumps(obj, ensure_ascii=False, default=str)
