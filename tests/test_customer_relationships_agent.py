"""Customer Attrition & Relationships agent, end to end with a mock model (no paid call).

The answer key below is worked out by hand from the fixture definition (tests/fixtures/customers/
make_customer_files.py: 120 stable customers at 10 lakh, 30 duplicate pairs worth 20 lakh a year merged,
6 trap customers at 15 lakh, and the PANEL rows), not computed by the code under test.
"""
import hashlib
import json
import math

import pytest

from ppa.excel import attrition_cr, calc
from ppa.intake.uploads import add_local_file
from ppa.orchestrator import runner
from ppa.state import store
from ppa.state.models import DealMeta, Val

# ---- hand-computed answer key, fixture 1 after merges (₹ lakh) ----
# totals: 1200 fillers + 600 merged pairs + 90 traps + panel (285, 152, 130, 100)
TOTAL = {2021: 2175.0, 2022: 2042.0, 2023: 2020.0, 2024: 1990.0}
LOST = {2022: 150.0, 2023: 80.0, 2024: 60.0}          # Ardent 100 + Bellweather 50; Cobalt 80; Driftwood 60
ATT = {y: LOST[y] / 2175.0 for y in LOST}
ATT_AVG = (150.0 + 80.0 + 60.0) / 3 / 2175.0           # 0.044444...
ATT_ROUNDED = 0.05
RENEWAL = 0.95
NEW = {2022: 30.0, 2023: 0.0, 2024: 25.0}              # Emberly 30 in FY2022, Foxglove 25 in FY2024
SHARE = {2022: 30.0 / 2042.0, 2023: 0.0, 2024: 25.0 / 1990.0}
SHARE_ROUNDED = 0.01
# existing (base-year revenue > 0): 1890 stable + Cobalt 70 + Driftwood 60 (FY22); Bellweather 40 + Driftwood 60
# (FY23); Bellweather 45 (FY24). Base-year column is the total including the -5 credit note.
EXIST = {2021: 2175.0, 2022: 2020.0, 2023: 1990.0, 2024: 1935.0}
GROWTH = {2022: 2020.0 / 2175.0 - 1, 2023: 1990.0 / 2020.0 - 1, 2024: 1935.0 / 1990.0 - 1}
GROWTH_AVG = sum(GROWTH.values()) / 3
LAKH_TO_MN = 0.1


def _deal(deal_id="cr", fsa_scale=None):
    """A deal with FSA revenue matching fixture 1 (₹ million) and Data Entry marked as having run."""
    s = store.create_deal(DealMeta(id=deal_id, name="Synthetic", client=f"client-{deal_id}", base_unit="INR_mn"))
    with store.edit(deal_id) as st:
        st.financials.historicals["revenue_from_operations"] = {
            f"FY{str(y)[2:]}A": Val(value=v * LAKH_TO_MN * (fsa_scale or {}).get(y, 1.0), unit="INR_mn",
                                   status="filled", set_by="data_entry") for y, v in TOTAL.items()}
        st.financials.periods_actual = [f"FY{str(y)[2:]}A" for y in TOTAL]
        st.supporting = {"customer_list": [], "missing": ["customer_list"]}
    return deal_id


def _run(deal_id):
    return runner.run_agent(deal_id, "customer_relationships")


def _answer_all_merges(deal_id, how="Same"):
    st = store.load(deal_id)
    for q in st.questions:
        if ":merge:" in q.id and not q.answer:
            runner.answer_question(deal_id, q.id, q.options[0] if how == "Same" else q.options[1])


def _cr(st):
    return st.intangibles["customer_relationships"]


def _merged_view(st):
    """Groups of file names that end up as one customer."""
    groups = {}
    for c in _cr(st)["customers"]:
        groups.setdefault((c["merge_into"] or c["name"]).lower(), set()).add(c["name_in_file"])
    return groups


@pytest.mark.parametrize("kind", ["wide", "long", "per_sheet"])
def test_layouts_merges_and_traps(customer_files, cr_llm, kind):
    mod = customer_files["module"]
    d = _deal(f"cr-{kind}")
    add_local_file(d, customer_files[kind], role="customer_list")
    st = _run(d)
    cr = _cr(st)
    assert st.agents["customer_relationships"].status == "done", st.agents["customer_relationships"].notes
    # unit: caption (lakh, crore), or from the size of the figures (absolute rupees in the CSV)
    assert cr["files"][0]["unit"] == {"wide": "INR_lakh", "long": "INR", "per_sheet": "INR_crore"}[kind]
    # 0 wrong automatic merges: every automatic group is a planted duplicate
    planted = {frozenset({a, b}) for _, a, b, _ in mod.PLANTED}
    autos = [m for m in cr["merge_map"] if m["status"] in ("auto_exact", "auto_location")]
    by_key = {}
    for c in cr["customers"]:
        by_key.setdefault(c["name_in_file"], c)
    for m in autos:
        assert frozenset({m["a"], m["b"]}) in planted, m
    # >= 95% of the 30 planted duplicates found (automatic or offered to the consultant)
    found = {frozenset({m["a"], m["b"]}) for m in cr["merge_map"]
             if m["status"] in ("auto_exact", "auto_location", "suggested")}
    # the branch-suffixed names merge without a question
    assert {frozenset({a, b}) for k, a, b, _ in mod.PLANTED if k == "branch"} <=         {frozenset({m["a"], m["b"]}) for m in autos}
    assert len(found & planted) >= 29, sorted(map(sorted, planted - found))
    # none of the 6 trap customers is merged or offered
    trap_names = {n for _, a, b in mod.TRAPS for n in (a, b)}
    offered = {n for m in cr["merge_map"] if m["status"] in ("auto_exact", "auto_location", "suggested")
               for n in (m["a"], m["b"])}
    assert not (offered & trap_names)
    assert all(not c["merge_into"] for c in cr["customers"] if c["name_in_file"] in trap_names)
    # credit notes kept as their own rows
    assert sum(1 for c in cr["customers"] if c["flag"] == "credit_note") == 2


def test_answer_key_after_merges(customer_files, cr_llm):
    d = _deal("cr-key")
    add_local_file(d, customer_files["wide"], role="customer_list")
    st = _run(d)
    assert [q for q in st.questions if ":merge:" in q.id]
    _answer_all_merges(d)
    st = _run(d)
    cr = _cr(st)
    # every planted pair now sits in one group; traps stay apart
    mod = customer_files["module"]
    groups = _merged_view(st)
    for _, a, b, _ in mod.PLANTED:
        assert any({a, b} <= g for g in groups.values()), (a, b)
    # python recomputation (checks only) equals the hand key, in ₹ million
    r = cr["rates"]
    for y, v in ATT.items():
        assert abs(r["attrition_pct"][str(y)]["value"] - v) < 1e-9
    assert abs(r["attrition_avg"]["value"] - ATT_AVG) < 1e-9
    assert r["attrition_rounded"]["value"] == ATT_ROUNDED
    assert abs(r["renewal_probability"]["value"] - RENEWAL) < 1e-12
    assert r["new_share_rounded"]["value"] == SHARE_ROUNDED
    assert abs(r["existing_growth_avg"]["value"] - GROWTH_AVG) < 1e-9
    for y, v in LOST.items():
        assert abs(cr["lost"][str(y)]["value"] - v * LAKH_TO_MN) < 1e-9
    # the returning customer: lost once in FY2022, not new in FY2023
    assert cr["new"]["2023"]["value"] == 0.0

    # the workbook: the same figures from GT's formulas (evaluated offline by calc.py)
    out = store.deal_dir(d) / "model_test.xlsx"
    attrition_cr.export_model(st, store.upload_dir(d), out, None)
    from openpyxl import load_workbook
    wb = load_workbook(out)
    lay = attrition_cr.Layout(attrition_cr.size_for(len(cr["customers"])), 4)
    c = calc.Calc(wb)
    v = lambda r_, col: c.value("Attrition", r_, col)
    t = lay.total
    for k, y in enumerate([2022, 2023, 2024], 1):
        assert abs(v(t + 5, lay.raw(k)) - LOST[y] * LAKH_TO_MN) < 1e-6
        assert abs(v(t + 6, lay.raw(k)) - ATT[y]) < 1e-6
        assert abs(v(t + 11, lay.raw(k)) - NEW[y] * LAKH_TO_MN) < 1e-6
        assert abs(v(t + 12, lay.raw(k)) - SHARE[y]) < 1e-6
        assert abs(v(t + 16, lay.raw(k)) - EXIST[y] * LAKH_TO_MN) < 1e-6
        assert abs(v(t + 17, lay.raw(k)) - GROWTH[y]) < 1e-6
    assert abs(v(t + 7, 4) - ATT_AVG) < 1e-6
    assert abs(v(t + 8, 4) - ATT_ROUNDED) < 1e-12
    assert abs(v(t + 9, 4) - ATT_ROUNDED) < 1e-12
    assert abs(v(t + 14, 4) - SHARE_ROUNDED) < 1e-12
    assert abs(v(t + 18, 4) - GROWTH_AVG) < 1e-6
    assert abs(c.value("Inputs_v2", 150, 3) - RENEWAL) < 1e-12          # C150 = 1 - rate used
    assert abs(c.value("Inputs_v2", 149, 3) - SHARE_ROUNDED) < 1e-12    # C149 = new-customer share
    assert abs(c.value("Inputs_v2", 151, 3) - GROWTH_AVG) < 1e-6         # C151 = existing growth
    assert wb["Inputs_v2"]["C143"].value == 2021
    # every customer's lost block holds at most its base-year revenue (lost at most once)
    for r_ in range(attrition_cr.FIRST, attrition_cr.FIRST + len(cr["customers"])):
        lost = sum(v(r_, lay.lost(k)) for k in range(1, 4))
        assert lost <= max(v(r_, lay.merged(0)), 0) + 1e-9


def test_merge_map_reused_and_rejections_remembered(customer_files, cr_llm):
    d = _deal("cr-mem")
    add_local_file(d, customer_files["wide"], role="customer_list")
    st = _run(d)
    qs = [q for q in st.questions if ":merge:" in q.id]
    reject = qs[0]
    for q in qs:
        runner.answer_question(d, q.id, q.options[1] if q is reject else q.options[0])
    _run(d)
    # a new deal for the same client: confirmed pairs reused, the rejected pair never offered again
    d2 = "cr-mem-2"
    store.create_deal(DealMeta(id=d2, name="Synthetic", client="client-cr-mem", base_unit="INR_mn"))
    with store.edit(d2) as st2:
        src = store.load(d)
        st2.financials, st2.supporting = src.financials, src.supporting
    add_local_file(d2, customer_files["wide"], role="customer_list")
    st2 = _run(d2)
    assert not [q for q in st2.questions if ":merge:" in q.id]
    statuses = {m["status"] for m in _cr(st2)["merge_map"]}
    assert "confirmed_previous" in statuses and "rejected_previous" in statuses


def test_customer_file_waits_for_financial_periods(customer_files, cr_llm):
    """Customer history runs after Data Entry provides periods for the shared valuation-date fallback."""
    from ppa.agents.customer_relationships.coverage import revenue_coverage
    d = "cr-alone"
    store.create_deal(DealMeta(id=d, name="Synthetic", client="client-cr-alone", base_unit="INR_mn"))
    add_local_file(d, customer_files["per_sheet"], role="customer_list")          # in crore; the deal is in million
    st = _run(d)
    assert st.agents["customer_relationships"].status == "blocked"
    with store.edit(d) as s:
        s.financials.periods_actual = [f"FY{str(y)[2:]}A" for y in TOTAL]
    st = _run(d)
    assert st.agents["customer_relationships"].status == "done" and _cr(st)["years"] == sorted(TOTAL)
    assert revenue_coverage(st) == []
    with store.edit(d) as s:
        s.financials.historicals["revenue_from_operations"] = {
            "FY24A": Val(value=TOTAL[2024] * LAKH_TO_MN / 0.8, unit="INR_mn", status="filled", set_by="data_entry")}
    (only,) = revenue_coverage(store.load(d))
    assert only["year"] == 2024 and abs(only["share"] - 0.8) < 1e-6
    assert not [q for q in st.questions if "revenue in the financial statements" in q.text]


@pytest.mark.parametrize("m", [2, 4, 6])
def test_m_years_gives_m_minus_1_columns(customer_files, cr_llm, m):
    d = _deal(f"cr-y{m}")
    with store.edit(d) as st:
        st.financials.historicals["revenue_from_operations"] = {
            f"FY{str(y)[2:]}A": Val(value=11.0, unit="INR_mn", status="filled", set_by="data_entry")
            for y in range(2021, 2021 + m)}
    add_local_file(d, customer_files[f"years{m}"], role="customer_list")
    st = _run(d)
    cr = _cr(st)
    assert cr["years"] == list(range(2021, 2021 + m))
    assert len(cr["lost"]) == len(cr["new"]) == m - 1
    out = store.deal_dir(d) / "m.xlsx"
    attrition_cr.export_model(st, store.upload_dir(d), out, None)
    from openpyxl import load_workbook
    ws = load_workbook(out)["Attrition"]
    lay = attrition_cr.Layout(100, m)
    for start in (lay.lost(1), lay.new(1), lay.exist(1)):
        cols = [c for c in range(start, start + m + 2) if isinstance(ws.cell(11, c).value, str)]
        run = 0
        while start + run in cols:
            run += 1
        assert run == m - 1
    assert next(c for c in ("cr:block_widths",) if True) and \
        next(x for x in cr["checks"] if x["id"] == "cr:block_widths")["status"] == "pass"


def test_raw_copy_and_exchange_logs(customer_files, cr_llm):
    d = _deal("cr-raw")
    rec = add_local_file(d, customer_files["wide"], role="customer_list")
    st = _run(d)
    runs = sorted(p for p in store.deal_dir(d).iterdir() if p.is_dir() and (p / "raw").exists())
    raw = runs[-1] / "raw" / "customers" / rec.name
    assert raw.read_bytes() == customer_files["wide"].read_bytes()
    side = json.loads((raw.parent / (rec.name + ".json")).read_text(encoding="utf-8"))
    assert side["sha256"] == hashlib.sha256(raw.read_bytes()).hexdigest()
    ex = list((runs[-1] / "llm" / "customer_relationships").rglob("exchanges/*.json"))
    assert ex, "the pair judgement exchange is logged verbatim"
    body = json.loads(ex[0].read_text(encoding="utf-8"))
    assert body["system_prompt"] and body["prompt"] and body["raw_text"]


def test_forced_model_failure_blocks(customer_files, monkeypatch):
    from ppa.llm import provider as llm_provider

    def fail(req):
        if req.agent == "customer_relationships":
            raise llm_provider.LLMError("usage limit reached")
        raise llm_provider.LLMError("no recording")
    mock = llm_provider.MockProvider(fail)
    monkeypatch.setattr(llm_provider, "get_provider", lambda name=None: mock)
    d = _deal("cr-fail")
    add_local_file(d, customer_files["wide"], role="customer_list")
    st = _run(d)
    # the customer list is still written (pairs offered to the consultant), so the agent is done, with a question
    assert st.agents["customer_relationships"].status == "done"
    assert any("failed" in n for n in st.agents["customer_relationships"].notes)
    assert any(":model_failed:" in q.id and not q.answer for q in st.questions)
    # the pairs the model should have judged are offered to the consultant instead
    # (3 typo pairs billed together, the Paints / Prints trap, and two invented filler names one letter apart
    # that the wider blocking now compares)
    assert sum(1 for m in _cr(st)["merge_map"] if m.get("model") == "not available") == 5
    runs = sorted(p for p in store.deal_dir(d).iterdir() if p.is_dir() and (p / "llm").exists())
    ex = list((runs[-1] / "llm").rglob("exchanges/*.json"))
    assert ex and all(json.loads(p.read_text(encoding="utf-8"))["error"] for p in ex)


def test_no_customer_file_blocks(cr_llm):
    d = _deal("cr-none")
    st = _run(d)
    assert st.agents["customer_relationships"].status == "blocked"
    assert any(":no_customer_file" in q.id and not q.answer for q in st.questions)


def test_formula_injection_names_written_as_text(cr_llm, tmp_path):
    from openpyxl import Workbook, load_workbook
    p = tmp_path / "inject.xlsx"
    wb = Workbook()
    ws = wb.active
    ws.append(["Customer", "FY21", "FY22"])
    ws.append(["placeholder", 10, 10])
    ws["A2"].value, ws["A2"].data_type = '=HYPERLINK("http://x","y")', "s"   # text in the client file
    ws.append(["Wild*Card Traders", 10, 0])
    ws.append(["WildXCard Traders", 5, 5])
    ws.append(["Plain Customer", 1, 1])
    wb.save(p)
    d = _deal("cr-inj")
    with store.edit(d) as st:
        st.financials.historicals["revenue_from_operations"] = {
            "FY21A": Val(value=2.6, unit="INR_mn", status="filled", set_by="data_entry"),
            "FY22A": Val(value=1.6, unit="INR_mn", status="filled", set_by="data_entry")}
    add_local_file(d, p, role="customer_list")
    st = _run(d)
    out = tmp_path / "m.xlsx"
    attrition_cr.export_model(st, store.upload_dir(d), out, None)
    ws = load_workbook(out)["Attrition"]
    names = [ws.cell(r, 2).value for r in range(11, 15)]
    assert all(isinstance(n, str) and not n.startswith("=") for n in names)
    assert "*" not in "".join(names)
    # the wildcard name does not pull the other customer's revenue into its merged figure
    c = calc.Calc(load_workbook(out))
    lay = attrition_cr.Layout(100, 2)
    merged = [c.value("Attrition", r, lay.merged(0)) for r in range(11, 15)]
    assert abs(merged[1] - 10) < 1e-9 and abs(merged[2] - 5) < 1e-9      # no unit stated: the deal's unit
    assert abs(sum(merged) - sum(c.value("Attrition", r, lay.raw(0)) for r in range(11, 15))) < 1e-9


def test_data_entry_still_uses_the_fsa_template(monkeypatch):
    from ppa import config
    from ppa.excel import writer
    from ppa.state.models import DealState
    monkeypatch.setattr(writer, "REPO_TEMPLATES", config.ROOT / "templates")
    state = DealState(deal=DealMeta(id="x", name="x"))
    p = writer._resolve_template(state, config.DATA_DIR / "uploads" / "x")
    assert p.name == "GT_FSA_Template.xlsx"


def test_full_run_with_data_entry_writes_model_file(customer_files, cr_llm, monkeypatch):
    """Fallback route: Data Entry's output.xlsx stays as it was; model.xlsx is the full template with Data
    Entry's Master Data and FSA cells copied in, and Attrition filled."""
    from openpyxl import load_workbook
    from ppa import config
    from ppa.excel import writer
    from conftest import load_into_deal
    monkeypatch.setattr(writer, "REPO_TEMPLATES", config.ROOT / "templates")    # GT's FSA template, as live
    d = "cr-full"
    store.create_deal(DealMeta(id=d, name="Acme", client="acme-test", base_unit="INR_mn"))
    load_into_deal(d, "acme_minimal")
    add_local_file(d, customer_files["wide"], role="customer_list")
    st = runner.run_all(d)
    assert st.agents["data_entry"].status == "done"
    assert st.agents["customer_relationships"].status == "done"
    assert st.output_report["model"]["path"] and st.output_report["model"]["attrition"]
    for q in st.questions:
        if q.agent == "customer_relationships" and not q.answer:
            runner.answer_question(d, q.id, q.options[0] if q.options else "Checked; continue")
    st = runner.run_agent(d, "customer_relationships")
    assert st.agents["customer_relationships"].status == "done"
    model = st.output_report["model"]
    assert model["template"] == "GT_PPA_Model_Template.xlsx" and model["attrition"]["years"] == 4
    assert model["fsa_copied"]["FSA-PL"] > 0 and model["fsa_copied"]["FSA -BS"] > 0
    out = load_workbook(store.deal_dir(d) / st.output_workbook)
    assert "Attrition" not in out.sheetnames                             # Data Entry's file is unchanged
    mwb = load_workbook(store.deal_dir(d) / model["path"])
    assert "Master Data" in mwb.sheetnames and "CR" in mwb.sheetnames
    for sheet in ("FSA-PL", "FSA -BS"):
        for row in out[sheet].iter_rows():
            for c in row:
                if c.row > 4 and c.value is not None:                    # A1:A4 are the model's header links
                    assert mwb[sheet][c.coordinate].value == c.value, (sheet, c.coordinate)
    assert mwb["FSA-PL"]["A1"].value == "=Inputs!A2"
    assert mwb.calculation.iterate and mwb.calculation.iterateCount == 100
    md_out, md_model = out["Master Data"], mwb["Master Data"]
    assert [[c.value for c in r] for r in md_out.iter_rows()] == [[c.value for c in r] for r in md_model.iter_rows()]


def test_copy_refuses_when_fsa_rows_differ():
    from openpyxl import load_workbook
    tpl = load_workbook(attrition_cr.MODEL_TEMPLATE)
    base = load_workbook(attrition_cr.MODEL_TEMPLATE)
    base["FSA-PL"].insert_rows(13)                                       # a row inserted in the FSA tab
    n, why = attrition_cr.copy_changed_cells(base["FSA-PL"], base["FSA-PL"], tpl["FSA-PL"])
    assert n == 0 and why and "row labels differ" in why


def test_branches_merge_and_confirmations_cannot_join_group_companies(cr_llm, tmp_path):
    """Branch and location suffixes of one customer merge automatically; a confirmed merge that would put a
    holding company and its subsidiary into one customer is refused."""
    from openpyxl import Workbook
    p = tmp_path / "cities.xlsx"
    wb = Workbook()
    ws = wb.active
    ws.append(["Customer", "FY21", "FY22"])
    ws.append(["Acme Logistics", 10, 10])
    ws.append(["Acme Logistics Pune", 10, 10])
    ws.append(["Acme Logistics Mumbai", 10, 10])
    ws.append(["Acme Logistics Holdings", 10, 0])
    ws.append(["Acme Logistix", 0, 10])
    wb.save(p)
    d = _deal("cr-cities")
    with store.edit(d) as st:
        st.financials.historicals["revenue_from_operations"] = {
            "FY21A": Val(value=4.0, unit="INR_mn", status="filled", set_by="data_entry"),
            "FY22A": Val(value=4.0, unit="INR_mn", status="filled", set_by="data_entry")}
    add_local_file(d, p, role="customer_list")
    st = _run(d)
    groups = _merged_view(st)
    assert any({"Acme Logistics", "Acme Logistics Pune", "Acme Logistics Mumbai"} <= g for g in groups.values())
    _answer_all_merges(d)
    st = _run(d)
    groups = _merged_view(st)
    assert not any({"Acme Logistics", "Acme Logistics Holdings"} <= g for g in groups.values())
