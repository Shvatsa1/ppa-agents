"""One model workbook for a deal: template, Data Entry, attrition, then every agent's cells.

Agents do not open the workbook. `model_writes` turns state into cells; this module applies them.
"""
from __future__ import annotations

import importlib
import json
from datetime import date, datetime

from openpyxl import load_workbook

from ppa.agents.registry import all_agents
from ppa.excel import attrition_cr
from ppa.excel.contributions import CellWrite, apply, excel_serial, pending_inputs
from ppa.state import store
from ppa.state.models import DealState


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
    """Inputs_v2 C20, C21, C23, C24. Empty fields are left blank so they stay on the pending list."""
    deal = state.deal
    writes: list[CellWrite] = []
    if deal.acquirer:
        writes.append(CellWrite("Inputs_v2", "C20", deal.acquirer, agent="deal", state_path="deal.acquirer"))
    if deal.target:
        writes.append(CellWrite("Inputs_v2", "C21", deal.target, agent="deal", state_path="deal.target"))
    valuation = _parse_date(deal.valuation_date or "")
    if valuation is not None:
        writes.append(CellWrite(
            "Inputs_v2", "C23", excel_serial(valuation), number_format="dd-mmm-yyyy",
            agent="deal", state_path="deal.valuation_date"))
    if valuation is not None and deal.fiscal_year_end:
        nxt = next_fiscal_year_end(valuation, deal.fiscal_year_end)
        if nxt is not None:
            writes.append(CellWrite(
                "Inputs_v2", "C24", excel_serial(nxt), number_format="dd-mmm-yyyy",
                agent="deal", state_path="deal.fiscal_year_end"))
    return writes


def agent_writes(state: DealState) -> list[CellWrite]:
    """`workbook.model_writes` of every agent that has one, in registry order. Missing module = nothing."""
    out: list[CellWrite] = []
    for agent in all_agents():
        try:
            mod = importlib.import_module(f"ppa.agents.{agent.name}.workbook")
        except ModuleNotFoundError:
            continue
        out.extend(mod.model_writes(state) or [])
    return out


def _awaiting_attrition(state: DealState) -> bool:
    return any(q.agent == "customer_relationships" and q.blocking and not q.answer for q in state.questions)


def _cell_record(sheet: str, cell: str, value, agent: str, state_path: str = "") -> dict:
    return {"sheet": sheet, "cell": cell, "value": value, "agent": agent,
            "state_path": state_path, "sources": []}


def write_model(state: DealState, ctx, *, include_attrition: bool | None = None) -> dict:
    """Save `<run>/model.xlsx`, `model_inputs.json` and `pending_inputs.json`. Return the model report."""
    if include_attrition is None:
        include_attrition = not _awaiting_attrition(state)
    out = ctx.outputs.path("model.xlsx")
    de_out = store.deal_dir(state.deal.id) / state.output_workbook if state.output_workbook else None
    template_path = attrition_cr.model_template(state, ctx.upload_dir)
    held: dict = {}

    def before_save(wb, rep):
        template_wb = load_workbook(template_path)
        try:
            report = apply(wb, header_writes(state) + agent_writes(state), template_wb)
            written_keys = {(r["sheet"], r["cell"]) for r in report.written}
            inputs = list(report.written)
            for sheet, cell in rep.get("copied_cells") or []:
                if (sheet, cell) in written_keys:
                    continue
                agent = "customer_relationships" if sheet == "Attrition" else "data_entry"
                if sheet == "Inputs_v2" and cell == "C143":
                    agent, path = "customer_relationships", "intangibles.customer_relationships.base_year"
                elif sheet == "Inputs_v2" and cell == "C148":
                    agent, path = "customer_relationships", "intangibles.customer_relationships.sga_share"
                else:
                    path = ""
                inputs.append(_cell_record(sheet, cell, wb[sheet][cell].value, agent, path))
                written_keys.add((sheet, cell))
            pending = pending_inputs(template_wb, written_keys)
        finally:
            template_wb.close()
        held["inputs"] = inputs
        held["pending"] = pending
        rep["cells_by_agent"] = {}
        for row in inputs:
            rep["cells_by_agent"][row["agent"]] = rep["cells_by_agent"].get(row["agent"], 0) + 1
        rep["pending_count"] = len(pending)
        rep["refused_not_owned"] = report.refused_not_owned
        rep["refused_formula"] = report.refused_formula
        rep["skipped_status"] = report.skipped_status

    report = attrition_cr.export_model(
        state, ctx.upload_dir, out, de_out, include_attrition=include_attrition, before_save=before_save)
    folder = out.parent
    (folder / "model_inputs.json").write_text(
        json.dumps({"cells": held.get("inputs") or []}, indent=2, default=str), encoding="utf-8")
    (folder / "pending_inputs.json").write_text(
        json.dumps({"cells": held.get("pending") or []}, indent=2, default=str), encoding="utf-8")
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
