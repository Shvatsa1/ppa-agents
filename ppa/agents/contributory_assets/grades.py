"""Grade totals and the Workforce sheet's avoided-cost total, recomputed from its formulas.

Workforce row 10 (grade 1), and the same shape on rows 11-13:

    D = Appendix2 pay / headcount
    E = D/12 * training months
    F = D/12 * recruiting months
    I = D/12 * months to full productivity * (1 - productivity)
    J = (E + F + I) * headcount
    J14 = SUM(J10:J13)

Which simplifies, when headcount is not zero, to:

    J = pay / 12 * (training + recruiting + months * (1 - productivity))

A blank or zero headcount is the template's #DIV/0!.
"""
from __future__ import annotations

from openpyxl.utils import range_boundaries

from ppa.excel import cells

GRADE_IDS = (1, 2, 3, 4)
APPENDIX_ROW = dict(zip(GRADE_IDS, cells.block_rows("appendix2.grades")))           # 5, 8, 11, 14
PARAM_KEYS = ("productivity", "months_to_full", "training_months", "recruiting_months")
_PARAM_FIRST = range_boundaries(cells.cell("ca.workforce_inputs"))[1]
PARAM_START = {g: _PARAM_FIRST + len(PARAM_KEYS) * (g - 1) for g in GRADE_IDS}       # Inputs_v2 productivity row

# Contributory Assets rows the spec asks to read back. Columns C-I are the ones with formulas.
READBACK_ROWS = tuple(cells.block_rows("ca.readback"))


def grade_cost(headcount: float | None, total_pay: float | None,
               productivity: float | None, months_to_full: float | None,
               training_months: float | None, recruiting_months: float | None) -> float | str:
    """One grade's J, or 'div0' when headcount is blank or zero (blank counts as 0 in the formula)."""
    hc = 0.0 if headcount is None else float(headcount)
    if hc == 0.0:
        return "div0"
    pay = 0.0 if total_pay is None else float(total_pay)
    prod = 0.0 if productivity is None else float(productivity)
    months = 0.0 if months_to_full is None else float(months_to_full)
    training = 0.0 if training_months is None else float(training_months)
    recruiting = 0.0 if recruiting_months is None else float(recruiting_months)
    return pay / 12.0 * (training + recruiting + months * (1.0 - prod))


def workforce_j14(grades: dict, params: dict) -> float | str:
    """J14 from the four grades. `grades[g]` is (headcount, total_pay). `params[g]` is the four factors or None."""
    total = 0.0
    for g in GRADE_IDS:
        hc, pay = grades.get(g, (None, None))
        p = params.get(g)
        prod = months = training = recruiting = None
        if p is not None:
            prod, months, training, recruiting = p
        part = grade_cost(hc, pay, prod, months, training, recruiting)
        if part == "div0":
            return "div0"
        total += part
    return total


def pay_not_falling(medians: dict[int, float | None]) -> list[str]:
    """Grades whose median pay is above the next more senior grade that has people. Not corrected here."""
    present = [(g, medians[g]) for g in GRADE_IDS if medians.get(g) is not None]
    notes = []
    for (senior, senior_pay), (junior, junior_pay) in zip(present, present[1:]):
        if junior_pay > senior_pay:
            notes.append(
                f"grade {junior} median pay {junior_pay:,.0f} is above grade {senior} median pay {senior_pay:,.0f}"
            )
    return notes


def median_pay(pays: list[float]) -> float | None:
    if not pays:
        return None
    ordered = sorted(pays)
    mid = len(ordered) // 2
    if len(ordered) % 2:
        return float(ordered[mid])
    return (ordered[mid - 1] + ordered[mid]) / 2.0


def items_from_rows(rows: list[dict], kind: str) -> list[dict]:
    groups: dict[str, list[dict]] = {}
    for row in rows:
        label = (row.get(kind) or "").strip()
        if not label:
            continue
        groups.setdefault(label, []).append(row)
    items = []
    for label, members in groups.items():
        pays: list[float] = []
        headcount = 0
        for row in members:
            n = int(row.get("group_headcount") or 1)
            pay = row.get("annual")
            headcount += n
            if pay is not None:
                pays.extend([float(pay)] * max(n, 0))
        items.append({
            "item": label,
            "kind": "band" if kind == "grade" else "designation",
            "headcount": headcount,
            "median_pay": median_pay(pays),
        })
    items.sort(key=lambda i: (-(i["median_pay"] or 0.0), i["item"].lower()))
    return items


def check_assignments(items: list[dict], assignments: dict[str, int]) -> str | None:
    """None when every item is assigned once to grade 1-4. Otherwise a short reason."""
    expected = {i["item"] for i in items}
    if set(assignments) != expected:
        missing = expected - set(assignments)
        extra = set(assignments) - expected
        return "the grade assignment does not cover each item once" + (
            f" (missing {len(missing)}, unexpected {len(extra)})" if missing or extra else "")
    if any(g not in GRADE_IDS for g in assignments.values()):
        return "a grade outside 1-4 was returned"
    return None


def grade_medians(items: list[dict], assignments: dict[str, int]) -> dict[int, float | None]:
    grouped: dict[int, list[float]] = {g: [] for g in GRADE_IDS}
    for item in items:
        g = assignments.get(item["item"])
        if g in grouped and item.get("median_pay") is not None:
            grouped[g].extend([float(item["median_pay"])] * int(item["headcount"] or 1))
    return {g: median_pay(pays) for g, pays in grouped.items()}


def aggregate(items: list[dict], assignments: dict[str, int], rows: list[dict], kind: str) -> dict[int, dict]:
    """Headcount and total annual pay per grade, in absolute deal-currency units."""
    by_label = {i["item"]: assignments.get(i["item"]) for i in items}
    out = {g: {"headcount": 0, "total_pay": 0.0, "people": []} for g in GRADE_IDS}
    for row in rows:
        label = (row.get(kind) or "").strip()
        g = by_label.get(label)
        if g not in out:
            continue
        n = int(row.get("group_headcount") or 1)
        pay = row.get("annual")
        out[g]["headcount"] += n
        if pay is not None:
            out[g]["total_pay"] += float(pay) * n
    return out


def mapping_kind(rows: list[dict]) -> str | None:
    """Bands when the grade column has 2 to 12 distinct values; otherwise designations."""
    grades = {(r.get("grade") or "").strip() for r in rows if (r.get("grade") or "").strip()}
    if 2 <= len(grades) <= 12:
        return "grade"
    designations = {(r.get("designation") or "").strip() for r in rows if (r.get("designation") or "").strip()}
    if designations:
        return "designation"
    if grades:
        return "grade"
    return None


def parse_reassignment(answer: str, items: list[str]) -> dict[str, int] | None:
    """'Director=1, Analyst=3' or a bare confirm. None when the text is neither."""
    text = (answer or "").strip()
    if text.lower() in {"confirm", "confirmed", "yes", "ok", "accept"}:
        return {}
    by_fold = {i.casefold(): i for i in items}
    found: dict[str, int] = {}
    for name, grade in re_pairs(text):
        key = by_fold.get(name.casefold())
        if key is None or grade not in GRADE_IDS:
            return None
        found[key] = grade
    return found or None


def re_pairs(text: str) -> list[tuple[str, int]]:
    import re
    return [(m.group(1).strip(), int(m.group(2)))
            for m in re.finditer(r"([^,;\n=]+?)\s*(?:=|->|:)\s*([1-4])\b", text)]


def parse_parameter_numbers(answer: str) -> list[float] | None:
    import re
    nums = re.findall(r"-?\d+(?:\.\d+)?", answer or "")
    if not nums:
        return None
    return [float(n) for n in nums]


def parameter_slots(numbers: list[float], current: dict[int, dict]) -> dict[int, dict] | None:
    """16 numbers cover the whole table (already-set cells are kept). A shorter list fills only the blanks."""
    slots = [(g, key) for g in GRADE_IDS for key in PARAM_KEYS]
    nulls = [(g, key) for g, key in slots if current.get(g, {}).get(key) is None]
    if len(numbers) == 16:
        chosen = slots
    elif nulls and len(numbers) == len(nulls):
        chosen = nulls
    else:
        return None
    out = {g: {key: (current.get(g) or {}).get(key) for key in PARAM_KEYS} for g in GRADE_IDS}
    for (g, key), value in zip(chosen, numbers):
        if (current.get(g) or {}).get(key) is not None:
            continue
        if key == "productivity" and not 0 <= value <= 1:
            return None
        if key != "productivity" and value < 0:
            return None
        out[g][key] = value
    return out
