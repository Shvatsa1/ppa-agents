"""Screen routes, pane rules, and a generated workbook interface fake."""
import re
from fastapi import APIRouter, FastAPI, HTTPException
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles
from fastapi.testclient import TestClient
from openpyxl import Workbook, load_workbook
from app import case_view
from app.routes import case
from app.web import APP_DIR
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
    assert "Build workbook" in client.get(f"/deals/{deal}").text
    page = client.get(f"/deals/{deal}?view=workbook")
    assert page.status_code == 200 and 'id="grid"' in page.text and "Needs attention" in page.text
    assert client.get(f"/deals/{deal}?view=agents").status_code == 200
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

def test_status_text_and_empty_dcf_value():
    assert [case_view.status_label(x) for x in ("not_run", "queued", "running", "done", "error")] == [
        "Not run", "Waiting", "Reading", "Done", "Could not finish"]
    from app.results import dcf
    class Example: dcf = {"readback": {}}
    assert next(f for f in dcf(Example())["figures"] if f["label"] == "IRR")["text"] == "Not set"

def test_pane_never_claims_pass_when_checks_are_missing_or_fail():
    from app.case_view import attention_view
    example = DealState(deal=DealMeta(id="pane-check", name="Example"))
    view = attention_view(example)
    assert view["nothing_to_fix"] and not view["all_pass"]
    example.financials.checks = [CheckResult(id="bs:FY24A", name="Balance sheet balances",
        period="FY24A", status="fail", message="Balance sheet is out of balance.")]
    view = attention_view(example)
    assert len(view["fixes"]) == 1 and not view["all_pass"]

def test_rendered_copy_has_no_internal_terms():
    paths = [APP_DIR / "templates" / "case.html", *sorted((APP_DIR / "templates" / "case").glob("*.html")),
             APP_DIR / "templates" / "deals.html", APP_DIR / "static" / "workbook.js"]
    source = "\n".join(p.read_text(encoding="utf-8") for p in paths)
    fragments = re.findall(r">([^<>]+)<|textContent\s*=\s*['\"]([^'\"]+)", source)
    copy = " ".join(a or b for a, b in fragments)
    assert not re.search(r"\b(spec|override|state|blocked|pending|data_entry|spa_reader|customer_relationships|"
                         r"contributory_assets|consideration_fv|customer_contracts)\b", copy, re.I)
    assert not re.search(r"\b(workbook\.js|workbook\.css|univer\.js|univer\.css|case\.html)\b", source, re.I)

def test_confirming_a_line_is_remembered_without_starting_a_build(tmp_path):
    deal_id = "mapping-screen"
    store.create_deal(DealMeta(id=deal_id, name="Example", client="sample-client"))
    with store.edit(deal_id) as saved:
        saved.mapping_log.append(MappingDecision(id="row-1", source=SourceRef(file="report.pdf", page=4),
            source_label="Service revenue", fsa_id="revenue_from_operations", method="llm", confidence="medium"))
    client = TestClient(FastAPI())
    client.app.include_router(case.router)
    result = client.post(f"/deals/{deal_id}/mappings/row-1/confirm")
    assert result.status_code == 200 and result.json() == {"ok": True}
    updated = store.load(deal_id).mapping_log[0]
    assert updated.confidence == "high" and updated.status == "overridden"
    from ppa.intake.mapper import client_memory_path, load_client_memory
    assert load_client_memory("sample-client")["service revenue"] == "revenue_from_operations"
    assert not any(event.kind == "agent_start" for event in store.run_log(deal_id))
