"""Rows, sheets and names decided from content (Customer Attrition & CR agent).

Every file here is invented and built in the test. Labels are chosen so that no rule can work from them:
subtotals and pivot sheets carry names that do not say "total" or "summary", and a customer whose name
reads like a total must still be read.
"""
import csv

import pytest
from openpyxl import Workbook

from ppa.agents.customer_relationships import tools
from ppa.excel import attrition_cr as A
from ppa.intake import names as N
from ppa.intake.customers import read_customer_file
from ppa.orchestrator import runner
from ppa.state import store
from ppa.state.models import DealMeta, Val
from ppa.intake.uploads import add_local_file

YEARS = ["FY21", "FY22", "FY23"]
BLOCK_A = [("Quorra Metals", "Hill", [40, 42, 44]), ("Tessaly Foods", "Hill", [30, 0, 0]),
           ("Brindle Pumps Ltd", "Hill", [12.5, 13, 14.25])]
BLOCK_B = [("Ostrel Dyes", "Coast", [25, 26, 27]), ("Vannick Glass", "Coast", [0, 18, 19]),
           ("Total Harvest Agro", "Coast", [7, 8, 9])]          # a customer whose name starts with "Total"


def _sum(rows):
    return [round(sum(r[2][i] for r in rows), 6) for i in range(3)]


def _wide_with_pivot(path):
    wb = Workbook()
    ws = wb.active
    ws.title = "Ledger"
    ws.append(["Party wise sales 2020-21 to 2022-23"])
    ws.append([])
    ws.append(["Party", "Zone"] + YEARS)
    ws.append(["Hill parties"])                                         # heading, no figures
    for n, z, v in BLOCK_A:
        ws.append([n, z] + v)
    ws.append(["Hill parties (A)", None] + _sum(BLOCK_A))              # a subtotal not called a total
    ws.append([])
    ws.append(["Coast parties"])
    for n, z, v in BLOCK_B:
        ws.append([n, z] + v)
    ws.append(["Coast parties (B)", None] + _sum(BLOCK_B))
    ws.append(["A + B", None] + _sum(BLOCK_A + BLOCK_B))               # sum of the two subtotals
    ws.append(["Figures exclude taxes."])                              # footnote, no figures
    pv = wb.create_sheet("Zones")                                      # the same revenue by zone
    pv.append(["Zone"] + YEARS)
    pv.append(["Hill"] + _sum(BLOCK_A))
    pv.append(["Coast"] + _sum(BLOCK_B))
    pv.append(["All"] + _sum(BLOCK_A + BLOCK_B))
    wb.save(path)
    return path


def test_subtotals_headings_and_pivot_sheet_from_figures(tmp_path):
    r = read_customer_file(_wide_with_pivot(tmp_path / "w.xlsx"))
    names = [c.name for c in r.rows]
    assert names == [n for n, _, _ in BLOCK_A + BLOCK_B]                 # "Total Harvest Agro" is read
    assert {y: round(sum(c.values.get(y, 0) for c in r.rows), 6) for y in r.years} == \
        dict(zip([2021, 2022, 2023], _sum(BLOCK_A + BLOCK_B)))
    reasons = {d.label: d.reason for d in r.dropped}
    assert "sum of the 3 rows above" in reasons["Hill parties (A)"]
    assert "sum of the 6 rows above" in reasons["A + B"]                # everything above it
    assert "no figure" in reasons["Hill parties"] and "no figure" in reasons["Figures exclude taxes."]
    assert [x["sheet"] for x in r.sheets_excluded] == ["Zones"]
    assert "grouped by Zone" in r.sheets_excluded[0]["evidence"] and not r.sheets_excluded[0]["ambiguous"]
    assert not r.ambiguous


def test_a_total_looking_row_that_adds_up_to_nothing_is_kept_and_asked(tmp_path):
    wb = Workbook()
    ws = wb.active
    ws.append(["Customer"] + YEARS)
    for n, _, v in BLOCK_A:
        ws.append([n] + v)
    ws.append(["Grand Total", 5, 5, 5])                               # reads like a total, is not a sum
    ws.append([None, 3, 3, 3])                                         # figures with no name, not a sum
    wb.save(tmp_path / "a.xlsx")
    r = read_customer_file(tmp_path / "a.xlsx")
    assert "Grand Total" in [c.name for c in r.rows]
    assert sorted(a["default"] for a in r.ambiguous) == ["excluded", "kept"]
    assert len(r.held) == 1 and r.held[0].values == {2021: 3, 2022: 3, 2023: 3}


def test_segment_sheets_are_both_read_and_a_repeated_sheet_is_not(tmp_path):
    """Segments with different revenue are both read; an exact repeat of a sheet is not."""
    wb = Workbook()
    for title, rows in (("Domestic", BLOCK_A), ("Export", BLOCK_B), ("Domestic copy", BLOCK_A)):
        ws = wb.create_sheet(title)
        ws.append(["Customer"] + YEARS)
        for n, _, v in rows:
            ws.append([n] + v)
    wb.remove(wb["Sheet"])
    wb.save(tmp_path / "s.xlsx")
    r = read_customer_file(tmp_path / "s.xlsx")
    assert sorted(c.name for c in r.rows) == sorted(n for n, _, _ in BLOCK_A + BLOCK_B)
    assert [x["sheet"] for x in r.sheets_excluded] == ["Domestic copy"]
    assert "same customer and figures" in r.sheets_excluded[0]["evidence"]
    r2 = read_customer_file(tmp_path / "s.xlsx", include_sheets={"Domestic copy"})
    assert len(r2.rows) == 9


def test_long_layout_period_totals_and_customer_lines_without_a_period(tmp_path):
    p = tmp_path / "inv.csv"
    with p.open("w", newline="", encoding="utf-8") as fh:
        w = csv.writer(fh)
        w.writerow(["Month", "Year", "Party", "Bill No", "Amount"])
        grand = 0
        for mon, yr in (("Apr", 2021), ("May", 2021), ("Jan", 2022)):
            run = 0
            for party, amt in (("Halcyon Tiles", 500), ("Merrow Cables", 250), ("Halcyon Tiles", 250)):
                w.writerow([mon, yr, party, f"B{grand}", amt])
                run += amt
                grand += amt
            w.writerow([mon, yr, "Month", "", run])                   # a period total, period filled in
        w.writerow(["", "", "All parties", "", grand])                 # no period: cannot be placed in a year
    r = read_customer_file(p)
    assert sorted(c.name for c in r.rows) == ["Halcyon Tiles", "Merrow Cables"]
    tot = {c.name: c.values for c in r.rows}
    assert tot["Halcyon Tiles"] == {2022: 2250.0} and tot["Merrow Cables"] == {2022: 750.0}
    assert next(c for c in r.rows if c.name == "Halcyon Tiles").n_rows == 6
    assert sum(1 for d in r.dropped if "same period" in d.reason) == 3
    assert any("no month or year" in d.reason and "sum of the" in d.reason for d in r.dropped)


# ----------------------------------------------------------------------------- names
def test_spacing_abbreviations_and_locations_give_one_key():
    assert N.compact(N.normalise("Corvel Agro Chem Ltd")) == N.compact(N.normalise("Corvel Agrochem Limited"))
    assert N.normalise("Pemberly Intl. Traders") == N.normalise("Pemberly International Traders")
    assert N.location_split("Ransom Valves Ltd - Nagpur")[0] == "Ransom Valves Ltd"
    assert N.location_split("Ransom Valves Ltd (Bhosari Plant)")[0] == "Ransom Valves Ltd"
    assert N.location_split("Ransom Valves (India)") is None                   # a country is an entity
    assert N.location_split("Ransom Valves - Zeta") is None                    # unknown word: not assumed
    assert N.location_split("Ramesh Traders (HUF)") is None                    # another kind of party
    assert N.location_split("Lotus Clinic - Trust") is None
    assert N.normalise("Kiran Exports LLP") != N.normalise("Kiran Exports Pvt Ltd")  # different company forms


def E(name, values):
    return N.Entity(N.normalise(name), [name], values)


def test_pair_bands_from_evidence():
    y = lambda *v: dict(zip(range(2021, 2026), v))
    # a rename: revenue moves at a similar level between names sharing their first word -> model
    p = N.score_pair(E("Corvel Data Systems", y(100, 110, 0, 0, 0)), E("Corvel Digital Works", y(0, 0, 115, 120, 0)))
    assert p.band == "review"
    # two live customers, one name carrying a whole extra word -> not offered, no model call
    p = N.score_pair(E("Pellam Forge", y(5, 5, 5, 5, 5)), E("Pellam Forge Castings", y(6, 6, 6, 6, 6)))
    assert p.band == "ignore" and "different word" in p.reasons[-1]
    # initials -> model
    assert N.score_pair(E("PFC", y(1, 1, 0, 0, 0)), E("Pellam Forge Castings", y(0, 0, 1, 1, 1))).band == "review"
    # group companies stay excluded
    assert N.score_pair(E("Pellam Holdings", y(1, 1, 1, 1, 1)), E("Pellam", y(1, 1, 1, 1, 1))).band == "excluded"


# ----------------------------------------------------------------------------- precedent walk (D4)
def test_pending_upstream_follows_formulas_that_evaluate_to_zero():
    wb = Workbook()
    cr = wb.active
    cr.title = "CR"
    wb.create_sheet("DCF")
    wb.create_sheet("FSA-PL")
    cr["A1"] = "=B1/C1"              # C1 is a formula that is 0 because the FSA input is blank
    cr["B1"] = 5
    cr["C1"] = "='FSA-PL'!J15"
    cr["A2"] = "=B2/C2"              # C2 is 0 but traces to nothing blank: a real defect
    cr["B2"] = 5
    cr["C2"] = "=B2-5"
    values = {"CR": {(1, 1): "#DIV/0!", (1, 2): 5, (1, 3): 0, (2, 1): "#DIV/0!", (2, 2): 5, (2, 3): 0},
              "FSA-PL": {}, "DCF": {}}
    res = A.pending_upstream(wb, values, "CR")
    assert res["pending"] == ["A1"] and res["broken"] == ["A2"]


# ----------------------------------------------------------------------------- agent behaviour
def _deal(d, totals_mn):
    store.create_deal(DealMeta(id=d, name="Synthetic", client=f"client-{d}", base_unit="INR_mn"))
    with store.edit(d) as st:
        st.financials.historicals["revenue_from_operations"] = {
            f"FY{str(y)[2:]}A": Val(value=v, unit="INR_mn", status="filled", set_by="data_entry")
            for y, v in totals_mn.items()}
        st.supporting = {"customer_list": [], "missing": ["customer_list"]}
    return d


def _file(path, rows):
    wb = Workbook()
    ws = wb.active
    ws.append(["(Rs. in lakhs)"])
    ws.append(["Customer"] + YEARS)
    for n, v in rows:
        ws.append([n] + v)
    wb.save(path)
    return path


ROWS = [("Corvel Data Systems", [100, 110, 0]), ("Corvel Digital Works", [0, 0, 115]),
        ("Ransom Valves Ltd", [50, 50, 50]), ("Ransom Valves Ltd - Nagpur", [10, 10, 10]),
        ("Ransom Valves Ltd - Pune", [5, 5, 5]),
        ("Marisol Paint Works", [8, 9, 10]), ("Marisol Paint Wroks", [1, 0, 0])]
TOT_MN = {2021: 17.4, 2022: 18.4, 2023: 19.0}


def test_location_merges_canonical_name_and_cached_verdicts(tmp_path, monkeypatch):
    from ppa.llm import provider as llm_provider
    seen = []

    def reply(req):
        seen.append(req.user_content)
        return {"verdicts": [{"pair": i + 1, "verdict": "unsure", "reason": "x"}
                             for i in range(req.user_content.count("\n#") + 1)]}
    mock = llm_provider.MockProvider(reply)
    monkeypatch.setattr(llm_provider, "get_provider", lambda name=None: mock)
    d = _deal("cr-rules", TOT_MN)
    add_local_file(d, _file(tmp_path / "c.xlsx", ROWS), role="customer_list")
    st = runner.run_agent(d, "customer_relationships")
    cr = st.intangibles["customer_relationships"]
    into = {c["name_in_file"]: c["merge_into"] for c in cr["customers"]}
    # branches merge automatically into the base name
    assert into["Ransom Valves Ltd - Nagpur"] == into["Ransom Valves Ltd - Pune"] == "Ransom Valves Ltd"
    assert {m["status"] for m in cr["merge_map"] if "Ransom" in m["b"]} == {"auto_location"}
    # the pair the code could not settle went to the model with its revenue by year and evidence
    assert len(mock.calls) == 1 and "FY2021 10.00" in seen[0] and "revenue moves" in seen[0]
    # the misspelling with less revenue does not name the merged customer once confirmed
    q = next(q for q in st.questions if ":merge:" in q.id and "Marisol" in q.text)
    assert "“Marisol Paint Works”" in q.options[0]
    # a second run judges nothing again
    runner.run_agent(d, "customer_relationships")
    assert len(mock.calls) == 1
    assert tools.load_verdicts("client-cr-rules")


def test_tie_out_needs_an_explicit_option(tmp_path, cr_llm):
    d = _deal("cr-tie", {y: v * 1.2 for y, v in TOT_MN.items()})       # file 17% short every year
    add_local_file(d, _file(tmp_path / "c.xlsx", ROWS), role="customer_list")
    st = runner.run_agent(d, "customer_relationships")
    q = next(q for q in st.questions if ":tie_out:" in q.id)
    assert not q.blocking and q.options == ["The customer file is complete: accept the difference",
                                        "The customer file is incomplete: a complete file will be uploaded"]
    assert "lower" in q.text and "in every one of these years" in q.text
    assert "Ransom Valves Ltd - Nagpur" not in q.text                  # movers are merged customers
    runner.answer_question(d, q.id, "ok, go ahead")                    # free text: asked again
    st = runner.run_agent(d, "customer_relationships")
    assert st.agents["customer_relationships"].status == "done"        # a question never blocks
    q2 = next(q for q in st.questions if ":tie_out:" in q.id and not q.answer)
    runner.answer_question(d, q2.id, q2.options[0])
    st = runner.run_agent(d, "customer_relationships")
    assert not [q for q in st.questions if ":tie_out:" in q.id and not q.answer]


def test_invoice_register_with_customer_subtotals_sections_and_a_repeat_sheet(tmp_path):
    """An invoice register: invoice numbers carry fiscal years ("INV/2021-22/007") and a Year column holds
    years, so a data row must not be taken for a year header; the invoice column has more distinct values
    than the customer column but names no customer; customer subtotals and section totals have no period."""
    wb = Workbook()
    ws = wb.active
    ws.title = "Register"
    ws.append(["Sales register"])
    ws.append(["No", "Invoice No", "Customer Name", "Month", "Year", "Invoice Value"])
    data = {"Section one": [("Pyrite Gears", [("Apr", 2021, 300), ("Feb", 2022, 200), ("May", 2022, 250)]),
                            ("Quenby Mills", [("Jun", 2021, 120), ("Jul", 2022, 80)])],
            "Section two": [("Rookwell Tanks", [("Aug", 2021, 90), ("Jan", 2023, 60), ("Mar", 2023, 40)])]}
    n, grand = 0, 0
    year_totals = {}
    for sec, custs in data.items():
        ws.append([None, None, sec])
        sec_tot = 0
        for cust, invs in custs:
            run = 0
            for mon, yr, amt in invs:
                n += 1
                fy = yr + 1 if mon in ("Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec") else yr
                ws.append([n, f"INV/{fy - 1}-{str(fy)[2:]}/{n:03d}", cust, mon, yr, amt])
                run += amt
                year_totals.setdefault(cust, {}).setdefault(fy, 0)
                year_totals[cust][fy] += amt
            ws.append([None, None, f"{cust} subtotal", None, None, run])
            sec_tot += run
        ws.append([None, None, f"{sec} sum", None, None, sec_tot])
        grand += sec_tot
    ws.append([None, None, "All", None, None, grand])
    rep = wb.create_sheet("By year")
    rep.append(["Customer", "FY 2021-22", "FY 2022-23"])
    for cust, ys in year_totals.items():
        rep.append([cust, ys.get(2022, 0), ys.get(2023, 0)])
    wb.save(tmp_path / "reg.xlsx")
    r = read_customer_file(tmp_path / "reg.xlsx")
    assert r.layout == "long" and {c.name: c.values for c in r.rows} == year_totals
    assert [x["sheet"] for x in r.sheets_excluded] == ["By year"]
    nop = [d for d in r.dropped if "no month or year" in d.reason]
    assert len(nop) == 6 and all("equals the sum of the" in d.reason for d in nop) and not r.ambiguous


def test_prefix_words_and_transposed_letters_are_compared():
    y = lambda *v: dict(zip(range(2021, 2024), v))
    ents = [E("Shri Halvar Autoparts", y(5, 5, 0)), E("Halvar Auto Parts", y(0, 0, 5)),
            E("Marvoni Fasteners", y(5, 5, 0)), E("Mravoni Fasteners", y(0, 0, 5))]
    pairs = {(p.a, p.b): p.band for p in N.candidate_pairs(ents)}
    assert pairs[tuple(sorted((N.normalise("Shri Halvar Autoparts"), N.normalise("Halvar Auto Parts"))))] in ("suggest", "review")
    assert pairs[tuple(sorted((N.normalise("Marvoni Fasteners"), N.normalise("Mravoni Fasteners"))))] in ("suggest", "review")


# ----------------------------------------------------------------------------- found by the red-team pass
def _sheet(path, rows, header=("Customer", "FY22", "FY23", "FY24"), title="S"):
    wb = Workbook()
    ws = wb.active
    ws.title = title
    ws.append(list(header))
    for r in rows:
        ws.append(list(r))
    wb.save(path)
    return path


def test_round_figures_that_add_up_by_chance_are_customers(tmp_path):
    # a customer equal to the two above it, a customer equal to a customer plus a credit note
    r = read_customer_file(_sheet(tmp_path / "a.xlsx", [("Alder Mills", 12, 12, 12), ("Birch Tools", 12, 12, 12),
                                                         ("Cedar Works", 24, 24, 24)]))
    assert len(r.rows) == 3 and [a["default"] for a in r.ambiguous] == ["kept"]
    r = read_customer_file(_sheet(tmp_path / "b.xlsx", [("Alder Mills", 100, 120, 130),
                                                         ("Credit note - Alder Mills", -20, -20, -30),
                                                         ("Birch Tools", 80, 100, 100)]))
    assert len(r.rows) == 3
    # one sheet per year with round figures
    wb = Workbook()
    ws = wb.active
    ws.title = "FY2023"
    ws.append(["Customer", "Sales"])
    for n, v in (("Alder Mills", 50), ("Birch Tools", 50), ("Cedar Works", 100), ("Dune Labs", 300)):
        ws.append([n, v])
    wb.save(tmp_path / "c.xlsx")
    r = read_customer_file(tmp_path / "c.xlsx")
    assert sum(c.values[2023] for c in r.rows) == 500


def test_round_invoices_are_not_period_totals(tmp_path):
    p = tmp_path / "inv.csv"
    with p.open("w", newline="", encoding="utf-8") as fh:
        w = csv.writer(fh)
        w.writerow(["Invoice", "Date", "Customer", "Amount"])
        k = 0
        for mon in ("2023-04-15", "2023-05-15", "2023-06-15", "2023-07-15"):
            for cust, amt in (("Alder Mills", 5000), ("Birch Tools", 5000), ("Cedar Works", 10000)):
                k += 1
                w.writerow([f"I{k}", mon, cust, amt])
    r = read_customer_file(p)                                       # ISO dates read as dates
    assert {c.name: c.values for c in r.rows}["Cedar Works"] == {2024: 40000.0}


def test_quarter_sheets_and_equal_sized_segments_are_all_read(tmp_path):
    wb = Workbook()
    wb.remove(wb.active)
    for q in ("Q1 FY24", "Q2 FY24", "Q3 FY24", "Q4 FY24"):
        ws = wb.create_sheet(q)
        ws.append(["Customer", "Sales"])
        ws.append(["Retainer Client", 25])
    wb.save(tmp_path / "q.xlsx")
    r = read_customer_file(tmp_path / "q.xlsx")
    assert not r.sheets_excluded and r.rows[0].values == {2024: 100.0}
    wb = Workbook()
    wb.remove(wb.active)
    for t, rows in (("Domestic", [("Alder Mills", 100, 110), ("Birch Tools", 50, 60)]),
                    ("Export", [("Cedar Works", 120, 140), ("Dune Labs", 30, 30)])):
        ws = wb.create_sheet(t)
        ws.append(["Customer", "FY22", "FY23"])
        for row in rows:
            ws.append(list(row))
    wb.save(tmp_path / "seg.xlsx")
    r = read_customer_file(tmp_path / "seg.xlsx")
    assert len(r.rows) == 4 and not r.sheets_excluded
    assert [(a["sheet"], a["default"]) for a in r.ambiguous] == [("Export", "kept")]


def test_a_total_above_its_rows_is_not_read(tmp_path):
    r = read_customer_file(_sheet(tmp_path / "t.xlsx", [
        ("Northern accounts", 30, 33, 36), ("Alder Mills", 10, 11, 12), ("Birch Tools", 10, 11, 12),
        ("Cedar Works", 10, 11, 12), (None,), ("Southern accounts", 15, 16, 17), ("Dune Labs", 5, 5, 5),
        ("Elm Foods", 5, 6, 7), ("Fir Paints", 5, 5, 5)]))
    assert sorted(c.name for c in r.rows) == ["Alder Mills", "Birch Tools", "Cedar Works", "Dune Labs",
                                              "Elm Foods", "Fir Paints"]
    assert all("rows below it" in d.reason for d in r.dropped if d.label.endswith("accounts"))


def test_wide_reading_is_not_quadratic(tmp_path):
    import time
    rows = [(f"Customer {i:05d} Traders", (i * 7) % 97 + 1, (i * 11) % 89 + 1, (i * 13) % 83 + 1) for i in range(3000)]
    p = _sheet(tmp_path / "big.xlsx", rows + [("All", *[sum(r[k] for r in rows) for k in (1, 2, 3)])])
    t0 = time.time()
    r = read_customer_file(p)
    assert len(r.rows) == 3000 and time.time() - t0 < 20


def test_city_word_alone_and_other_kinds_of_party_never_merge(tmp_path, cr_llm):
    d = _deal("cr-red", {2022: 0.5, 2023: 0.5})
    rows = [("Hotel Pune", [10, 10]), ("Hotel Mumbai", [10, 10]), ("Kiran Exports LLP", [5, 5]),
            ("Kiran Exports Pvt Ltd", [5, 5]), ("Ramesh Traders", [3, 3]), ("Ramesh Traders (HUF)", [3, 3]),
            ("Orion Fabrics - Retail", [2, 2]), ("Orion Fabrics - Pharma", [2, 2])]
    wb = Workbook()
    ws = wb.active
    ws.append(["(Rs. in lakhs)"])
    ws.append(["Customer", "FY22", "FY23"])
    for n, v in rows:
        ws.append([n] + v)
    wb.save(tmp_path / "c.xlsx")
    add_local_file(d, tmp_path / "c.xlsx", role="customer_list")
    st = runner.run_agent(d, "customer_relationships")
    cr = st.intangibles["customer_relationships"]
    assert not [m for m in cr["merge_map"] if m["status"] in ("auto_exact", "auto_location")]
    assert all(not c["merge_into"] for c in cr["customers"])
    q = next((q for q in st.questions if ":merge:" in q.id), None)
    if q is not None:                                                  # a non-option answer does not merge
        runner.answer_question(d, q.id, "same? not sure")
        st = runner.run_agent(d, "customer_relationships")
        assert all(not c["merge_into"] for c in st.intangibles["customer_relationships"]["customers"])
