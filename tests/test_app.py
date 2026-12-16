import io
import time

from fastapi.testclient import TestClient
from openpyxl import Workbook, load_workbook

from app.main import app
from ppa.orchestrator import runner
from ppa.state import store
from ppa.tools.data_guard import denylist_hits, violations

client = TestClient(app)


def _xlsx_bytes() -> bytes:
    wb = Workbook()
    ws = wb.active
    ws.title = "P&L"
    ws.append(["Statement of profit and loss", "Rs. in lakhs"])
    ws.append(["Particulars", "FY23", "FY24"])
    ws.append(["Revenue from operations", 100, 120])
    ws.append(["Employee benefit expense", 40, 45])
    ws.append(["Profit before tax", 20, 25])
    bs = wb.create_sheet("Balance Sheet")
    bs.append(["Particulars", "FY23", "FY24"])
    bs.append(["Trade receivables", 10, 12])
    bs.append(["Share capital", 5, 5])
    bs.append(["Total assets", 50, 60])
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def _wait(deal_id, timeout=10):
    t0 = time.time()
    while runner.is_running(deal_id) and time.time() - t0 < timeout:
        time.sleep(0.05)


def test_full_ui_flow():
    assert client.get("/").status_code == 200
    r = client.post("/deals", data={"name": "Demo Deal", "standard": "INDAS103"}, follow_redirects=False)
    assert r.status_code == 303
    deal_id = r.headers["location"].rsplit("/", 1)[-1]
    assert client.get(f"/deals/{deal_id}").status_code == 200
    assert "Customer Attrition &amp; Relationships" in client.get(f"/deals/{deal_id}/old").text
    initial = client.get(f"/deals/{deal_id}/download")
    assert initial.status_code == 200
    with io.BytesIO(initial.content) as content:
        template = load_workbook(content, read_only=True)
        assert {"FSA-PL", "FSA -BS", "Attrition", "CR", "DCF"} <= set(template.sheetnames)
        assert "Master Data" not in template.sheetnames
        template.close()

    r = client.post(f"/deals/{deal_id}/files",
                    files=[("files", ("client fin.xlsx", _xlsx_bytes(),
                                      "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"))])
    assert r.status_code == 200 and "Balance sheet" in r.text
    state = store.load(deal_id)
    sheets = {s.name: s for s in state.files[0].sheets}
    assert sheets["P&L"].classification == "pnl" and sheets["P&L"].unit_hint == "INR_lakh"
    assert sheets["Balance Sheet"].classification == "bs"

    r = client.post(f"/deals/{deal_id}/run", data={})
    assert r.status_code == 200
    _wait(deal_id, timeout=60)
    state = store.load(deal_id)
    assert state.agents["data_entry"].status in ("done", "blocked")   # tiny file: BS can't balance
    r = client.get(f"/deals/{deal_id}/panel/agents?polling=1")
    assert r.headers.get("HX-Trigger") == "agents-done"
    for p in ("files", "mappings", "agent_panel", "dealbar", "summary"):
        assert client.get(f"/deals/{deal_id}/panel/{p}").status_code == 200
    assert client.get(f"/deals/{deal_id}/log").status_code == 200
    assert "Revenue Segment 1" in client.get(f"/deals/{deal_id}/sheet?name=FSA-PL").text
    assert client.get(f"/deals/{deal_id}/download").status_code == 409       # unbalanced: no final, a draft is fine
    download = client.get(f"/deals/{deal_id}/download?draft=1")
    assert download.status_code == 200
    with io.BytesIO(download.content) as content:
        model = load_workbook(content, read_only=True)
        assert {"Attrition", "CR", "Master Data"} <= set(model.sheetnames)
        assert {"Link Check", "Client Files"} <= set(model.sheetnames)
        model.close()


def test_demo_deal_end_to_end(recorded_llm):
    import io
    from openpyxl import load_workbook
    r = client.post("/demo", data={"kind": "full"}, follow_redirects=False)
    deal_id = r.headers["location"].rsplit("/", 1)[-1]
    client.post(f"/deals/{deal_id}/run", data={})
    _wait(deal_id, timeout=300)   # the full template is copied into the model after the agents; that save can exceed 30s
    state = store.load(deal_id)
    assert set(state.agents) == {"data_entry", "customer_relationships", "contributory_assets", "dcf",
                                 "customer_contracts", "comparables", "wacc", "consideration_fv",
                                 "spa_reader"}
    assert state.agents["data_entry"].status == "done"
    page = client.get(f"/deals/{deal_id}/old").text
    assert "FSA-PL" in page and "SPA Reader" in page
    wb = client.get(f"/deals/{deal_id}/download")
    assert wb.status_code == 200
    # Once a run has written the model, that is the file the workspace downloads.
    assert "Inputs_v2" in load_workbook(io.BytesIO(wb.content)).sheetnames
    fsa = next(store.deal_dir(deal_id).glob("*/output.xlsx"))
    assert "Master Data" in load_workbook(fsa, read_only=True).sheetnames
    assert len([q for q in state.questions if not q.answer and q.agent == "data_entry"]) <= 3  # only what blocks


def test_unknown_deal_404():
    assert client.get("/deals/nope-123").status_code == 404


def test_data_guard():
    assert violations(["fixtures/synthetic/acme/x.xlsx", "ppa/x.py"]) == []
    assert violations(["fixtures/public_spa/a.pdf", "docs/tracker/t.xlsx", "templates/t.xlsx"]) == []
    assert violations(["docs/a.pdf"])
    assert len(violations(["client.xlsx", "local/.env", "data/runs/x.json", "docs\\spa.pdf"])) == 4


def test_denylist_hits_are_case_insensitive_and_do_not_echo_the_term():
    hits = denylist_hits("CLAUDE.md", "run the ACME Widgets case", ["acme widgets", "other co"])
    assert len(hits) == 1 and "acme" not in hits[0].lower()


def test_denylist_matches_whole_words_and_scans_inside_office_files():
    import io
    import zipfile
    from ppa.tools.data_guard import blob_text
    assert denylist_hits("t.xlsx", '<c r="ACME12"/>', ["acme"]) == []      # cell address, not a name
    assert denylist_hits("t.xlsx", "path D:\\Clients\\Acme Ltd\\x", ["acme"])
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("xl/workbook.xml", "<definedName>Acme Ltd model</definedName>")
    assert denylist_hits("t.xlsx", blob_text(buf.getvalue()), ["acme"])
