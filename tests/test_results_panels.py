"""Result panels for the valuation agents: each builder reads its agent's section of the state as the agent
writes it, shows final decisions (not intermediate flags), uses GT's own row labels for read-back cells, and
a missing or odd section never breaks the page. Synthetic values only."""
from fastapi.testclient import TestClient

from app import results
from app.main import app
from ppa.state import store
from ppa.state.models import AgentState, DealMeta, DealState, Val


def _v(value, unit=None, status="filled"):
    return {"value": value, "unit": unit, "sources": [{"file": "pack.xlsx", "sheet": "S", "cell": "B2"}],
            "confidence": "high", "status": status, "set_by": "x", "reasoning": "why"}


def _state(**sections) -> DealState:
    s = DealState(deal=DealMeta(id="rp1", name="Example", base_unit="INR_mn"))
    for k, v in sections.items():
        setattr(s, k, v)
    return s


def test_comparables_shows_the_final_decision_not_the_similarity_flag():
    s = _state(comparables={
        "candidates": [
            {"symbol": "AAA", "name": "Alpha Ltd", "similarity": 5, "include": True, "status": "included",
             "reason": "same services"},
            {"symbol": "TGT", "name": "Target Ltd", "similarity": 5, "include": True, "status": "excluded",
             "exclusion_reason": "the target itself"}],
        "unlevered": {"AAA": 0.91}, "leverage": {"AAA": {"de": 0.05}},
        "selected": {"unlevered_beta": _v(0.91), "de": _v(0.05)},
        "settings": {"default_window_years": 2, "beta_type": "raw", "selection_stat": "median"},
        "index_used": "Nifty 500"})
    body = results.comparables(s)
    rows = {r[0]: r for r in body["table"]["rows"]}
    assert "AAA" in rows and "TGT" not in rows              # only the peers used are listed
    assert body["table"]["rows"][0][0] == "AAA"                 # included peers first
    assert [f["text"] for f in body["figures"][:2]] == ["0.910", "0.050"]


def test_share_of_revenue_covered_shows_once_both_sides_exist():
    s = _state(intangibles={"customer_relationships": {
        "customers": [{"name": "Client A", "values": {"2025": _v(40.0)}}], "years": [2025], "rates": {}, "checks": []}})
    assert not [f for f in results.customer_relationships(s)["figures"] if "covered" in f["label"]]
    s.financials.historicals["revenue_from_operations"] = {"FY25A": Val(value=50.0, unit="INR_mn", set_by="x")}
    (fig,) = [f for f in results.customer_relationships(s)["figures"] if "covered" in f["label"]]
    assert fig["text"] == "80.0%"


def test_wacc_read_back_uses_gt_row_labels_and_shows_rates_as_percent():
    s = _state(wacc={"rf": _v(4.88, "%"), "erp": _v(0.0423, "decimal"),
                     "readback": {"WACC_US!C29": 0.0934, "WACC_US!C14": 1.094, "WACC_US!L28": 0.0}})
    body = results.wacc(s)
    figs = {f["label"]: f["text"] for f in body["figures"]}
    assert figs["Risk-free rate"] == "4.88%" and figs["Equity risk premium"] == "4.23%"
    rows = {r[0]: r[2] for r in body["table"]["rows"]}
    assert rows["Weighted Average Cost of Capital"] == "9.34%"
    assert rows["Re-Levered Beta"] == "1.094"
    assert len(rows) == 2                         # a cell without a GT label is not shown as a bare reference


def test_dcf_read_back_names_the_gt_rows():
    s = _state(dcf={"irr": _v(0.18, "decimal"), "readback": {"c63": 12345.6, "c74": 0.18, "wacc": 0.0934}})
    body = results.dcf(s)
    rows = {r[0]: r[2] for r in body["table"]["rows"]}
    assert rows["Gross Enterprise Value"] == "12,345.60" and rows["IRR"] == "18.00%"
    assert rows["Weighted Average Cost of Capital"] == "9.34%"


def test_order_book_customers_and_workforce_panels_read_their_sections():
    s = _state(intangibles={
        "customer_contracts": {
            "rows": [{"customer": "Client A", "stub_amount": 120.5, "beyond_stub_amount": 30.0, "flags": []}],
            "stub": {"start": "2026-04-01", "end": "2026-06-30", "days": 91},
            "total_stub": _v(120.5, "INR_mn"), "total_beyond_stub": _v(30.0, "INR_mn"), "checks": []},
        "customer_relationships": {
            "customers": [{"name": "Client A", "values": {"2025": _v(10.0)}},
                          {"name": "Client A", "values": {"2026": _v(12.0)}},      # the same customer, next sheet
                          {"name": "Client B", "values": {"2025": _v(50.0), "2026": _v(40.0)}}],
            "years": [2025, 2026], "rates": {"attrition_avg": _v(0.12, "%")}, "checks": []},
        "workforce": {"grades": {"1": {"name": _v("Senior"), "headcount": _v(10), "total_pay": _v(25.0)}},
                      "filtered": {"rows_read": 12}},
        "contributory_assets": {"checks": [{"status": "fail", "message": "total differs"}]}})
    ob = results.customer_contracts(s)
    assert ob["table"]["rows"][0][:3] == ["Client A", "120.50", "30.00"]
    cr = results.customer_relationships(s)
    assert cr["table"]["rows"][0][0] == "Client B"             # largest in the latest year first
    assert cr["table"]["rows"][1] == ["Client A", "10.00", "12.00"] and len(cr["table"]["rows"]) == 2
    assert cr["table"]["cols"] == ["Customer", "FY25", "FY26"]
    assert any(f["label"] == "Attrition, average" and f["text"] == "12.00%" for f in cr["figures"])
    wf = results.workforce(s)
    assert wf["table"]["rows"][0] == ["1", "Senior", "10", "25.00"]
    assert wf["checks"] == [{"status": "fail", "message": "total differs"}]


def test_an_empty_or_odd_section_shows_status_and_never_breaks_the_page(monkeypatch):
    s = _state(dcf={"readback": "not a dict"}, wacc={"rf": "odd"})
    board = [{"name": n, "title": n, "status": "blocked"} for n in results.BUILDERS]
    panels = results.results_view(s, board)
    assert [p["name"] for p in panels] == list(results.BUILDERS)
    store.create_deal(DealMeta(id="rp2", name="Example"))
    with store.edit("rp2") as st:
        st.agents["comparables"] = AgentState(status="done")
    r = TestClient(app).get("/deals/rp2/panel/results")
    assert r.status_code == 200 and "No results yet." in r.text
    # The compact case page now owns /deals/{id}; the legacy workspace remains at /old.
    assert "Valuation agents" in TestClient(app).get("/deals/rp2/old").text


def test_a_figure_opens_its_evidence_and_never_shows_a_local_path():
    store.create_deal(DealMeta(id="rp3", name="Example"))
    with store.edit("rp3") as st:
        st.agents["wacc"] = AgentState(status="done")
        st.wacc = {"rf": {"value": 4.5, "unit": "%", "confidence": "high", "status": "filled", "set_by": "wacc",
                          "reasoning": "last observation on the valuation date",
                          "sources": [{"file": "C:\\\\data\\\\market\\\\pack.sqlite", "quote": "series 4.5"},
                                      {"file": "C:\\\\data\\\\tables\\\\premiums.xlsx", "quote": "Country A"}]}}
    c = TestClient(app)
    panel = c.get("/deals/rp3/panel/results").text
    assert "/evidence/figure?path=wacc.rf" in panel
    r = c.get("/deals/rp3/evidence/figure", params={"path": "wacc.rf", "label": "Risk-free rate", "agent": "WACC"})
    assert r.status_code == 200
    assert "Risk-free rate" in r.text and "4.50%" in r.text and "last observation" in r.text
    assert "premiums.xlsx" in r.text and "series 4.5" in r.text
    assert "C:\\" not in r.text and "pack.sqlite" not in r.text and "market" not in r.text
    assert c.get("/deals/rp3/evidence/figure", params={"path": "deal.name"}).status_code == 404
    assert c.get("/deals/rp3/evidence/figure", params={"path": "wacc.nothing"}).status_code == 404
