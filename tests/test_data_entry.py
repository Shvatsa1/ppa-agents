from conftest import load_into_deal

from ppa.orchestrator import runner
from ppa.state import store
from ppa.state.models import DealMeta


def _deal(deal_id="de", client="acme-test"):
    store.create_deal(DealMeta(id=deal_id, name="Acme", client=client, base_unit="INR_mn"))
    return deal_id


def test_minimal_messy_workbook(recorded_llm):
    d = _deal()
    load_into_deal(d, "acme_minimal")
    s = runner.run_agent(d, "data_entry")
    assert s.agents["data_entry"].status == "done"
    fin = s.financials
    # units and orientation detected; everything converted to ₹ Mn
    tables = {t["where"].split(" › ")[1]: t for t in fin.tables}
    assert tables["P&L"]["unit"] == "INR_lakh" and tables["P&L"]["orientation"] == "columns"
    assert tables["Balance Sheet"]["unit"] == "INR" and tables["Balance Sheet"]["orientation"] == "rows"
    # each revenue stream gets its own segment row, named after the client's line (10,800 + 180 lakh)
    assert fin.historicals["revenue_from_operations"]["FY24A"].value == 1080.0
    assert fin.historicals["revenue_segment_2"]["FY24A"].value == 18.0
    assert fin.segment_labels["revenue_from_operations"] == "Turnover"
    assert "revenue_segment_2" in fin.segment_labels
    assert fin.historicals["trade_receivables"]["FY23A"].value == 185.0             # 185,000,000 ₹
    assert fin.historicals["trade_receivables"]["FY23A"].sources[0].cell            # provenance
    # >= 90% mapped with high/medium confidence
    good = [m for m in s.mapping_log if m.confidence in ("high", "medium")]
    assert len(good) / len(s.mapping_log) >= 0.9
    # the planted subtotal error is caught, and only that; it is flagged in Master Data, not asked
    fails = [c for c in fin.checks if c.status == "fail"]
    assert len(fails) == 1 and fails[0].period == "FY23A" and abs(fails[0].diff - 50.0) < 1e-6
    flagged = [r for r in fin.master_rows if "does not equal the lines above" in (r["review"] or "")]
    assert len(flagged) == 1 and "Total Expenses" in flagged[0]["label"]
    assert not [q for q in s.questions if ":check:" in q.id]
    assert all(c.status == "pass" for c in fin.checks if c.id.startswith("bal:"))
    # the workbook was written
    assert s.output_workbook and (store.deal_dir(d) / s.output_workbook).exists()
    assert "Skipped hidden sheet 'Workings'" in " ".join(s.agents["data_entry"].notes)


def test_full_pack_merges_files_and_units(recorded_llm):
    d = _deal()
    load_into_deal(d, "acme_full")
    s = runner.run_agent(d, "data_entry")
    fin = s.financials
    assert fin.periods_actual == ["FY22A", "FY23A", "FY24A"]
    assert fin.periods_estimate == [f"FY{y}E" for y in range(25, 32)]
    # ₹ crore -> Mn; other operating income is its own revenue stream (Segment 2)
    rev = sum(fin.projections[s_]["FY25E"].value for s_ in ("revenue_from_operations", "revenue_segment_2")
              if "FY25E" in fin.projections.get(s_, {}))
    assert abs(rev - 1250.9) < 1e-6
    assert len(fin.segment_labels) == 2
    # Excel and PDF agree, so no conflict questions; all checks pass
    assert not [q for q in s.questions if ":conflict:" in q.id]
    assert all(c.status == "pass" for c in fin.checks)
    # duplicate labels resolved by heading
    borrowings = {m.fsa_id for m in s.mapping_log if m.source_label == "Borrowings"}
    assert borrowings == {"long_term_borrowings", "short_term_borrowings"}
    # customer list / asset register are not treated as financial statements
    assert not any("Customer" in m.source_label for m in s.mapping_log)
    # ...but they are inventoried for Identification / Fair value / MPEEM
    sup = s.supporting
    assert [e["file"] for e in sup["customer_list"]] == ["Acme_Customer_Revenue.xlsx"]
    assert [e["file"] for e in sup["fixed_asset_register"]] == ["Acme_Fixed_Asset_Register.xlsx"]
    assert set(sup["missing"]) == {"order_book", "headcount"}


def test_model_failure_stops_and_blocks():
    """A failed model call (usage limit, auth, network) leaves rows unmapped: Data Entry stops with one
    blocking question and a note, writes no FSA figures, and no workbook is exported from them."""
    d = _deal()
    load_into_deal(d, "acme_minimal")
    s = runner.run_agent(d, "data_entry")
    assert s.agents["data_entry"].status == "blocked"
    q = next(q for q in s.questions if q.id.startswith("data_entry:model_unavailable"))
    assert "could not be reached" in q.text
    assert not [q for q in s.questions if q.id.startswith("data_entry:map:")]   # no noise from a half mapping
    assert s.agents["data_entry"].notes[0].startswith("Stopped:")
    assert any("Model unavailable" in n for n in s.agents["data_entry"].notes)
    assert not s.financials.historicals and not s.financials.projections
    assert not s.output_workbook
    # deterministic mappings are still recorded for the analyst to see
    assert any(m.method == "synonym" for m in s.mapping_log)


def test_model_failure_question_is_asked_again_on_the_next_failed_run():
    """Answering 'Re-run now' while the model is still down must not unblock: each run asks afresh."""
    d = _deal()
    load_into_deal(d, "acme_minimal")
    s = runner.run_agent(d, "data_entry")
    q = next(q for q in s.questions if q.id.startswith("data_entry:model_unavailable"))
    runner.answer_question(d, q.id, "Re-run now")
    s = runner.run_agent(d, "data_entry")
    assert s.agents["data_entry"].status == "blocked"


def test_model_recovers_after_failure(recorded_llm):
    d = _deal()
    load_into_deal(d, "acme_minimal")
    s = runner.run_agent(d, "data_entry")
    assert s.agents["data_entry"].status == "done"
    assert not [q for q in s.questions if q.id.startswith("data_entry:model_unavailable")]
    assert s.financials.historicals and s.output_workbook


def test_unknown_unit_blocks_then_answer_unblocks(tmp_path):
    from openpyxl import Workbook
    from ppa.intake.uploads import add_local_file
    wb = Workbook()
    ws = wb.active
    ws.title = "P&L"
    ws.append(["Particulars", "FY23", "FY24"])
    ws.append(["Revenue from operations", 100, 120])
    ws.append(["Employee benefits expense", 40, 45])
    p = tmp_path / "nounit.xlsx"
    wb.save(p)
    d = _deal()
    add_local_file(d, p)
    s = runner.run_agent(d, "data_entry")
    q = next(q for q in s.questions if q.id.startswith("data_entry:unit:"))
    assert s.agents["data_entry"].status == "blocked"          # no figure could be written without the unit
    runner.answer_question(d, q.id, "₹ lakh [INR_lakh]")
    s = runner.run_agent(d, "data_entry")
    assert s.agents["data_entry"].status == "done"
    assert s.financials.historicals["revenue_from_operations"]["FY24A"].value == 12.0


def test_mapping_answer_is_remembered_for_the_client(recorded_llm):
    from ppa.intake import mapper
    d = _deal()
    load_into_deal(d, "acme_minimal")
    s = runner.run_agent(d, "data_entry")
    # the analyst's choice for a line is saved for this client and reused on the next run
    mapper.save_client_memory("acme-test", {"employee benefit exp.": "employee_costs"})
    s = runner.run_agent(d, "data_entry")
    m = next(m for m in s.mapping_log if m.source_label == "Employee benefit exp.")
    assert m.method == "client_memory"

