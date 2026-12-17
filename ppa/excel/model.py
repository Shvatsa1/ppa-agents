"""One model workbook for a deal: template, Data Entry, attrition, then every agent's cells.

Agents do not open the workbook. `model_writes` turns state into cells; this module applies them.
"""
from __future__ import annotations

import hashlib
import importlib
import json
import pickle
import threading
from collections import OrderedDict
from datetime import date, datetime

from openpyxl import load_workbook

from ppa.agents.registry import all_agents
from ppa.excel import attrition_cr, links, look
from ppa.excel.contributions import CellWrite, apply, excel_serial, pending_inputs
from ppa.state import store
from ppa.state.models import DealState
from ppa.excel import cells


def _parse_date(text: str) -> date | None:
    text = (text or "").strip()
    if not text:
        return None
    try:
        return datetime.strptime(text[:10], "%Y-%m-%d").date()
    except ValueError:
        return None


def next_fiscal_year_end(valuation: date, mmdd: str) -> date | None:
    """The first fiscal year-end strictly after the valuation date. `mmdd` is MM-DD. No default."""
    try:
        month, day = (int(p) for p in mmdd.split("-"))
        candidate = date(valuation.year, month, day)
    except (ValueError, AttributeError):
        return None
    if candidate <= valuation:
        try:
            candidate = date(valuation.year + 1, month, day)
        except ValueError:
            return None
    return candidate


def header_writes(state: DealState) -> list[CellWrite]:
    """The deal header cells (template_cells.yaml deal.*). Empty fields are left blank so they stay on the pending list."""
    deal = state.deal
    writes: list[CellWrite] = []
    if deal.acquirer:
        writes.append(CellWrite(*cells.ref("deal.acquirer"), deal.acquirer, agent="deal", state_path="deal.acquirer"))
    if deal.target:
        writes.append(CellWrite(*cells.ref("deal.target"), deal.target, agent="deal", state_path="deal.target"))
    from ppa.state.dates import effective_valuation_date
    date_text, provisional = effective_valuation_date(state)
    valuation = _parse_date(date_text or "")
    if valuation is not None:
        fmt = '"Not given: using "dd-mmm-yyyy' if provisional else "dd-mmm-yyyy"
        writes.append(CellWrite(
            *cells.ref("deal.valuation_date"), excel_serial(valuation), number_format=fmt,
            agent="deal", state_path="deal.valuation_date"))
    if valuation is not None:
        nxt = next_fiscal_year_end(valuation, deal.fiscal_year_end or "03-31")
        if nxt is not None:
            writes.append(CellWrite(
                *cells.ref("deal.next_year_end"), excel_serial(nxt), number_format="dd-mmm-yyyy",
                agent="deal", state_path="deal.fiscal_year_end"))
    return writes


def agent_writes(state: DealState, only: str | None = None) -> list[CellWrite]:
    """`workbook.model_writes` of every agent that has one, in registry order. Missing module = nothing."""
    out: list[CellWrite] = []
    for agent in all_agents():
        if only and agent.name != only:
            continue
        try:
            mod = importlib.import_module(f"ppa.agents.{agent.name}.workbook")
        except ModuleNotFoundError:
            continue
        out.extend(mod.model_writes(state) or [])
    return out


def _awaiting_attrition(state: DealState) -> bool:
    """No customer history read yet: the Attrition sheet is left as the template has it."""
    cr = (state.intangibles or {}).get("customer_relationships") or {}
    return not cr.get("customers")


def _cell_record(sheet: str, cell: str, value, agent: str, state_path: str = "") -> dict:
    return {"sheet": sheet, "cell": cell, "value": value, "agent": agent,
            "state_path": state_path, "sources": []}


def _contribute(state: DealState, wb, rep: dict, template_path) -> None:
    """Header cells and every agent's writes. The written rows and the pending list stay on `rep`."""
    with _holding:
        template_wb = template_workbook(template_path)
        report = apply(wb, header_writes(state) + agent_writes(state), template_wb)
        written_keys = {(r["sheet"], r["cell"]) for r in report.written}
        inputs = list(report.written)
        for sheet, cell in rep.get("copied_cells") or []:
            if (sheet, cell) in written_keys:
                continue
            agent = "customer_relationships" if sheet == "Attrition" else "data_entry"
            if (sheet, cell) == cells.ref("cr.base_year"):
                agent, path = "customer_relationships", "intangibles.customer_relationships.base_year"
            elif (sheet, cell) == cells.ref("cr.sga_not_required"):
                agent, path = "customer_relationships", "intangibles.customer_relationships.sga_share"
            else:
                path = ""
            inputs.append(_cell_record(sheet, cell, wb[sheet][cell].value, agent, path))
            written_keys.add((sheet, cell))
        pending = pending_inputs(template_wb, written_keys)
    rep["inputs"] = inputs
    rep["pending"] = pending
    rep["cells_by_agent"] = {}
    for row in inputs:
        rep["cells_by_agent"][row["agent"]] = rep["cells_by_agent"].get(row["agent"], 0) + 1
    rep["pending_count"] = len(pending)
    rep["refused_not_owned"] = report.refused_not_owned
    rep["refused_formula"] = report.refused_formula
    rep["skipped_status"] = report.skipped_status


def _calculation_settings(wb) -> None:
    wb.calculation.iterate = True
    wb.calculation.iterateCount = 100
    wb.calculation.iterateDelta = 0.0001
    wb.calculation.fullCalcOnLoad = True


_held: "OrderedDict[str, bytes]" = OrderedDict()           # workbooks ready for the agents' cells, newest last
_templates: dict[tuple, object] = {}
_holding = threading.RLock()


def _stamp(path) -> tuple:
    return (str(path), path.stat().st_mtime_ns) if path is not None and path.exists() else (str(path), 0)


def template_workbook(path):
    """GT's template as it is on disk, opened once. For reading only: hold `_holding` while using it."""
    key = _stamp(path)
    if key not in _templates:
        _templates.clear()
        _templates[key] = load_workbook(path)
    return _templates[key]


def _ready_for_agents(state: DealState, upload_dir, de_out, include_attrition: bool):
    """The template with the statements and the customer rows in place. Opened and copied in once; every later use
    is a copy from memory, until the statements, the customers or the template change."""
    cr = (state.intangibles or {}).get("customer_relationships") or {}
    template = attrition_cr.model_template(state, upload_dir)
    key = hashlib.sha256(json.dumps(
        [_stamp(template), _stamp(de_out), include_attrition, attrition_cr.lost_rule(), attrition_cr.top_n_setting(),
         [(f.name, f.role) for f in state.files],
         [cr.get("workbook_inputs"), cr.get("merge_map"), cr.get("exclusions")] if include_attrition else None],
        default=str).encode()).hexdigest()
    with _holding:
        if key not in _held:
            _held[key] = pickle.dumps(attrition_cr.build_workbook(
                state, upload_dir, de_out, include_attrition=include_attrition), pickle.HIGHEST_PROTOCOL)
            while len(_held) > 3:
                _held.popitem(last=False)
        _held.move_to_end(key)
        data = _held[key]
    return pickle.loads(data)


def assemble(state: DealState, upload_dir, *, include_attrition: bool | None = None):
    """Build the model in memory. Does not save and does not store formula results.

    Specs 04 and 07 read this workbook back. `write_model` is what saves it.
    """
    from pathlib import Path
    if include_attrition is None:
        include_attrition = not _awaiting_attrition(state)
    upload_dir = Path(upload_dir)
    de_out = store.deal_dir(state.deal.id) / state.output_workbook if state.output_workbook else None
    wb, rep = _ready_for_agents(state, upload_dir, de_out, include_attrition)
    _contribute(state, wb, rep, attrition_cr.model_template(state, upload_dir))
    _calculation_settings(wb)
    look.dress(wb)
    links.read_wacc_us(wb)
    wb.assemble_report = rep
    return wb


def write_model(state: DealState, ctx, *, include_attrition: bool | None = None) -> dict:
    """Save `<run>/model.xlsx`, `model_inputs.json` and `pending_inputs.json`. Return the model report."""
    wb = assemble(state, ctx.upload_dir, include_attrition=include_attrition)
    out = ctx.outputs.path("model.xlsx")
    out.parent.mkdir(parents=True, exist_ok=True)
    wb.save(out)
    report = dict(getattr(wb, "assemble_report", None) or {})
    try:
        from ppa.excel import calc
        sheets = [name for name in (attrition_cr.SHEET, attrition_cr.MASTER, *attrition_cr.FSA_COPY)
                  if name in wb.sheetnames]
        st = calc.cache_values(out, wb, sheets=sheets)
        report.setdefault("notes", []).append(
            f"Stored results for {st['cached'] + st['errors']} formula cell(s); {st['skipped']} left for Excel.")
    except Exception as exc:
        report.setdefault("notes", []).append(
            f"Could not store formula results ({type(exc).__name__}); Excel computes them on open.")
    folder = out.parent
    inputs = report.pop("inputs", None) or []
    pending = report.pop("pending", None) or []
    (folder / "model_inputs.json").write_text(
        json.dumps({"cells": inputs}, indent=2, default=str), encoding="utf-8")
    (folder / "pending_inputs.json").write_text(
        json.dumps({"cells": pending}, indent=2, default=str), encoding="utf-8")
    report.pop("copied_cells", None)
    report["path"] = f"{ctx.run_ts}/model.xlsx"
    report["inputs_path"] = f"{ctx.run_ts}/model_inputs.json"
    report["pending_path"] = f"{ctx.run_ts}/pending_inputs.json"
    return report


def latest_model_inputs(deal_id: str):
    files = [p for p in store.deal_dir(deal_id).glob("*/model_inputs.json") if p.is_file()]
    if not files:
        return None
    return max(files, key=lambda p: p.stat().st_mtime)


def newest_model_file(deal_id: str):
    files = [p for p in store.deal_dir(deal_id).glob("*/model.xlsx") if p.is_file()]
    if not files:
        return None
    return max(files, key=lambda p: p.stat().st_mtime)
