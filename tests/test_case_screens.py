"""Screen routes, pane rules, and a generated workbook interface fake."""
import re
from fastapi import APIRouter, FastAPI, HTTPException
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles
from fastapi.testclient import TestClient
from openpyxl import Workbook, load_workbook
from app import case_view
from app.routes import api, case
from app.web import APP_DIR
from ppa.config import ROOT
from ppa.state import store
from ppa.state.models import AgentState, CheckResult, DealMeta, DealState, MappingDecision, SourceRef

def generated_book(path):
    wb = Workbook()
    ws = wb.active
    ws.title = "Summary"
    ws["A1"], ws["B1"], ws["A2"], ws["B2"] = "Price", 120, "Goodwill", "=B1-20"
    ws["B1"].number_format = "#,##0.0"
    wb.create_sheet("Master Data")["A1"] = "Client line item"
    wb.save(path)
    return path

def workbook_fake(path):
    router, count = APIRouter(), {"n": 0}
    @router.get("/deals/{deal_id}/workbook")
    def index(deal_id: str):
        return {"tabs": ["Summary", "Master Data"], "operation_count": count["n"]}
    @router.get("/deals/{deal_id}/workbook/sheet/{name}")
    def sheet(deal_id: str, name: str):
        wb = load_workbook(path, data_only=False)
        if name not in wb.sheetnames:
            raise HTTPException(404, "Sheet not found.")
        ws, cells = wb[name], {}
        for row in ws.iter_rows():
            for c in row:
                if c.value is not None:
                    formula = isinstance(c.value, str) and c.value.startswith("=")
                    cells[c.coordinate] = {"value": None if formula else c.value,
                        "result": 100 if c.coordinate == "B2" else None,
                        "display": "100.0" if c.coordinate == "B2" else str(c.value),
                        "formula": c.value if formula else None, "kind": "formula" if formula else "input",
                        "style_id": c.style_id}
        return {"name": name, "max_row": ws.max_row, "max_column": ws.max_column, "cells": cells, "styles": {}}
    @router.post("/deals/{deal_id}/workbook/edit")
    def edit(deal_id: str, payload: dict):
        if payload.get("cell") == "B2":
            return JSONResponse({"message": "This cell is calculated."}, status_code=422)
        wb = load_workbook(path)
        wb[payload["sheet"]][payload["cell"]] = payload.get("value")
        wb.save(path)
        count["n"] += 1
        return {"operation_count": count["n"]}
    return router

def client_with_fake(tmp_path):
    deal_id = "screen-case"
    store.create_deal(DealMeta(id=deal_id, name="Example acquisition"))
    with store.edit(deal_id) as saved:
        saved.agents["data_entry"] = AgentState(status="done")
    path = generated_book(tmp_path / "fake.xlsx")
    app = FastAPI()
    app.mount("/static", StaticFiles(directory=str(APP_DIR / "static")), name="static")
    app.include_router(case.router)
    app.include_router(workbook_fake(path))
    return TestClient(app), path, deal_id

def test_routes_render_files_workbook_agents_and_old_case(tmp_path):
    client, _, deal = client_with_fake(tmp_path)
    for address in ("/", f"/deals/{deal}", f"/deals/{deal}?view=workbook", f"/deals/{deal}?view=agents"):
        page = client.get(address)
        assert page.status_code == 200 and "ui/screens.js" in page.text and "ui/screens.css" in page.text
    assert (APP_DIR / "static" / "ui" / "screens.js").is_file()
    assert client.get(f"/deals/{deal}/old").status_code == 200
    assert client.get("/deals/missing").status_code == 404

def test_generated_workbook_fake_refuses_formula_and_accepts_input(tmp_path):
    client, path, deal = client_with_fake(tmp_path)
    assert client.get(f"/deals/{deal}/workbook").json()["tabs"] == ["Summary", "Master Data"]
    assert client.get(f"/deals/{deal}/workbook/sheet/Summary").json()["cells"]["B2"]["kind"] == "formula"
    r = client.post(f"/deals/{deal}/workbook/edit", json={"sheet": "Summary", "cell": "B2", "value": 9})
    assert r.status_code == 422 and r.json()["message"] == "This cell is calculated."
    client.post(f"/deals/{deal}/workbook/edit", json={"sheet": "Summary", "cell": "B1", "value": 125})
    assert load_workbook(path)["Summary"]["B1"].value == 125

def test_empty_dcf_value():
    from app.results import dcf
    class Example: dcf = {"readback": {}}
    assert next(f for f in dcf(Example())["figures"] if f["label"] == "IRR")["text"] == "Not set"

def test_pane_lists_failed_checks_by_cause():
    example = DealState(deal=DealMeta(id="pane-check", name="Example"))
    assert case_view.attention(example)["fixes"] == []
    example.financials.checks = [CheckResult(id=f"bs:{year}", name="Balance sheet balances",
        period=year, status="fail", message="Balance sheet is out of balance.") for year in ("FY23A", "FY24A")]
    fixes = case_view.attention(example)["fixes"]
    assert [x["name"] for x in fixes] == ["Balance sheet does not balance"]
    assert case_view.attention(example, {fixes[0]["key"]: {"action": "keep", "reason": "Agreed"}})["fixes"] == []

def test_rendered_copy_has_no_internal_terms():
    """Words between tags, and quoted sentences, in every screen."""
    source = "\n".join(re.sub(r"/\*.*?\*/|(?<!:)//[^\n]*", "", p.read_text(encoding="utf-8"), flags=re.S)
                       for p in sorted((ROOT / "ui" / "src").glob("*.js*")))
    copy = " | ".join([*re.findall(r">([^<>{}=;]*[A-Za-z][^<>{}=;]*)<", source),
                       *re.findall(r"['\"`]([A-Z][^'\"`\n]* [^'\"`\n]*)['\"`]", source)])
    assert "Needs attention" in copy
    assert not re.search(r"\b(spec|override|blocked|pending|data_entry|spa_reader|customer_relationships|backend|server|"
                         r"json|contributory_assets|consideration_fv|customer_contracts|\w+\.(?:py|jsx?|css|json))\b", copy, re.I)

def test_confirming_a_line_is_remembered_without_starting_a_build(tmp_path):
    deal_id = "mapping-screen"
    store.create_deal(DealMeta(id=deal_id, name="Example", client="sample-client"))
    with store.edit(deal_id) as saved:
        saved.mapping_log.append(MappingDecision(id="row-1", source=SourceRef(file="report.pdf", page=4),
            source_label="Service revenue", fsa_id="revenue_from_operations", method="llm", confidence="medium"))
    client = TestClient(FastAPI())
    client.app.include_router(api.router)
    result = client.post(f"/api/deals/{deal_id}/lines/confirm", json={"ids": ["row-1"]})
    assert result.status_code == 200 and result.json() == {"confirmed": 1}
    updated = store.load(deal_id).mapping_log[0]
    assert updated.confidence == "high" and updated.status == "overridden"
    from ppa.intake.mapper import client_memory_path, load_client_memory
    assert load_client_memory("sample-client")["service revenue"] == "revenue_from_operations"
    assert not any(event.kind == "agent_start" for event in store.run_log(deal_id))
