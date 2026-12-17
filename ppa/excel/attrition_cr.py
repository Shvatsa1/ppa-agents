"""GT's Attrition sheet, the Inputs_v2 customer-relationships inputs, and the full model file.

The full model template (`templates/GT_PPA_Model_Template.xlsx`, GT's model made deal-neutral) holds
Attrition at 100 customers x 4 years, CR, CC, DCF and the rest as formulas. This module:

  * `attrition_formulas(n, m, rule)`  the pattern generator: every formula of an Attrition sheet sized
    n customer rows x m years. With rule="template" at 100 x 4 it reproduces the template string for string
    (tests/test_attrition_cr.py); the other rules change only the lost block.
  * `resize_attrition(ws, n, m, rule)` rewrites the sheet from row 9 down; `rewrite_attrition_refs` points
    every formula elsewhere in the workbook that reads Attrition at the row carrying the same label.
  * `fill_attrition(ws, n, m, customers)` writes values only: B (name), C (merge into), E.. (revenue).
  * `export_model(state, upload_dir, run_dir)` builds `<run>/model.xlsx`: the full template, Data Entry's
    Master Data / FSA-PL / FSA -BS copied in (fallback route until Data Entry writes into the full template
    itself), Attrition resized and filled, Inputs_v2!C143 set, iterative calculation on.
  * `python_stats(...)` recomputes what the Attrition formulas give, for checks only: the workbook is the
    authority and the model never does this arithmetic.
  * `read_overrides(path)` reads consultant-typed Inputs_v2 cells and Attrition merge-into cells back.
  * `pending_upstream(...)` classifies CR error cells: pending (traces to a blank upstream input) or broken.
    Pass `target="C70"` to list blank inputs of that cell instead (a zero counts as filled).

Lost rules (setting CR_LOST_RULE):
  first_drop    (default, Shantanu's rule D2) lost in the first later year at or below the threshold, once,
                at base-year revenue, even if the customer returns
  gt_next_year  GT's variant: as first_drop, and the following year must also be at or below the threshold
  template      the template's own formula: at or below the threshold in every year to the last
  gt_top_n      GT's top-customer method: lost as `template`, but the N largest customers by base-year revenue
                are never counted lost. Attrition per year is the others' lost revenue over the others'
                base-year revenue; the average of those is weighted by (1 - the top N's share of revenue in the
                last year), i.e. the top N are taken to stay. N is typed on the sheet (setting CR_TOP_N, default
                10); five rows below the summary show N, the N-th largest base-year revenue, the top N's share
                by year, the others' base-year revenue and their unweighted average. A customer is a top
                customer when its base-year revenue is positive and at least the N-th largest, so ties at the
                N-th place all count. Every formula is one calc.py evaluates (IF, AND, SUMIFS, LARGE ...), so the
                rate is stored without Excel.

Exclusions (`intangibles.customer_relationships.exclusions`): [{"name", "reason", "status", "set_by", "note"}],
`name` the merged customer name (case-insensitive), `reason` "related_party" | "not_a_customer", `status`
"suggested" | "confirmed". Confirmed ones are left out of Attrition (rows not written) and of the order book's
stub total; suggested ones are only reported. See `excluded_names`.
"""
from __future__ import annotations

import json
import math
import re
from copy import copy
from pathlib import Path
from typing import Any

from openpyxl import load_workbook
from openpyxl.utils import get_column_letter as L

from ppa import config
from ppa.excel import cells

MODEL_TEMPLATE = config.ROOT / "templates" / "GT_PPA_Model_Template.xlsx"
SHEET = "Attrition"
FIRST = cells.row("attrition.first_customer")  # first customer row


def _absolute(name: str) -> str:
    sheet, a1 = cells.ref(name)
    col, row = re.fullmatch(r"([A-Z]+)(\d+)", a1).groups()
    return f"{sheet}!${col}${row}"


T_REF = _absolute("cr.lost_threshold")         # lost / new threshold
OVERRIDE_REF = _absolute("cr.attrition_override")   # consultant's attrition rate
BASE_YEAR_CELL = cells.ref("cr.base_year")
SGA_CELL = cells.ref("cr.sga_not_required")
OVERRIDE_CELLS = tuple(cells.cell(n) for n in ("cr.lost_threshold", "cr.attrition_override", "cr.sga_not_required",
                                               "cr.new_customer_share", "cr.renewal_probability", "cr.existing_growth"))
RULES = ("first_drop", "gt_next_year", "template", "gt_top_n")
TOP_N_DEFAULT = 10
EXCLUDE_REASONS = ("related_party", "not_a_customer")
FSA_COPY = ("FSA-PL", "FSA -BS")
MASTER = "Master Data"

# summary rows: offset from the "Total" row -> label in column B (as in the template)
SUMMARY = {
    0: "Total",
    1: "Total revenue as per FSA-PL",
    2: "Difference",
    4: "Total revenue (duplicates merged)",
    5: "Revenue from customers lost (base-year revenue)",
    6: "Attrition % of base-year revenue",
    7: "Average attrition",
    8: "Average attrition, rounded up",
    9: "Attrition rate used",
    11: "Revenue from new customers",
    12: "New customers % of revenue",
    13: "Average new customer share",
    14: "Average new customer share, rounded up",
    16: "Revenue from existing customers",
    17: "Growth - existing customers",
    18: "Average growth - existing customers",
}
# extra summary rows of the gt_top_n rule, below SUMMARY (offset from "Total")
TOP_N = {
    20: "Top customers left out of attrition (number)",
    21: "Base-year revenue of the smallest top customer",
    22: "Top customers' share of revenue",
    23: "Base-year revenue, other customers",
    24: "Average attrition, other customers",
}
TOP_N_ROW = 20
BLOCK_TITLES = ("Revenue as reported", "Revenue, duplicate names merged",
                "Attrition (lost revenue at base-year revenue)", "New customers", "Existing customers")
COL_TITLES = {1: "S. No.", 2: "Customer", 3: "Merge into (blank = own name)", 4: "Customer (merged)"}


def lost_rule() -> str:
    """GT's own rule by default: a customer is lost only if it stays at zero in every later year."""
    r = (config.setting("CR_LOST_RULE", "template") or "template").strip().lower()
    return r if r in RULES else "template"


def top_n_setting() -> int:
    """N for the gt_top_n rule: setting CR_TOP_N, else 10. A negative or unreadable value gives the default."""
    try:
        n = int(float(config.setting("CR_TOP_N", TOP_N_DEFAULT) or TOP_N_DEFAULT))
    except (TypeError, ValueError):
        return TOP_N_DEFAULT
    return n if n >= 0 else TOP_N_DEFAULT


def excluded_names(exclusions: list[dict] | None, *, include_suggested: bool = False) -> dict[str, str]:
    """casefolded merged name -> reason, for confirmed exclusions (and suggested ones when asked)."""
    out: dict[str, str] = {}
    for e in exclusions or []:
        name = str((e or {}).get("name") or "").strip()
        if not name:
            continue
        if e.get("status") == "suggested" and not include_suggested:
            continue
        reason = e.get("reason") if e.get("reason") in EXCLUDE_REASONS else "not_a_customer"
        out[name.casefold()] = reason
    return out


def apply_exclusions(customers: list[dict], exclusions: list[dict] | None) -> tuple[list[dict], list[str]]:
    """Customers rows minus those whose merged name (merge_into, else name) is excluded. Returns (kept,
    merged names left out, in first-seen order)."""
    gone = excluded_names(exclusions)
    if not gone:
        return list(customers), []
    kept: list[dict] = []
    left: list[str] = []
    for cu in customers:
        key = str(cu.get("merge_into") or cu.get("name") or "").strip()
        if key.casefold() in gone:
            if key not in left:
                left.append(key)
        else:
            kept.append(cu)
    return kept, left


# ----------------------------------------------------------------------------- layout
class Layout:
    """Columns and rows of an Attrition sheet with n customer rows and m years."""

    def __init__(self, n: int, m: int):
        if m < 2:
            raise ValueError("the Attrition sheet needs at least two years")
        self.n, self.m = n, m
        self.last = FIRST + n - 1
        self.total = FIRST + n + 1                       # "Total" row (112 at n = 100)

    def raw(self, i: int) -> int:
        return 5 + i

    def merged(self, i: int) -> int:
        return 6 + self.m + i

    def lost(self, k: int) -> int:                       # k = 1 .. m-1
        return 7 + 2 * self.m + k - 1

    def new(self, k: int) -> int:
        return 7 + 3 * self.m + k - 1

    def exist(self, k: int) -> int:
        return 7 + 4 * self.m + k - 1

    def block_starts(self) -> list[int]:
        return [self.raw(0), self.merged(0), self.lost(1), self.new(1), self.exist(1)]

    def row(self, label: str) -> int:
        off = next(o for o, lab in {**SUMMARY, **TOP_N}.items() if lab == label)
        return self.total + off

    def max_col(self) -> int:
        return self.exist(self.m - 1)


def _top_n_ref(lay: Layout) -> str:
    return f"$D${lay.total + TOP_N_ROW}"


def _cut_ref(lay: Layout) -> str:
    """The N-th largest positive base-year revenue (0 when N is 0 or no customer has base-year revenue)."""
    return f"$D${lay.total + TOP_N_ROW + 1}"


def _lost_formula(lay: Layout, r: int, k: int, rule: str) -> str:
    m, T = lay.m, T_REF
    mb = f"{L(lay.merged(0))}{r}"
    mk = f"{L(lay.merged(k))}{r}"
    prior = f"COUNTIF({L(lay.merged(1))}{r}:{L(lay.merged(k - 1))}{r},\">\"&{T})={k - 1}" if k >= 2 else None
    if rule == "gt_top_n":
        inner = _lost_formula(lay, r, k, "template")[1:]
        return f"=IF(AND({_top_n_ref(lay)}>0,{mb}>0,{mb}>={_cut_ref(lay)}),0,{inner})"
    if rule == "template":
        parts = [f"{mb}>0"] + ([prior] if prior else []) + [
            f"COUNTIF({mk}:{L(lay.merged(m - 1))}{r},\"<=\"&{T})={m - k}"]
    else:
        parts = [f"{mb}>{T}"] + ([prior] if prior else []) + [f"{mk}<={T}"]
        if rule == "gt_next_year" and k < m - 1:
            parts.append(f"{L(lay.merged(k + 1))}{r}<={T}")
    return f"=IF(AND({','.join(parts)}),{mb},0)"


def attrition_formulas(n: int, m: int, rule: str = "first_drop") -> dict[str, str]:
    """coordinate -> formula for every formula cell of the sheet (rows 10 down)."""
    lay, T, out = Layout(n, m), T_REF, {}
    # row 10: year headers
    out[f"{L(lay.raw(0))}10"] = "=Inputs_v2!$C$143"
    for i in range(1, m):
        out[f"{L(lay.raw(i))}10"] = f"={L(lay.raw(i - 1))}10+1"
    for i in range(m):
        out[f"{L(lay.merged(i))}10"] = f"={L(lay.raw(i))}10"
    for k in range(1, m):
        for col in (lay.lost(k), lay.new(k), lay.exist(k)):
            out[f"{L(col)}10"] = f"={L(lay.raw(k))}10"
    # customer rows
    for r in range(FIRST, lay.last + 1):
        out[f"D{r}"] = f'=IF(C{r}="",B{r},C{r})'
        for i in range(m):
            raw = L(lay.raw(i))
            out[f"{L(lay.merged(i))}{r}"] = (
                f'=IF($D{r}="",0,IF(COUNTIF($D${FIRST}:$D{r},$D{r})=1,'
                f'SUMIF($D${FIRST}:$D${lay.last},$D{r},{raw}${FIRST}:{raw}${lay.last}),0))')
        mb = f"{L(lay.merged(0))}{r}"
        for k in range(1, m):
            mk = f"{L(lay.merged(k))}{r}"
            out[f"{L(lay.lost(k))}{r}"] = _lost_formula(lay, r, k, rule)
            out[f"{L(lay.new(k))}{r}"] = (f"=IF(AND(COUNTIF({mb}:{L(lay.merged(k - 1))}{r},\">\"&{T})=0,"
                                         f"{mk}>{T}),{mk},0)")
            out[f"{L(lay.exist(k))}{r}"] = f"=IF({mb}>0,{mk},0)"
    # summary
    t = lay.total
    cols = [lay.raw(i) for i in range(m)] + [lay.merged(i) for i in range(m)] + \
           [c for k in range(1, m) for c in (lay.lost(k),)] + [lay.new(k) for k in range(1, m)] + \
           [lay.exist(k) for k in range(1, m)]
    for c in sorted(cols):
        out[f"{L(c)}{t}"] = f"=SUM({L(c)}{FIRST}:{L(c)}{lay.last})"
    E = L(lay.raw(0))
    for i in range(m):
        c = L(lay.raw(i))
        out[f"{c}{t + 1}"] = (f"=IFERROR(INDEX('FSA-PL'!$C$15:$G$15,MATCH({c}$10,'FSA-PL'!$C$10:$G$10,0)),0)")
        out[f"{c}{t + 2}"] = f"={c}{t}-{c}{t + 1}"
        out[f"{c}{t + 4}"] = f"={L(lay.merged(i))}{t}"
    for k in range(1, m):
        c = L(lay.raw(k))
        out[f"{c}{t + 5}"] = f"={L(lay.lost(k))}{t}"
        out[f"{c}{t + 6}"] = f"=IF(${E}{t + 4}=0,0,{c}{t + 5}/${E}{t + 4})"
        out[f"{c}{t + 11}"] = f"={L(lay.new(k))}{t}"
        out[f"{c}{t + 12}"] = f"=IF({c}{t + 4}=0,0,{c}{t + 11}/{c}{t + 4})"
        p = L(lay.raw(k - 1))
        out[f"{c}{t + 17}"] = f"=IF({p}{t + 16}=0,0,{c}{t + 16}/{p}{t + 16}-1)"
        out[f"{c}{t + 16}"] = f"={L(lay.exist(k))}{t}"
    out[f"{E}{t + 16}"] = f"={E}{t + 4}"
    f1, fl = L(lay.raw(1)), L(lay.raw(m - 1))
    out[f"D{t + 7}"] = f"=AVERAGE({f1}{t + 6}:{fl}{t + 6})"
    out[f"D{t + 8}"] = f"=ROUNDUP(D{t + 7},2)"
    out[f"D{t + 9}"] = f'=IF({OVERRIDE_REF}="",D{t + 8},{OVERRIDE_REF})'
    out[f"D{t + 13}"] = f"=AVERAGE({f1}{t + 12}:{fl}{t + 12})"
    out[f"D{t + 14}"] = f"=ROUNDUP(D{t + 13},2)"
    out[f"D{t + 18}"] = f"=AVERAGE({f1}{t + 17}:{fl}{t + 17})"
    if rule == "gt_top_n":
        col0 = L(lay.merged(0))
        base_rng = f"${col0}${FIRST}:${col0}${lay.last}"
        N, cut = _top_n_ref(lay), _cut_ref(lay)
        pos = f"COUNTIF({base_rng},\">0\")"
        out[f"D{t + 21}"] = f"=IF(OR({N}<=0,{pos}=0),0,LARGE({base_rng},MIN({N},{pos})))"

        def top_sum(rng: str) -> str:
            return f"IF({cut}<=0,0,SUMIFS({rng},{base_rng},\">=\"&{cut},{base_rng},\">0\"))"
        for i in range(m):
            c, mi = L(lay.raw(i)), L(lay.merged(i))
            out[f"{c}{t + 22}"] = f"=IF({c}{t + 4}=0,0,{top_sum(f'${mi}${FIRST}:${mi}${lay.last}')}/{c}{t + 4})"
        out[f"{E}{t + 23}"] = f"={E}{t + 4}-{top_sum(base_rng)}"
        for k in range(1, m):
            c = L(lay.raw(k))
            out[f"{c}{t + 6}"] = f"=IF(${E}{t + 23}=0,0,{c}{t + 5}/${E}{t + 23})"
        out[f"D{t + 24}"] = f"=AVERAGE({f1}{t + 6}:{fl}{t + 6})"
        out[f"D{t + 7}"] = f"=D{t + 24}*(1-{fl}{t + 22})"
    return out


def attrition_texts(n: int, m: int, rule: str = "first_drop", top_n: int | None = None) -> dict[str, Any]:
    """coordinate -> constant (labels, serial numbers, and N under gt_top_n) for rows 9 down."""
    lay, out = Layout(n, m), {}
    for c, title in zip(lay.block_starts(), BLOCK_TITLES):
        out[f"{L(c)}9"] = title
    for c, title in COL_TITLES.items():
        out[f"{L(c)}10"] = title
    for r in range(FIRST, lay.last + 1):
        out[f"A{r}"] = r - FIRST + 1
    for off, lab in SUMMARY.items():
        out[f"B{lay.total + off}"] = lab
    if rule == "gt_top_n":
        for off, lab in TOP_N.items():
            out[f"B{lay.total + off}"] = lab
        out[f"D{lay.total + TOP_N_ROW}"] = int(top_n_setting() if top_n is None else top_n)
    return out


def detect_layout(ws) -> tuple[int, int]:
    """(n, m) of an Attrition sheet as it stands: n from the 'Total' row, m from the year-header chain."""
    total = next((r for r in range(FIRST, ws.max_row + 1) if ws.cell(r, 2).value == SUMMARY[0]), None)
    if total is None:
        raise ValueError("Attrition sheet has no 'Total' row in column B")
    m = 1
    while isinstance(ws.cell(10, 5 + m).value, str) and re.fullmatch(
            rf"={L(4 + m)}10\+1", ws.cell(10, 5 + m).value.replace("$", "")):
        m += 1
    return total - FIRST - 1, m


def label_rows(ws) -> dict[int, str]:
    """row -> summary label for the current sheet."""
    n, _ = detect_layout(ws)
    t = FIRST + n + 1
    return {t + off: lab for off, lab in {**SUMMARY, **TOP_N}.items() if ws.cell(t + off, 2).value == lab}


def top_n_row(ws) -> int | None:
    """Row of the typed N on an Attrition sheet built with gt_top_n, else None."""
    try:
        n, _ = detect_layout(ws)
    except ValueError:
        return None
    r = FIRST + n + 1 + TOP_N_ROW
    return r if ws.cell(r, 2).value == TOP_N[TOP_N_ROW] else None


_ATT_REF = re.compile(r"(Attrition!\$?)([A-Z]{1,3})(\$?)(\d+)")


def rewrite_attrition_refs(wb, old_rows: dict[int, str], new_layout: Layout) -> list[str]:
    """Point formulas on other sheets that read an Attrition summary row at the row carrying the same label.
    A reference into a non-summary row is reported, never guessed."""
    problems: list[str] = []
    for ws in wb.worksheets:
        if ws.title == SHEET:
            continue
        for (r, c), cell in list(ws._cells.items()):
            v = cell.value
            if not (isinstance(v, str) and v.startswith("=") and "Attrition!" in v):
                continue

            def sub(mt):
                row = int(mt.group(4))
                lab = old_rows.get(row)
                if lab is None:
                    problems.append(f"{ws.title}!{cell.coordinate} reads Attrition row {row}, which has no "
                                    f"summary label")
                    return mt.group(0)
                return f"{mt.group(1)}{mt.group(2)}{mt.group(3)}{new_layout.row(lab)}"
            cell.value = _ATT_REF.sub(sub, v)
    return problems


def resize_attrition(wb, n: int, m: int, rule: str = "first_drop", top_n: int | None = None) -> Layout:
    ws = wb[SHEET]
    old_rows = label_rows(ws)
    old_n, old_m = detect_layout(ws)
    widths = {k: v.width for k, v in ws.column_dimensions.items() if v.width}
    for key in [k for k in ws._cells if k[0] >= 9]:
        del ws._cells[key]
    lay = Layout(n, m)
    for coord, v in attrition_texts(n, m, rule, top_n).items():
        ws[coord] = v
    for coord, f in attrition_formulas(n, m, rule).items():
        ws[coord] = f
    if widths:                                            # carry the template's column widths per block
        old = Layout(old_n, old_m)
        for new_c, old_c in _block_column_map(lay, old).items():
            w = widths.get(L(old_c))
            if w:
                ws.column_dimensions[L(new_c)].width = w
    rewrite_attrition_refs(wb, old_rows, lay)
    return lay


def _block_column_map(new: Layout, old: Layout) -> dict[int, int]:
    out = {c: c for c in range(1, 5)}
    for i in range(new.m):
        j = min(i, old.m - 1)
        out[new.raw(i)], out[new.merged(i)] = old.raw(j), old.merged(j)
    for k in range(1, new.m):
        j = min(k, old.m - 1)
        out[new.lost(k)], out[new.new(k)], out[new.exist(k)] = old.lost(j), old.new(j), old.exist(j)
    return out


def size_for(n_rows: int) -> int:
    return max(100, n_rows + 20)


def _is_formula(cell) -> bool:
    from ppa.excel.writer import is_formula
    return is_formula(cell)


def write_text(cell, text: str) -> None:
    """Write a client name as text: never a formula, whatever it starts with."""
    if _is_formula(cell):
        raise ValueError(f"refusing to overwrite formula cell {cell.coordinate}")
    cell.value = text
    cell.data_type = "s"


def fill_attrition(wb, lay: Layout, customers: list[dict], base_year: int, years: list[int],
                   written_cells: list | None = None) -> int:
    """customers: [{name, merge_into, values: {year: float}}] in sheet order. Values only."""
    ws = wb[SHEET]
    if len(customers) > lay.n:
        raise ValueError(f"{len(customers)} customers do not fit {lay.n} rows")
    written = 0
    for i, cu in enumerate(customers):
        r = FIRST + i
        write_text(ws.cell(r, 2), cu["name"])
        if written_cells is not None:
            written_cells.append((SHEET, ws.cell(r, 2).coordinate))
        if cu.get("merge_into"):
            write_text(ws.cell(r, 3), cu["merge_into"])
            if written_cells is not None:
                written_cells.append((SHEET, ws.cell(r, 3).coordinate))
        for j, y in enumerate(years):
            cell = ws.cell(r, lay.raw(j))
            if _is_formula(cell):
                raise ValueError(f"refusing to overwrite formula cell {cell.coordinate}")
            v = (cu.get("values") or {}).get(str(y), (cu.get("values") or {}).get(y))
            cell.value = round(float(v), 6) if v is not None else 0.0
            written += 1
            if written_cells is not None:
                written_cells.append((SHEET, cell.coordinate))
    sh, coord = BASE_YEAR_CELL
    cell = wb[sh][coord]
    if _is_formula(cell):
        raise ValueError(f"refusing to overwrite formula cell {sh}!{coord}")
    cell.value = int(base_year)
    if written_cells is not None:
        written_cells.append((sh, coord))
    return written


# ----------------------------------------------------------------------------- Python recomputation (checks only)
def merged_groups(customers: list[dict], years: list[int]) -> list[tuple[str, dict[int, float]]]:
    """What column J.. holds: the first occurrence of each merged name carries the sum (case-insensitive,
    as COUNTIF/SUMIF match)."""
    order: list[str] = []
    sums: dict[str, dict[int, float]] = {}
    for cu in customers:
        d = (cu.get("merge_into") or cu["name"])
        k = d.lower()
        if k not in sums:
            order.append(k)
            sums[k] = {y: 0.0 for y in years}
        vals = cu.get("values") or {}
        for y in years:
            sums[k][y] += float(vals.get(str(y), vals.get(y)) or 0.0)
    return [(k, sums[k]) for k in order]


def _roundup(x: float, d: int = 2) -> float:
    s = round(abs(x) * 10 ** d, 9)
    return math.copysign(math.ceil(s) / 10 ** d, x) if s else 0.0


def top_customers(groups: list[tuple[str, dict[int, float]]], base_year: int, n: int) -> tuple[set[str], float]:
    """(merged keys of the top-N customers, the N-th largest positive base-year revenue): as the gt_top_n
    formulas decide it, ties at the N-th place included."""
    pos = sorted((v[base_year] for _, v in groups if v[base_year] > 0), reverse=True)
    if n <= 0 or not pos:
        return set(), 0.0
    cut = pos[min(n, len(pos)) - 1]
    return {k for k, v in groups if v[base_year] > 0 and v[base_year] >= cut}, cut


def python_stats(customers: list[dict], years: list[int], threshold: float = 0.0, rule: str = "first_drop",
                 override: float | None = None, top_n: int | None = None) -> dict:
    groups = merged_groups(customers, years)
    m, T = len(years), threshold
    b = years[0]
    lost = {y: 0.0 for y in years[1:]}
    new = {y: 0.0 for y in years[1:]}
    exist = {y: 0.0 for y in years[1:]}
    lost_rows: dict[str, int] = {}
    n_top = (top_n_setting() if top_n is None else int(top_n)) if rule == "gt_top_n" else 0
    top, cut = top_customers(groups, b, n_top)
    for key, v in groups:
        seq = [v[y] for y in years]
        for k in range(1, m):
            if rule in ("template", "gt_top_n"):
                hit = seq[0] > 0 and all(x > T for x in seq[1:k]) and all(x <= T for x in seq[k:])
                if rule == "gt_top_n" and key in top:
                    hit = False
            else:
                hit = seq[0] > T and all(x > T for x in seq[1:k]) and seq[k] <= T
                if hit and rule == "gt_next_year" and k < m - 1:
                    hit = seq[k + 1] <= T
            if hit:
                lost[years[k]] += seq[0]
                lost_rows[key] = lost_rows.get(key, 0) + 1
            if all(x <= T for x in seq[:k]) and seq[k] > T:
                new[years[k]] += seq[k]
            if seq[0] > 0:
                exist[years[k]] += seq[k]
    total = {y: sum(v[y] for _, v in groups) for y in years}
    top_rev = {y: sum(v[y] for k, v in groups if k in top) for y in years}
    top_share = {y: (0.0 if total[y] == 0 else top_rev[y] / total[y]) for y in years}
    denom = total[b] - top_rev[b]
    att = {y: (0.0 if denom == 0 else lost[y] / denom) for y in years[1:]}
    avg_others = sum(att.values()) / len(att)
    avg = avg_others * (1 - top_share[years[-1]]) if rule == "gt_top_n" else avg_others
    rounded = _roundup(avg, 2)
    used = override if override is not None else rounded
    share = {y: (0.0 if total[y] == 0 else new[y] / total[y]) for y in years[1:]}
    share_avg = sum(share.values()) / len(share)
    exist_row = {b: total[b], **exist}
    growth = {}
    for i in range(1, m):
        prev, cur = exist_row[years[i - 1]], exist_row[years[i]]
        growth[years[i]] = 0.0 if prev == 0 else cur / prev - 1
    return {"total": total, "lost": lost, "attrition_pct": att, "attrition_avg": avg,
            "attrition_rounded": rounded, "attrition_used": used, "renewal_probability": 1 - used,
            "new": new, "new_share": share, "new_share_avg": share_avg, "new_share_rounded": _roundup(share_avg, 2),
            "existing": exist_row, "existing_growth": growth,
            "existing_growth_avg": sum(growth.values()) / len(growth),
            "lost_counts": lost_rows, "groups": len(groups),
            "top_n": n_top, "top_customers": sorted(top), "top_cut": cut, "top_share": top_share,
            "others_base": denom, "attrition_avg_others": avg_others}


# ----------------------------------------------------------------------------- copying Data Entry's sheets
def _copy_cell_style(src, dst) -> None:
    if src.has_style:
        dst.font, dst.fill, dst.border = copy(src.font), copy(src.fill), copy(src.border)
        dst.alignment, dst.number_format, dst.protection = copy(src.alignment), src.number_format, copy(src.protection)


def copy_sheet_whole(src_ws, wb, title: str) -> None:
    """Copy a sheet (values, formulas, styles, widths, hidden columns, validation, filter) into `wb`,
    replacing a sheet of the same title."""
    if title in wb.sheetnames:
        del wb[title]
    ws = wb.create_sheet(title)
    for row in src_ws.iter_rows():
        for c in row:
            if c.value is None and not c.has_style:
                continue
            d = ws.cell(row=c.row, column=c.column, value=c.value)
            d.data_type = c.data_type
            _copy_cell_style(c, d)
    for k, dim in src_ws.column_dimensions.items():
        ws.column_dimensions[k].width = dim.width
        ws.column_dimensions[k].hidden = dim.hidden
    for k, dim in src_ws.row_dimensions.items():
        if dim.height:
            ws.row_dimensions[k].height = dim.height
    for rng in src_ws.merged_cells.ranges:
        ws.merge_cells(str(rng))
    for dv in src_ws.data_validations.dataValidation:
        ws.add_data_validation(copy(dv))
    ws.freeze_panes = src_ws.freeze_panes
    if src_ws.auto_filter.ref:
        ws.auto_filter.ref = src_ws.auto_filter.ref


def _labels(ws) -> list:
    return [ws.cell(r, 2).value for r in range(1, ws.max_row + 1)]


def copy_changed_cells(de_ws, base_ws, model_ws, copied: list | None = None) -> tuple[int, str | None]:
    """Copy every cell Data Entry changed relative to the template it started from. Refuses (returns a
    reason) when the base and model templates do not have the same column B labels row for row.
    `copied`, when given, receives (sheet, cell) for each value copied."""
    if _labels(base_ws) != _labels(model_ws):
        return 0, (f"{model_ws.title}: row labels differ between Data Entry's template and the model "
                   f"template, so its figures were not copied")
    n = 0
    keys = set(de_ws._cells) | set(base_ws._cells)
    for (r, c) in sorted(keys):
        dv = de_ws._cells[(r, c)].value if (r, c) in de_ws._cells else None
        bv = base_ws._cells[(r, c)].value if (r, c) in base_ws._cells else None
        if dv != bv:
            model_ws.cell(row=r, column=c).value = dv
            n += 1
            if copied is not None:
                copied.append((model_ws.title, model_ws.cell(row=r, column=c).coordinate))
    return n, None


# ----------------------------------------------------------------------------- overrides
def read_overrides(path: Path) -> dict:
    """Consultant-typed inputs in a model workbook: Inputs_v2 C144/C145/C148 and C149:C151 when typed as
    values, and Attrition column C merge-into names. Formulas are not overrides."""
    out: dict = {"inputs": {}, "merges": {}}
    wb = load_workbook(path)
    if "Inputs_v2" in wb.sheetnames:
        ws = wb["Inputs_v2"]
        for coord in OVERRIDE_CELLS:
            v = ws[coord].value
            if v is not None and not (isinstance(v, str) and v.startswith("=")):
                out["inputs"][coord] = v
    if SHEET in wb.sheetnames:
        ws = wb[SHEET]
        try:
            n, _ = detect_layout(ws)
        except ValueError:
            n = 0
        for r in range(FIRST, FIRST + n):
            b, c = ws.cell(r, 2).value, ws.cell(r, 3).value
            if b and c and not str(c).startswith("="):
                out["merges"][str(b)] = str(c)
        r = top_n_row(ws)
        v = ws.cell(r, 4).value if r else None
        if isinstance(v, (int, float)) and not isinstance(v, bool):
            out["top_n"] = int(v)
    return out


# ----------------------------------------------------------------------------- model file
def model_template(state, upload_dir: Path) -> Path:
    """A full model the analyst uploaded as a template > PPA_MODEL_TEMPLATE setting > the repo copy."""
    for f in state.files:
        if f.role == "template" and f.kind == "excel" and (upload_dir / f.name).exists():
            try:
                wb = load_workbook(upload_dir / f.name, read_only=True)
                ok = SHEET in wb.sheetnames
                wb.close()
            except Exception:
                ok = False
            if ok:
                return upload_dir / f.name
    s = config.setting("PPA_MODEL_TEMPLATE")
    if s:
        for p in (Path(s), config.ROOT / s, config.LOCAL_DIR / s, config.DATA_DIR / "templates" / s):
            if p.exists():
                return p
    return MODEL_TEMPLATE


def build_workbook(state, upload_dir: Path, de_output: Path | None, *,
                   include_attrition: bool = True, previous: Path | None = None):
    """Data Entry's sheets and Attrition on the template, in memory.

    No calculation settings, no save, and no stored formula results. `export_model` saves this;
    `ppa.excel.model.assemble` adds every other agent's cells first.
    """
    cr = ((state.intangibles or {}).get("customer_relationships") or {}) if include_attrition else {}
    wbin = cr.get("workbook_inputs") or {}
    rep: dict = {"template": None, "notes": [], "fsa_copied": {}, "attrition": None, "copied_cells": []}
    tpl = model_template(state, upload_dir)
    rep["template"] = tpl.name
    wb = load_workbook(tpl)

    # 1-3. Data Entry's sheets
    if de_output and de_output.exists():
        from ppa.excel.writer import _resolve_template
        de_wb = load_workbook(de_output)
        base_path = _resolve_template(state, upload_dir)
        base_wb = load_workbook(base_path) if base_path else None
        if MASTER in de_wb.sheetnames:
            copy_sheet_whole(de_wb[MASTER], wb, MASTER)
        gt_own = set(base_wb.sheetnames) if base_wb is not None else set(FSA_COPY)
        for sheet in de_wb.worksheets:
            # every sheet Data Entry added to GT's template: the client's files (C1, C2, ...), Client Files and
            # Link Check, so Master Data's links to them hold in the model
            if sheet.title != MASTER and sheet.title not in gt_own:
                if sheet.title in wb.sheetnames:
                    raise ValueError(f"Source sheet name conflicts with the model template: {sheet.title}")
                copy_sheet_whole(sheet, wb, sheet.title)
        for name in FSA_COPY:
            if name not in de_wb.sheetnames or name not in wb.sheetnames:
                rep["notes"].append(f"{name}: not in Data Entry's workbook or the model template.")
                continue
            if base_wb is None or name not in base_wb.sheetnames:
                rep["notes"].append(f"{name}: Data Entry did not use GT's FSA template, so its figures were "
                                    f"not copied into the model.")
                continue
            n, why = copy_changed_cells(de_wb[name], base_wb[name], wb[name], rep["copied_cells"])
            rep["fsa_copied"][name] = n
            if why:
                rep["notes"].append(why)
    else:
        rep["notes"].append("No Data Entry workbook yet: FSA sheets in the model are blank.")
        from ppa.excel.writer import blank_master          # the sheet stays in view while data entry runs
        blank_master(wb, state)
    if previous is not None and previous.exists():
        old = load_workbook(previous, data_only=False)
        for sheet in old.worksheets:
            if sheet.title.startswith("FS_v1 ") and sheet.title not in wb.sheetnames:
                copy_sheet_whole(sheet, wb, sheet.title)
        old.close()

    # 4. Attrition and Inputs_v2
    customers, left_out = apply_exclusions(wbin.get("customers") or [], cr.get("exclusions"))
    rep["excluded_customers"] = left_out
    years = [int(y) for y in wbin.get("years") or []]
    if customers and len(years) >= 2:
        n = size_for(len(customers))
        rule = wbin.get("lost_rule") or lost_rule()
        lay = resize_attrition(wb, n, len(years), rule, wbin.get("top_n"))
        written = fill_attrition(wb, lay, customers, years[0], years, rep["copied_cells"])
        try:                               # the client's customer file as a tab, Attrition's figures linked to it
            from ppa.excel.customer_tabs import link_customers
            rep["customer_tabs"] = link_customers(wb, state, upload_dir, customers, lay, years, SHEET, FIRST)
        except Exception as exc:           # the figures stay typed; the model is still written
            rep["notes"].append(f"Customer file not linked ({type(exc).__name__}: {exc}).")
        rep["attrition"] = {"rows": n, "years": len(years), "values_written": written, "rule": rule}
        if rule == "gt_top_n":
            rep["copied_cells"].append((SHEET, f"D{lay.total + TOP_N_ROW}"))
        sga = wbin.get("sga_share")
        if sga is not None:
            cell = wb[SGA_CELL[0]][SGA_CELL[1]]
            if not _is_formula(cell) and cell.value is None:
                cell.value = float(sga)
                rep["copied_cells"].append(SGA_CELL)
    else:
        rep["notes"].append("Attrition left as in the template (fewer than two years of customer data).")

    pending = sum(1 for m in cr.get("merge_map") or [] if m.get("status") == "suggested")
    if pending:
        rep["notes"].append(f"{pending} suggested merge(s) not yet confirmed: those names are still separate "
                            f"customers in Attrition, so a renamed customer counts as lost and new.")
    rep["pending_merges"] = pending

    return wb, rep


def export_model(state, upload_dir: Path, out_path: Path, de_output: Path | None, *,
                 include_attrition: bool = True, before_save=None, previous: Path | None = None) -> dict:
    """Write the full model file. Returns a report dict (written cells, copies, notes).

    `before_save(wb, rep)`, when given, runs after Data Entry's sheets and Attrition are in place and
    before the calculation settings and the save.
    """
    wb, rep = build_workbook(state, upload_dir, de_output, include_attrition=include_attrition,
                             previous=previous)
    if before_save is not None:
        before_save(wb, rep)

    # circular tax amortisation blocks need iteration
    wb.calculation.iterate = True
    wb.calculation.iterateCount = 100
    wb.calculation.iterateDelta = 0.0001
    wb.calculation.fullCalcOnLoad = True
    out_path.parent.mkdir(parents=True, exist_ok=True)
    wb.save(out_path)
    try:
        from ppa.excel import calc
        sheets = [name for name in (SHEET, MASTER, *FSA_COPY) if name in wb.sheetnames]
        st = calc.cache_values(out_path, wb, sheets=sheets)
        rep["notes"].append(f"Stored results for {st['cached'] + st['errors']} formula cell(s); "
                            f"{st['skipped']} left for Excel.")
    except Exception as exc:
        rep["notes"].append(f"Could not store formula results ({type(exc).__name__}); Excel computes them on open.")
    return rep


# ----------------------------------------------------------------------------- recalculated checks
UPSTREAM_SHEETS = {"DCF", "Contributory Assets", "CC", "Inputs", "Inputs_v2", "Workforce", "Brand", "FSA-PL",
                   "FSA -BS", "WACC_US", "WACC", "Order book details", "Appendix 2", "CIQ", "Rf_US", "ERP",
                   "Size Premium", "CRP", "IRP", "Consideration", "Earnout"}
_REF = re.compile(r"(?:(?:'((?:[^']|'')+)'|([A-Za-z_][\w\.]*))!)?\$?([A-Z]{1,3})\$?(\d+)(?::\$?([A-Z]{1,3})\$?(\d+))?")


def _refs(formula: str, sheet: str):
    from openpyxl.utils import column_index_from_string as ci
    f = re.sub(r'"(?:[^"]|"")*"', '""', formula)
    for m in _REF.finditer(f):
        sh = (m.group(1) or "").replace("''", "'") or m.group(2) or sheet
        c1, r1 = ci(m.group(3)), int(m.group(4))
        c2, r2 = (ci(m.group(5)), int(m.group(6))) if m.group(5) else (c1, r1)
        if (r2 - r1 + 1) * (c2 - c1 + 1) > 2000:
            continue
        for r in range(min(r1, r2), max(r1, r2) + 1):
            for c in range(min(c1, c2), max(c1, c2) + 1):
                yield sh, r, c


ERRORS = ("#DIV/0!", "#REF!", "#NAME?", "#VALUE!", "#N/A", "#NUM!", "#NULL!")


def pending_upstream(formula_wb, values: dict[str, dict[tuple[int, int], Any]], sheet: str = "CR",
                     ours: tuple[str, ...] = (SHEET,), target: str | None = None) -> dict:
    """Classify every error cell on `sheet`: 'pending' when the error traces back to a blank input cell, through
    precedents that are errors or formulas evaluating to zero or blank (a #DIV/0! from a denominator that is
    0 because the DCF is not filled yet); 'broken' otherwise (#REF!, #NAME?, or an error with no blank input
    behind it). A blank input on `sheet` itself or on one of `ours` (the sheets this agent fills) does not
    count: that is a gap of ours, not an upstream input still to come.

    When `target` is a cell on `sheet`, the pending list is the blank input cells that feed it (None or
    empty text). A template zero is filled. Sheets in `ours` are still ignored."""
    if target:
        from ppa.excel.links import unfilled_upstream
        pending = unfilled_upstream(formula_wb, values, sheet, target, ours=ours)
        return {"pending": pending, "broken": [], "pass": not pending}
    memo: dict[tuple, bool | None] = {}
    zmemo: dict[tuple, bool | None] = {}

    def val(sh, r, c):
        return values.get(sh, {}).get((r, c))

    def formula(sh, r, c):
        if sh not in formula_wb.sheetnames:
            return None
        cell = formula_wb[sh]._cells.get((r, c))
        f = cell.value if cell is not None else None
        return f if isinstance(f, str) and f.startswith("=") else None

    def blank(v) -> bool:
        return v is None or v == 0 or v == ""

    def blank_input(sh, r, c) -> bool:
        return sh in formula_wb.sheetnames and sh not in ours and sh != sheet and formula(sh, r, c) is None \
            and blank(val(sh, r, c))

    def zero_traced(sh, r, c, depth=0) -> bool:
        """A formula that evaluates to 0 or blank because a blank input lies behind it."""
        key = (sh, r, c)
        if key in zmemo:
            return bool(zmemo[key])
        zmemo[key] = None
        f = formula(sh, r, c)
        res = False
        if f is not None and blank(val(sh, r, c)) and depth <= 60:
            for psh, pr, pc in _refs(f, sh):
                if blank_input(psh, pr, pc) or (formula(psh, pr, pc) is not None and blank(val(psh, pr, pc))
                                                and zero_traced(psh, pr, pc, depth + 1)):
                    res = True
                    break
        zmemo[key] = res
        return res

    def explained(sh, r, c, depth=0) -> bool:
        key = (sh, r, c)
        if key in memo:
            # None = still being traced: a path back into the circular tax amortisation block adds nothing,
            # its error comes from the other precedents of the cell being traced
            return True if memo[key] is None else memo[key]
        memo[key] = None
        v = val(sh, r, c)
        f = formula(sh, r, c)
        if (isinstance(v, str) and v in ("#REF!", "#NAME?")) or f is None or depth > 60:
            memo[key] = False
            return False
        ok_err, blank_in = [], False
        for psh, pr, pc in _refs(f, sh):
            pv = val(psh, pr, pc)
            if isinstance(pv, str) and pv in ERRORS:
                ok_err.append(explained(psh, pr, pc, depth + 1))
            elif blank_input(psh, pr, pc) or (formula(psh, pr, pc) is not None and blank(pv)
                                              and zero_traced(psh, pr, pc, depth + 1)):
                blank_in = True
        res = all(ok_err) if ok_err else blank_in
        memo[key] = res
        return res

    pending, broken = [], []
    for (r, c), v in values.get(sheet, {}).items():
        if isinstance(v, str) and v in ERRORS:
            (pending if explained(sheet, r, c) else broken).append(f"{L(c)}{r}")
    return {"pending": pending, "broken": broken, "pass": not broken}


def workbook_rates(values: dict, n: int, m: int) -> dict:
    """The Attrition summary as recalculated: same keys as python_stats where they overlap."""
    lay = Layout(n, m)
    v = values.get(SHEET, {})
    t = lay.total

    def at(r, c):
        return v.get((r, c))
    return {
        "attrition_pct": [at(t + 6, lay.raw(k)) for k in range(1, m)],
        "attrition_avg": at(t + 7, 4), "attrition_rounded": at(t + 8, 4), "attrition_used": at(t + 9, 4),
        "new_share": [at(t + 12, lay.raw(k)) for k in range(1, m)], "new_share_rounded": at(t + 14, 4),
        "existing_growth": [at(t + 17, lay.raw(k)) for k in range(1, m)], "existing_growth_avg": at(t + 18, 4),
        "lost": [at(t + 5, lay.raw(k)) for k in range(1, m)], "new": [at(t + 11, lay.raw(k)) for k in range(1, m)],
        "existing": [at(t + 16, lay.raw(k)) for k in range(m)],
    }


def compare_rates(wbr: dict, stats: dict, years: list[int], tol: float = 1e-9) -> list[str]:
    """Differences between the recalculated workbook and python_stats (empty = agree)."""
    out = []
    pairs = [("attrition_avg", wbr["attrition_avg"], stats["attrition_avg"]),
             ("attrition_rounded", wbr["attrition_rounded"], stats["attrition_rounded"]),
             ("attrition_used", wbr["attrition_used"], stats["attrition_used"]),
             ("new_share_rounded", wbr["new_share_rounded"], stats["new_share_rounded"]),
             ("existing_growth_avg", wbr["existing_growth_avg"], stats["existing_growth_avg"])]
    for i, y in enumerate(years[1:]):
        pairs += [(f"attrition_pct {y}", wbr["attrition_pct"][i], stats["attrition_pct"][y]),
                  (f"new_share {y}", wbr["new_share"][i], stats["new_share"][y]),
                  (f"existing_growth {y}", wbr["existing_growth"][i], stats["existing_growth"][y]),
                  (f"lost {y}", wbr["lost"][i], stats["lost"][y]), (f"new {y}", wbr["new"][i], stats["new"][y])]
    for name, a, b in pairs:
        if not isinstance(a, (int, float)) or not math.isfinite(a) or abs(a - b) > tol * max(1.0, abs(b)):
            out.append(f"{name}: workbook {a!r} vs check {b!r}")
    return out


def verify_model(path: Path, cr_state: dict, values: dict | None = None) -> dict:
    """Recalculate in Excel (unless `values` are given) and run the workbook checks: no #REF!/#NAME?
    anywhere, no error on Attrition, Python rates equal the workbook's, CR errors only pending upstream."""
    from ppa.excel import recalc
    if values is None:
        values = recalc.recalc_xlwings(path)
    bad = [f"{sh}!{L(c)}{r} {v}" for sh, d in values.items() for (r, c), v in d.items()
           if isinstance(v, str) and v in ("#REF!", "#NAME?")]
    att_err = [f"{L(c)}{r} {v}" for (r, c), v in values.get(SHEET, {}).items()
               if isinstance(v, str) and v in ERRORS]
    wbin = cr_state.get("workbook_inputs") or {}
    years = [int(y) for y in wbin.get("years") or []]
    diffs: list[str] = []
    if len(years) >= 2:
        kept, _ = apply_exclusions(wbin.get("customers") or [], cr_state.get("exclusions"))
        n = size_for(len(kept))
        ov = (cr_state.get("overrides") or {}).get(cells.cell("cr.attrition_override"))
        stats = python_stats(kept, years, float((cr_state.get("overrides") or {}).get(cells.cell("cr.lost_threshold")) or 0),
                             wbin.get("lost_rule") or "first_drop", float(ov) if isinstance(ov, (int, float)) else None,
                             wbin.get("top_n"))
        diffs = compare_rates(workbook_rates(values, n, len(years)), stats, years)
    fwb = load_workbook(path)
    pend = pending_upstream(fwb, values, "CR")
    return {"ref_or_name_errors": bad[:50], "attrition_errors": att_err[:50], "rate_differences": diffs,
            "cr_pending": len(pend["pending"]), "cr_broken": pend["broken"][:50],
            "pass": not bad and not att_err and not diffs and pend["pass"]}


def save_json(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=1, default=str), encoding="utf-8")
