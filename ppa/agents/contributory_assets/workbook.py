"""Cells this agent contributes. Only filled and overridden values are emitted; the exporter skips the rest."""
from __future__ import annotations

from ppa.excel.contributions import CellWrite
from ppa.agents.contributory_assets.grades import APPENDIX_ROW, GRADE_IDS, PARAM_KEYS, PARAM_START
from ppa.excel import cells

APPENDIX = cells.sheet("appendix2.grades")
PARAMS = cells.sheet("ca.workforce_inputs")


def _block(container, grade: int) -> dict:
    if not isinstance(container, dict):
        return {}
    raw = container.get(grade)
    if raw is None:
        raw = container.get(str(grade))
    return raw if isinstance(raw, dict) else {}


def _leaf(block: dict, key: str) -> dict | None:
    raw = block.get(key)
    if hasattr(raw, "model_dump"):
        raw = raw.model_dump()
    if not isinstance(raw, dict):
        return None
    if raw.get("value") is None or raw.get("status") not in ("filled", "overridden"):
        return None
    return raw


def _sources(leaf: dict) -> tuple:
    return tuple(leaf.get("sources") or ())


def model_writes(state) -> list[CellWrite]:
    workforce = (state.intangibles or {}).get("workforce") or {}
    grades = workforce.get("grades") or {}
    params = workforce.get("parameters") or {}
    writes: list[CellWrite] = []
    for grade in GRADE_IDS:
        block = _block(grades, grade)
        row = APPENDIX_ROW[grade]
        name = _leaf(block, "name")
        if name and str(name["value"]).strip():
            writes.append(CellWrite(
                APPENDIX, f"B{row}", str(name["value"]), agent="contributory_assets",
                state_path=f"intangibles.workforce.grades.{grade}.name", status=name["status"],
                sources=_sources(name)))
        headcount = _leaf(block, "headcount")
        if headcount is not None:
            writes.append(CellWrite(
                APPENDIX, f"C{row}", int(headcount["value"]), agent="contributory_assets",
                state_path=f"intangibles.workforce.grades.{grade}.headcount", status=headcount["status"],
                sources=_sources(headcount)))
        pay = _leaf(block, "total_pay")
        if pay is not None:
            writes.append(CellWrite(
                APPENDIX, f"D{row}", float(pay["value"]), agent="contributory_assets",
                state_path=f"intangibles.workforce.grades.{grade}.total_pay", status=pay["status"],
                sources=_sources(pay)))
        pblock = _block(params, grade)
        start = PARAM_START[grade]
        for offset, key in enumerate(PARAM_KEYS):
            leaf = _leaf(pblock, key)
            if leaf is None:
                continue
            writes.append(CellWrite(
                PARAMS, f"C{start + offset}", float(leaf["value"]), agent="contributory_assets",
                state_path=f"intangibles.workforce.parameters.{grade}.{key}", status=leaf["status"],
                sources=_sources(leaf)))
    return writes
