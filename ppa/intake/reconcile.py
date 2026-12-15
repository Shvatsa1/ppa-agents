"""Reconciliation checks (deterministic, tolerances from config/checks.yaml).

1. source_arithmetic  — each "Total ..." row in a client table equals the lines above it (in the
                        client's own units and signs). Catches typos in the client's file.
2. subtotal_vs_source — FSA subtotals rebuilt from our mapped inputs equal the client's own
                        total rows for standard totals (PBT, PAT, total assets ...). Catches
                        dropped, double-counted or mis-mapped lines.
3. bs_balances        — total assets = total equity + liabilities, every period.
4. period_continuity  — no gaps in actual years; projections start after the last actual year.
"""
from __future__ import annotations

import re
from functools import lru_cache

from ppa import config
from ppa.intake import fsa
from ppa.intake.tables import SourceTable
from ppa.state.models import CheckResult

TOTAL_LABEL = re.compile(r"^\s*(total|sub[\s-]?total)\b", re.I)
RESULT_LABEL = re.compile(r"^\s*(profit|loss|net profit|ebitda|ebit|pbt|pat|earnings|gross profit|operating profit)\b", re.I)


@lru_cache(maxsize=1)
def settings() -> dict:
    return config.load_yaml("checks")


def close(a: float, b: float, scale_abs: float | None = None) -> bool:
    s = settings()
    tol = max(scale_abs if scale_abs is not None else float(s.get("tolerance_abs", 0.05)),
              float(s.get("tolerance_pct", 0.001)) * max(abs(a), abs(b)))
    return abs(a - b) <= tol


def fmt(x: float | None) -> str:
    return "—" if x is None else f"{x:,.2f}"


def source_arithmetic(table: SourceTable, abs_tol: float) -> list[CheckResult]:
    """Check each 'Total …' row against the line rows since the previous total/heading change."""
    out: list[CheckResult] = []
    block: list = []
    wide: list = []               # since the previous total, across sub-headings ("(e) Financial assets")
    last_heading = None
    totals: list = []             # earlier total rows: a grand total adds them (Total equity + liabilities)
    result = None                 # the last profit line: "Total comprehensive income" adds it to the lines since
    for row in table.rows:
        if row.heading != last_heading:
            block, last_heading = [], row.heading
        if RESULT_LABEL.match(row.label):
            block, wide = [], []  # profit lines are results, not addends; start a fresh block
            result = row
            continue
        if TOTAL_LABEL.match(row.label):
            if len(block) >= 2 or len(wide) >= 2:
                if len(block) < 2:
                    block = wide
                for period, total in row.values.items():
                    parts = [r.values.get(period) for r in block]
                    if any(p is None for p in parts):
                        continue
                    s = sum(parts)
                    ok = close(total, s, abs_tol)
                    if not ok and wide is not block:
                        wparts = [r.values.get(period) for r in wide]
                        if len(wide) >= 2 and None not in wparts and close(total, sum(wparts), abs_tol):
                            continue      # adds up once sub-headings are ignored
                    if not ok and _adds_with_earlier_totals(totals, wide, period, total, abs_tol):
                        continue          # a grand total: the totals just before it, plus the lines since
                    if not ok and _adds_with_result(result, wide, period, total, abs_tol):
                        continue          # the profit line printed higher up, plus the lines since
                    if not ok:
                        out.append(CheckResult(
                            id=f"src:{row.key}:{period}", name="Client total adds up",
                            period=period, status="fail", expected=s, actual=total, diff=total - s,
                            message=(f"In {table.where}, '{row.label}' for {period} is {fmt(total)} but the "
                                     f"{len(block)} lines above it sum to {fmt(s)} (difference {fmt(total - s)}, "
                                     f"source units).")))
                if not any(c.id.startswith(f"src:{row.key}:") for c in out):
                    out.append(CheckResult(id=f"src:{row.key}", name="Client total adds up", status="pass",
                                           message=f"'{row.label}' in {table.where} equals the lines above it."))
            block, wide = [], []
            totals.append(row)
            continue
        k = _inner_subtotal_span(row, block, abs_tol)
        if k:                     # e.g. "Shareholders' funds" = the 2 lines above it: keep it, drop its parts
            del block[-k:]
        kw = _inner_subtotal_span(row, wide, abs_tol)
        if kw:
            del wide[-kw:]
        block.append(row)
        wide.append(row)
    return out


def _adds_with_result(result, lines: list, period: str, total: float, abs_tol: float) -> bool:
    """'Total comprehensive income' = 'Profit for the year' + the lines since it, or + the sub-total of those
    lines printed just above ('Other comprehensive income, net of tax')."""
    profit = result.values.get(period) if result is not None else None
    since = [r.values.get(period) for r in lines]
    if profit is None or not since or None in since:
        return False
    return close(total, profit + sum(since), abs_tol) or close(total, profit + since[-1], abs_tol)


def _adds_with_earlier_totals(totals: list, lines: list, period: str, total: float, abs_tol: float) -> bool:
    """'Total equity and liabilities' = 'Total equity' + the liability lines since; 'Total assets' = the two
    totals before it. The k most recent earlier totals plus the lines since the last one, k = 1, 2, ..."""
    base = [r.values.get(period) for r in lines]
    if None in base:
        return False
    for k in range(1, len(totals) + 1):
        prior = [r.values.get(period) for r in totals[-k:]]
        if None in prior:
            return False
        if close(total, sum(prior) + sum(base), abs_tol):
            return True
    return False


def _inner_subtotal_span(row, block: list, abs_tol: float) -> int:
    """If `row` equals the sum of the last k (>= 2) rows of `block` in every period, return k.
    Catches subtotals whose label does not start with 'Total' (e.g. "Shareholders' funds")."""
    periods = [p for p, v in row.values.items() if v is not None]
    if len(periods) < 2 or len(block) < 2:
        return 0
    for k in range(2, len(block) + 1):
        tail = block[-k:]
        if all(all(r.values.get(p) is not None for r in tail)
               and close(row.values[p], sum(r.values[p] for r in tail), abs_tol) for p in periods):
            if any(row.values[p] for p in periods):
                return k
    return 0


def subtotal_checks(values: dict[str, dict[str, float]], source_totals: dict[str, dict[str, tuple[float, str]]],
                    periods: list[str]) -> list[CheckResult]:
    """values: fsa input id -> period -> value (base unit). source_totals: subtotal id -> period -> (value, where)."""
    out: list[CheckResult] = []
    comparable = set(settings().get("comparable_subtotals", []))
    labels = fsa.by_id()
    for period in periods:
        inputs = {k: v[period] for k, v in values.items() if period in v}
        if not inputs:
            continue
        computed = fsa.compute_subtotals(inputs)
        for sid, per in source_totals.items():
            if sid not in comparable or period not in per:
                continue
            src_val, where = per[period]
            mine = computed.get(sid, 0.0)
            ok = close(mine, src_val)
            out.append(CheckResult(
                id=f"sub:{sid}:{period}", name=f"{labels[sid].label} matches client", period=period,
                statement=labels[sid].statement, status="pass" if ok else "fail", expected=src_val, actual=mine,
                diff=mine - src_val,
                message=(f"{labels[sid].label} rebuilt from mapped lines = {fmt(mine)}; client's own figure "
                         f"({where}) = {fmt(src_val)}." + ("" if ok else f" Difference {fmt(mine - src_val)}: "
                                                            "a line may be unmapped, double-counted or mis-signed."))))
        has_bs = any(labels[k].statement == "bs" for k in inputs if k in labels)
        if has_bs:
            ta, tel = computed.get("total_assets", 0.0), computed.get("total_equity_and_liabilities", 0.0)
            ok = close(ta, tel)
            out.append(CheckResult(
                id=f"bal:{period}", name="Balance sheet balances", statement="bs", period=period,
                status="pass" if ok else "fail", expected=tel, actual=ta, diff=ta - tel,
                message=(f"Total assets {fmt(ta)} vs equity + liabilities {fmt(tel)}"
                         + ("." if ok else f" — out by {fmt(ta - tel)}."))))
    return out


def period_checks(actual: list[str], estimate: list[str]) -> list[CheckResult]:
    out: list[CheckResult] = []
    years_a = sorted(int(p[2:4]) for p in actual)
    gaps = [y for y in range(years_a[0], years_a[-1] + 1) if y not in years_a] if years_a else []
    if gaps:
        out.append(CheckResult(id="per:gap", name="No gaps in actual years", status="fail",
                               message=f"Missing actual year(s): {', '.join(f'FY{y:02d}' for y in gaps)}."))
    elif years_a:
        out.append(CheckResult(id="per:gap", name="No gaps in actual years", status="pass",
                               message=f"Actuals FY{years_a[0]:02d}–FY{years_a[-1]:02d} are continuous."))
    years_e = sorted(int(p[2:4]) for p in estimate)
    if years_a and years_e:
        if years_e[0] != years_a[-1] + 1:
            out.append(CheckResult(id="per:join", name="Projections follow actuals", status="warn",
                                   message=f"Last actual FY{years_a[-1]:02d}, first projection FY{years_e[0]:02d}."))
        else:
            out.append(CheckResult(id="per:join", name="Projections follow actuals", status="pass",
                                   message=f"Projections start FY{years_e[0]:02d}, right after the last actual year."))
    return out
