"""Per-agent result panels: what each valuation agent produced, read from its section of the deal state.

Every builder returns the same shape, so one template renders them all:
    {"figures": [{"label", "value", "unit", "tip", "status", "confidence"}],
     "table": {"cols": [...], "rows": [[...]], "more": int} | None,
     "checks": [{"status", "message"}]}
Builders only read state; nothing here computes a valuation figure. Agents whose section is empty (not run
yet, or blocked) return None and the panel shows the agent's status instead.
"""
from __future__ import annotations

from functools import lru_cache
from typing import Any

from ppa.agents.customer_relationships.coverage import revenue_coverage
from ppa.intake import units

TABLE_ROWS = 25


@lru_cache(maxsize=1)
def _template_labels() -> dict[tuple[str, int], str]:
    """GT's own row labels (column B) on the model template's result sheets, so a read-back cell is shown
    under GT's name for it ("Weighted Average Cost of Capital"), not a cell reference."""
    from openpyxl import load_workbook
    from ppa.config import ROOT
    path = ROOT / "templates" / "GT_PPA_Model_Template.xlsx"
    out: dict[tuple[str, int], str] = {}
    if not path.exists():
        return out
    wb = load_workbook(path, read_only=True)
    try:
        for sheet in ("WACC_US", "Inputs_v2", "DCF", "WARA"):
            if sheet not in wb.sheetnames:
                continue
            for r, row in enumerate(wb[sheet].iter_rows(min_col=2, max_col=2, max_row=200, values_only=True), 1):
                if isinstance(row[0], str) and row[0].strip() and not row[0].startswith("="):
                    out[(sheet, r)] = row[0].strip()
    finally:
        wb.close()
    return out


def gt_label(ref: str) -> str | None:
    """'WACC_US!C29' -> GT's label for row 29 of WACC_US, or None."""
    if "!" not in ref:
        return None
    sheet, cell = ref.split("!", 1)
    digits = "".join(ch for ch in cell if ch.isdigit())
    return _template_labels().get((sheet, int(digits))) if digits else None


def fmt(value: Any, unit: str | None = None) -> str:
    """A figure as shown: rates as percentages, money with thousands separators."""
    if value is None:
        return ""
    if isinstance(value, str):
        return value
    try:
        x = float(value)
    except (TypeError, ValueError):
        return str(value)
    if unit in ("decimal", "rate"):
        return f"{x * 100:,.2f}%"
    if unit == "%":
        return f"{x * 100:,.2f}%" if abs(x) <= 1 else f"{x:,.2f}%"
    if unit == "x" or (unit == "" and abs(x) < 10 and x != int(x)):
        return f"{x:,.3f}"
    if unit == "count":
        return f"{int(x):,}"
    return f"({abs(x):,.2f})" if x < 0 else f"{x:,.2f}"


def _val(v: Any) -> dict | None:
    """A Val as stored (dict), or a bare number, as a figure's parts."""
    if v is None:
        return None
    if isinstance(v, dict) and "value" in v:
        return v
    if isinstance(v, (int, float)):
        return {"value": v}
    return None


def _tip(v: dict) -> str:
    srcs = v.get("sources") or []
    parts = []
    if srcs:
        s = srcs[0] if isinstance(srcs[0], dict) else {}
        where = " ".join(str(x) for x in (s.get("file"), s.get("sheet"), s.get("cell")) if x)
        if s.get("page"):
            where += f" p.{s['page']}"
        if s.get("quote"):
            where += f" · {s['quote']}"
        parts.append(where.strip())
    if v.get("reasoning"):
        parts.append(str(v["reasoning"]))
    return " · ".join(p for p in parts if p)[:400]


def _fig(label: str, v: Any, unit: str | None = None, path: str | None = None) -> dict | None:
    """One figure. `path` is where the Val sits in the deal state; when given, the figure opens its
    evidence (sources, reasoning) in the drawer."""
    v = _val(v)
    if v is None or v.get("value") is None:
        return None
    u = unit if unit is not None else v.get("unit")
    shown_unit = "" if u in ("decimal", "%", "x", "", None, "count") else units.LABELS.get(u, u)
    return {"label": label, "text": fmt(v["value"], u), "unit": shown_unit, "path": path,
            "tip": _tip(v), "status": v.get("status"), "confidence": v.get("confidence")}


def _checks(raw) -> list[dict]:
    out = []
    for c in raw or []:
        if isinstance(c, dict) and c.get("status") in ("pass", "fail", "warn"):
            out.append({"status": c["status"], "message": c.get("message") or c.get("id") or ""})
    return out


def _figs(*items) -> list[dict]:
    return [f for f in items if f]


# the DCF agent's read-back keys and the GT cells they are
_DCF_CELLS = {"c61": "DCF!C61", "c62": "DCF!C62", "c63": "DCF!C63", "c70": "DCF!C70", "c74": "DCF!C74",
              "wacc": "WACC_US!C29", "wara": "WARA!F20"}


def _readback_rows(rb: dict) -> list[list]:
    """[GT label, sheet, value] for each read-back cell that has a value and a GT label. Rates are shown
    as percentages, a beta and money as numbers."""
    rows = []
    for ref, v in rb.items():
        value = v.get("value") if isinstance(v, dict) else v
        label = gt_label(ref) or ("WARA" if ref.startswith("WARA!") else None)
        if value is None or not label:
            continue
        sheet = ref.split("!", 1)[0]
        money = sheet == "DCF" and not label.upper().startswith("IRR")
        rate = not money and "beta" not in label.lower()
        rows.append([label, sheet, fmt(value, "decimal" if rate else ("x" if not money else None))])
    return rows


# ------------------------------------------------------------------ comparables
def comparables(state) -> dict | None:
    c = state.comparables or {}
    if not c.get("candidates"):
        return None
    sel = c.get("selected") or {}
    s = c.get("settings") or {}
    lev = c.get("leverage") or {}
    unl = c.get("unlevered") or {}
    rows = []
    # `status` is the final decision; `include` is only the business-similarity view before the other
    # filters (trading history, closest-peer count, the target itself)
    def included(x):
        return x.get("status") == "included"
    # only the peers used; those left out, and why, are in the workbook
    cands = sorted(filter(included, c["candidates"]), key=lambda x: -(x.get("similarity") or 0))
    for x in cands:
        sym = x.get("symbol")
        de = (lev.get(sym) or {}).get("de")
        rows.append([sym, x.get("name") or "", x.get("similarity"), fmt(unl.get(sym), "x"), fmt(de, "x"),
                     x.get("reason") or ""])
    figures = _figs(_fig("Unlevered beta", sel.get("unlevered_beta"), "x", "comparables.selected.unlevered_beta"), _fig("D/E", sel.get("de"), "x", "comparables.selected.de"))
    if s:
        figures.append({"label": "Beta settings", "unit": "",
                        "text": f"{s.get('default_window_years')} years, {c.get('index_used') or s.get('index')}, "
                                f"{s.get('beta_type')}, {s.get('selection_stat')}", "tip": "", "status": None})
    return {"figures": figures,
            "table": {"cols": ["Symbol", "Company", "Similarity", "Unlevered beta", "D/E", "Reason"],
                      "rows": rows, "more": 0},
            "checks": []}


# ------------------------------------------------------------------ cost of capital
def wacc(state) -> dict | None:
    w = state.wacc or {}
    if not w:
        return None
    crp = w.get("crp") or {}
    figures = _figs(
        _fig("Risk-free rate", w.get("rf"), path="wacc.rf"),
        _fig("Equity risk premium", w.get("erp"), path="wacc.erp"),
        _fig("Size premium", w.get("size_premium"), path="wacc.size_premium"),
        _fig("Company-specific risk premium", w.get("csrp"), path="wacc.csrp"),
        _fig("Country risk premium", crp.get("currency1") if isinstance(crp, dict) else None,
             path="wacc.crp.currency1"),
        _fig("Cost of debt add-on", w.get("kd_addon"), path="wacc.kd_addon"),
    )
    rows = _readback_rows(w.get("readback") or {})
    table = {"cols": ["", "Sheet", "Value"], "rows": rows, "more": 0} if rows else None
    return {"figures": figures, "table": table, "checks": _checks(w.get("checks"))}


# ------------------------------------------------------------------ consideration at fair value
def consideration_fv(state) -> dict | None:
    c = state.consideration_fv or {}
    tranches = c.get("tranches") or []
    total = _val(c.get("total_fair_value"))
    if not tranches and not (total and total.get("value")):
        return None
    rows = []
    for t in tranches:
        if isinstance(t, dict):
            pv = _val(t.get("fair_value") or t.get("present_value"))
            rows.append([t.get("label") or t.get("type") or "", fmt((_val(t.get("amount")) or {}).get("value")),
                         t.get("due_date") or "", fmt(pv.get("value")) if pv else ""])
    return {"figures": _figs(_fig("Consideration at fair value", c.get("total_fair_value"),
                                     path="consideration_fv.total_fair_value")),
            "table": {"cols": ["Payment", "Amount", "Due", "Fair value"], "rows": rows, "more": 0} if rows else None,
            "checks": _checks(c.get("checks"))}


# ------------------------------------------------------------------ order book
def customer_contracts(state) -> dict | None:
    c = (state.intangibles or {}).get("customer_contracts") or {}
    if not c.get("rows") and not c.get("total_stub"):
        return None
    stub = c.get("stub") or {}
    figures = _figs(_fig("Order book in the stub period", c.get("total_stub"),
                         path="intangibles.customer_contracts.total_stub"),
                    _fig("Order book after the stub period", c.get("total_beyond_stub"),
                         path="intangibles.customer_contracts.total_beyond_stub"))
    if stub.get("start"):
        figures.append({"label": "Stub period", "unit": "",
                        "text": f"{stub['start']} to {stub.get('end')}", "tip": "", "status": None})
    rows = [[r.get("customer") or "", fmt(r.get("stub_amount")), fmt(r.get("beyond_stub_amount")),
             ", ".join(r.get("flags") or [])] for r in c.get("rows") or [] if isinstance(r, dict)]
    return {"figures": figures,
            "table": {"cols": ["Customer", "In stub", "After stub", "Flags"], "rows": rows[:TABLE_ROWS],
                      "more": max(len(rows) - TABLE_ROWS, 0)} if rows else None,
            "checks": _checks(c.get("checks"))}


# ------------------------------------------------------------------ customer relationships
def customer_relationships(state) -> dict | None:
    c = (state.intangibles or {}).get("customer_relationships") or {}
    customers = c.get("customers") or []
    if not customers:
        return None
    years = [str(y) for y in c.get("years") or []]
    r = c.get("rates") or {}
    figures = _figs(_fig("Customers", len(customers), "count"),
                    _fig("Attrition, average", r.get("attrition_avg"),
                         path="intangibles.customer_relationships.rates.attrition_avg"),
                    _fig("Attrition used", r.get("attrition_used"),
                         path="intangibles.customer_relationships.rates.attrition_used"),
                    _fig("Renewal probability", r.get("renewal_probability"),
                         path="intangibles.customer_relationships.rates.renewal_probability"))
    covered = revenue_coverage(state)          # empty until the financial statements have been read too
    if covered:
        last_year = covered[-1]
        figures.append({"label": f"Revenue covered, FY{str(last_year['year'])[-2:]}",
                        "text": f"{last_year['share']:.1%}", "unit": "",
                        "status": "suggested" if last_year.get("provisional") else None,
                        "tip": ", ".join(f"FY{str(t['year'])[-2:]} {t['share']:.1%}" for t in covered)})
    last = years[-1] if years else None

    # a customer has one entry per sheet it is on, under one merged name: shown as one row
    totals: dict[str, dict[str, float]] = {}
    shown: dict[str, str] = {}
    for cu in customers:
        name = cu.get("merge_into") or cu.get("name") or ""
        shown.setdefault(name.casefold(), name)
        row = totals.setdefault(name.casefold(), dict.fromkeys(years, 0.0))
        for y in years:
            row[y] += ((cu.get("values") or {}).get(y) or {}).get("value") or 0.0
    top = sorted(totals.items(), key=lambda kv: kv[1].get(last) or 0, reverse=True)
    rows = [[shown[name]] + [fmt(v[y]) for y in years] for name, v in top]
    return {"figures": figures,
            "table": {"cols": ["Customer"] + [f"FY{y[-2:]}" for y in years], "rows": rows[:TABLE_ROWS],
                      "more": max(len(rows) - TABLE_ROWS, 0)},
            "checks": _checks(c.get("checks"))}


# ------------------------------------------------------------------ workforce
def workforce(state) -> dict | None:
    w = (state.intangibles or {}).get("workforce") or {}
    grades = w.get("grades") or {}
    if not grades and not w.get("mapping"):
        return None
    rows = []
    total_hc = 0
    for g, info in sorted(grades.items(), key=lambda kv: str(kv[0])):
        if not isinstance(info, dict):
            continue
        hc = (_val(info.get("headcount")) or {}).get("value")
        pay = (_val(info.get("total_pay")) or {}).get("value")
        name = (_val(info.get("name")) or {}).get("value") or ""
        total_hc += hc or 0
        rows.append([g, name, fmt(hc, "count"), fmt(pay)])
    figures = _figs(_fig("Employees", total_hc, "count") if rows else None)
    f = w.get("filtered") or {}
    if f.get("rows_read"):
        figures.append({"label": "Rows read", "text": fmt(f.get("rows_read"), "count"), "unit": "", "tip": "",
                        "status": None})
    return {"figures": figures,
            "table": {"cols": ["Grade", "Name", "Headcount", "Total pay"], "rows": rows, "more": 0} if rows else None,
            "checks": _checks(((state.intangibles or {}).get("contributory_assets") or {}).get("checks"))}


# ------------------------------------------------------------------ DCF
def dcf(state) -> dict | None:
    d = state.dcf or {}
    if not d:
        return None
    irr = d.get("irr")
    irr_fig = _fig("IRR", irr, "decimal", "dcf.irr")
    if irr_fig is None:
        irr_fig = {"label": "IRR", "text": "Not set", "unit": "", "path": "dcf.irr",
                   "tip": "", "status": None, "confidence": None}
    figures = [irr_fig, *_figs(_fig("Tax rate", d.get("tax_rate"), path="dcf.tax_rate"),
                    _fig("Opening tax loss", d.get("opening_tax_loss"), path="dcf.opening_tax_loss"))]
    rb = d.get("readback") or {}
    named = {k: v for k, v in (rb.items() if isinstance(rb, dict) else []) if k in _DCF_CELLS}
    rows = _readback_rows({_DCF_CELLS[k]: v for k, v in named.items()})
    return {"figures": figures,
            "table": {"cols": ["", "Sheet", "Value"], "rows": rows, "more": 0} if rows else None,
            "checks": _checks(d.get("checks"))}


BUILDERS = {
    "comparables": comparables,
    "wacc": wacc,
    "consideration_fv": consideration_fv,
    "customer_contracts": customer_contracts,
    "customer_relationships": customer_relationships,
    "contributory_assets": workforce,
    "dcf": dcf,
}


def results_view(state, board: list[dict]) -> list[dict]:
    """One panel per valuation agent, in the board's order. A builder that fails shows the agent's status
    rather than breaking the page."""
    out = []
    for a in board:
        build = BUILDERS.get(a["name"])
        if build is None:
            continue
        try:
            body = build(state)
        except Exception:      # an unexpected state shape must not break the workspace
            body = None
        out.append({"name": a["name"], "title": a["title"], "status": a["status"], "body": body})
    return out


def figure_at(state, path: str) -> tuple[dict | None, list]:
    """The Val stored at a dotted path of the deal state (dicts or models), and the open questions whose
    field path is on it. None when the path does not lead to a Val."""
    obj: Any = state
    for part in path.split("."):
        if obj is None:
            break
        obj = obj.get(part) if isinstance(obj, dict) else getattr(obj, part, None)
    if hasattr(obj, "model_dump"):
        obj = obj.model_dump(mode="json")
    v = _val(obj)
    if v is None:
        return None, []
    head = path.rsplit(".", 1)[0]
    qs = [q for q in state.questions if not q.answer and q.field_path and
          (q.field_path == path or q.field_path.startswith(path + ".") or path.startswith(q.field_path + ".")
           or q.field_path == head)]
    return v, qs
