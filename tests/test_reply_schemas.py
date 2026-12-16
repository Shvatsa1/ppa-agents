"""The model does no arithmetic: no reply schema an agent sends to a model asks for a number, except positions
(which row, which pair, which column) that point back into the input. Totals, rates and conversions are computed
in Python (ppa/intake/reconcile.py, ppa/excel/calc.py, ppa/excel/attrition_cr.py) or by GT's formulas."""
import importlib
import inspect
import re
from pathlib import Path

from pydantic import BaseModel

ROOT = Path(__file__).resolve().parents[1]
POSITION = re.compile(r"(^|_)(row|rows|col|cols|column|columns|pair|index|page)$")


def reply_schemas():
    for p in sorted((ROOT / "ppa" / "agents").glob("*/schema.py")):
        mod = importlib.import_module(f"ppa.agents.{p.parent.name}.schema")
        for _, cls in inspect.getmembers(mod, inspect.isclass):
            if issubclass(cls, BaseModel) and cls.__module__ == mod.__name__:
                yield cls


def numeric_fields(schema: dict, path: str = ""):
    defs = schema.get("$defs", {})

    def walk(node, where):
        if "$ref" in node:
            yield from walk(defs[node["$ref"].split("/")[-1]], where)
            return
        for branch in node.get("anyOf", []):
            yield from walk(branch, where)
        kind = node.get("type")
        if kind in ("number", "integer"):
            yield where, kind
        if kind == "array":
            yield from walk(node.get("items", {}), where)
        for name, sub in node.get("properties", {}).items():
            yield from walk(sub, name)
    yield from walk(schema, path)


def test_reply_schemas_ask_for_positions_only():
    found = list(reply_schemas())
    assert len(found) >= 4
    bad = [(cls.__name__, name, kind) for cls in found for name, kind in numeric_fields(cls.model_json_schema())
           if kind == "number" or not POSITION.search(name)]
    assert bad == []


def test_the_lint_catches_an_amount():
    class Bad(BaseModel):
        row: int
        amount: float
        total_revenue: int
    assert {n for n, _ in numeric_fields(Bad.model_json_schema())} == {"row", "amount", "total_revenue"}
    assert [n for n, k in numeric_fields(Bad.model_json_schema()) if k == "number" or not POSITION.search(n)] \
        == ["amount", "total_revenue"]
