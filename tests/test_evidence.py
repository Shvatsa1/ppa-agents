"""Evidence: every FSA figure leads back to the cell or PDF line it was read from, shown on the document."""
import io
import re
from urllib.parse import quote

import pytest
from fastapi.testclient import TestClient
from openpyxl import Workbook

from app import evidence as E
from app.main import app
from ppa.intake.uploads import add_local_file
from ppa.llm import provider as llm_provider
from ppa.orchestrator import runner
from ppa.state import store
from ppa.state.models import DealMeta, SourceRef
from ppa.tools.make_synthetic import write_pdf

client = TestClient(app)


@pytest.fixture
def quiet_llm(monkeypatch):
    """The model leaves every row it is asked about unmapped (no paid call, deterministic)."""
    def reply(req):
        rows = re.findall(r"^#(\d+) \| ([^|]+) \|", req.user_content, re.M)
        return {"mappings": [{"row": int(n), "fsa_id": "unmapped", "confidence": "low", "reasoning": "recorded"}
                             for n, _ in rows]}
    mock = llm_provider.MockProvider(reply)
    monkeypatch.setattr(llm_provider, "get_provider", lambda name=None: mock)


def _pdf_deal(tmp_path):
    face = ["Example Limited", "(In Rs. crore)", "Balance Sheet as at March 31, 2026 March 31, 2025",
            "Non-current assets",
            "Property, plant and equipment 2,000 1,900",
            "Total non-current assets 2,000 1,900",
            "Current assets",
            "Trade receivables 1,000 1,000",
            "Cash and cash equivalents 640 620",
            "Total current assets 1,640 1,620",
            "Total assets 3,640 3,520",
            "Equity",
            "Equity share capital 1,000 1,000",
            "Other equity 2,000 1,900",
            "Total equity 3,000 2,900",
            "Current liabilities",
            "Trade payables 640 620",
            "Total current liabilities 640 620",
            "Total equity and liabilities 3,640 3,520"]
    path = tmp_path / "Example_Accounts.pdf"
    write_pdf(path, [face])
    store.create_deal(DealMeta(id="evp", name="Example", base_unit="INR_crore"))
    add_local_file("evp", path)
    return runner.run_agent("evp", "data_entry")


def _xlsx_deal(tmp_path):
    wb = Workbook()
    ws = wb.active
    ws.title = "P&L"
    ws.append(["Statement of profit and loss", "Rs. in lakhs"])
    ws.append(["Particulars", "FY23", "FY24"])
    ws.append(["Revenue from operations", 100, 120])
    ws.append(["Employee benefit expense", 40, 45])
    ws.append(["Profit before tax", 60, 75])
    path = tmp_path / "Client_PL.xlsx"
    wb.save(path)
    store.create_deal(DealMeta(id="evx", name="Example", base_unit="INR_lakh"))
    add_local_file("evx", path)
    return runner.run_agent("evx", "data_entry")


def test_locations_parse_cells_and_pdf_lines():
    assert E.loc_of(SourceRef(file="a.xlsx", sheet="P&L", cell="C5")).cell == "C5"
    loc = E.loc_of(SourceRef(file="a.pdf", cell="p2 line 17", page=2))
    assert (loc.kind, loc.page, loc.line) == ("pdf", 2, 17)
    loc = E.loc_of(SourceRef(file="a.pdf", page=3), key="a.pdf|p3|L9")
    assert (loc.page, loc.line) == (3, 9)
    assert E.printed_figure("d) Finance costs: 565.00 ₹ million") == 565.0


def test_a_pdf_figure_is_boxed_on_its_line(tmp_path, quiet_llm):
    s = _pdf_deal(tmp_path)
    ev = E.cell_evidence(s, "trade_receivables", "FY26A")
    assert ev.value == 1000 and ev.master_total == 1000
    src = ev.sources[0]
    assert src.loc.kind == "pdf" and src.loc.page == 1 and src.preview_kind == "pdf"
    line = next(b for b in src.preview["boxes"] if b["focus"])
    # both years print 1,000: each gets its own box, and this year's is the one marked
    assert len(line["figs"]) == 2 and sum(f["focus"] for f in line["figs"]) == 1
    assert src.mapping and src.mapping["label"] == "Trade receivables"

    rec = E.file_record(s, "Example_Accounts.pdf")
    r = client.get(f"/deals/evp/docs/{quote(rec.name)}/page/1.png")
    assert r.status_code == 200 and r.content[:4] == b"\x89PNG"
    r = client.get("/deals/evp/evidence/cell?fid=trade_receivables&period=FY26A")
    assert r.status_code == 200 and "page 1, line" in r.text and "matches" in r.text
    r = client.get(f"/deals/evp/docs/{quote(rec.name)}?page=1&line={src.loc.line}")
    assert r.status_code == 200 and 'class="hl value used focus"' in r.text


def test_a_spreadsheet_figure_is_highlighted_in_its_cell(tmp_path, quiet_llm):
    s = _xlsx_deal(tmp_path)
    ev = E.cell_evidence(s, "employee_costs", "FY24A")
    assert ev.value == 45
    src = ev.sources[0]
    assert src.loc.kind == "excel" and src.loc.sheet == "P&L" and src.preview_kind == "sheet"
    focus = [c for r in src.preview["rows"] for c in r["cells"] if "x-focus" in c["cls"]]
    assert [c["ref"] for c in focus] == [src.loc.cell] and focus[0]["v"] == "45"
    assert src.mapping["cell"] == "A4"

    me = E.mapping_evidence(s, src.mapping["id"])
    assert {(u["fid"], u["period"]) for u in me["used"]} == {("employee_costs", "FY23A"), ("employee_costs", "FY24A")}
    r = client.get(f"/deals/evx/evidence/mapping?mid={quote(src.mapping['id'], safe='')}")
    assert r.status_code == 200 and "Employee benefit expense" in r.text


def test_a_total_shows_gts_formula_and_its_parts(tmp_path, quiet_llm):
    s = _xlsx_deal(tmp_path)
    ev = E.cell_evidence(s, "total_operating_revenue", "FY24A")
    assert ev.is_subtotal and ev.value == 120
    assert sum(t["sign"] * (t["value"] or 0) for t in ev.formula) == ev.value


def test_the_workspace_and_viewer_render_and_files_stay_inside_the_deal(tmp_path, quiet_llm):
    s = _xlsx_deal(tmp_path)
    page = client.get("/deals/evx/old?fid=employee_costs&period=FY24A")
    assert page.status_code == 200 and 'class="logo"' in page.text and 'hx-trigger="load"' in page.text
    assert "/evidence/cell?fid=employee_costs" in client.get("/deals/evx/panel/fsa").text
    assert client.get("/deals/evx/panel/checks").status_code == 200
    rec = s.files[0]
    assert client.get(f"/deals/evx/docs/{quote(rec.name)}").status_code == 200
    assert client.get(f"/deals/evx/docs/{quote(rec.name)}/raw").status_code == 200
    assert client.get("/deals/evx/docs/..%2F..%2Fstate.json").status_code == 404
    assert client.get("/deals/evx/evidence/cell?fid=nope&period=FY24A").status_code == 404
