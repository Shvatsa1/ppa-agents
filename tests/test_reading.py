"""The table check: what each table is, whose it is, which columns hold money. Recorded answers, invented data."""
import re

import pytest
from openpyxl import Workbook

from ppa.intake.uploads import add_local_file
from ppa.llm import provider as llm_provider
from ppa.orchestrator import runner
from ppa.state import store
from ppa.state.models import DealMeta

PNL = [["Statement of profit and loss (INR mn)"], [None, "FY25", "FY26"], ["Revenue from operations", 100, 120],
       ["Cost of materials consumed", 60, 70], ["Profit before tax", 40, 50]]
PARTIES = [["Sales by party (INR mn)"], ["Party", "FY25", "FY26"], ["Alpha Traders", 60, 70], ["Beta Stores", 25, 30],
           ["Own unit, Plant 2", 9, 11], ["Gamma Mart", 15, 20]]
WIDE = [["Sales by party (INR mn)"], ["Party", "FY25 p", "FY25 q", "FY26 p", "FY26 q"],
        ["Alpha Traders", 900, 60, 950, 70], ["Beta Stores", 800, 25, 820, 30], ["Gamma Mart", 700, 15, 720, 20]]


def cols(**by):
    """cols(B="FY25", D=("quantity", "FY26")): what the model says of each column."""
    return [{"column": c, "measure": v[0] if isinstance(v, tuple) else "money",
             "period": v[1] if isinstance(v, tuple) else v} for c, v in by.items()]


def answer(content, quote, owner="target", **kw):
    kw.setdefault("columns", cols(B="FY25", C="FY26"))
    return {"content": content, "owner": owner, "row_is": "a line", "evidence": quote, "confidence": "high"} | kw


@pytest.fixture
def deal(tmp_path, monkeypatch):
    monkeypatch.setenv("PPA_TABLE_CHECK", "on")
    asked = []

    def make(sheets, readings, several=False, role="client_data", fail=False):
        def reply(req):
            names = re.findall(r"^## Table (\d+): sheet '([^']+)'", req.user_content, re.M)
            if names:
                asked.append(req)
                if fail:
                    raise llm_provider.LLMError("down")
                return {"several_companies": several,
                        "tables": [{"table": int(n)} | readings[s] for n, s in names]}
            rows = re.findall(r"^#(\d+) \| ([^|]+) \|", req.user_content, re.M)
            return {"mappings": [{"row": int(n), "fsa_id": "revenue_from_operations", "confidence": "high",
                                  "reasoning": "recorded"} for n, _ in rows]}
        monkeypatch.setattr(llm_provider, "get_provider", lambda name=None: llm_provider.MockProvider(reply))
        wb = Workbook()
        wb.remove(wb.active)
        for title, rows in sheets.items():
            ws = wb.create_sheet(title)
            for r in rows:
                ws.append(r)
        wb.save(tmp_path / "book.xlsx")
        store.create_deal(DealMeta(id="d", name="Example", base_unit="INR_mn"))
        add_local_file("d", tmp_path / "book.xlsx")
        with store.edit("d") as st:
            st.files[0].role, st.files[0].role_set_by, st.files[0].held = role, "user", False
        return asked
    return make


def _customers(state):
    return (state.intangibles.get("customer_relationships") or {})


def test_a_party_list_never_feeds_the_statements_and_is_asked_about_once(deal):
    asked = deal({"P&L": PNL, "Net sales": PARTIES},
                 {"P&L": answer("pnl", "Statement of profit and loss"),
                  "Net sales": answer("customer_revenue", "Sales by party", not_counted_rows=[5])})
    s = runner.run_agent("d", "data_entry")
    assert s.financials.historicals["revenue_from_operations"]["FY26A"].value == 120
    s = runner.run_agent("d", "customer_relationships")
    assert len(asked) == 1                                   # both agents act on the same stored answer
    text = str(_customers(s))
    assert "Gamma Mart" in text
    assert [d for d in _customers(s).get("dropped", []) if "Own unit" in str(d)] or "Own unit" not in text


def test_another_companys_statement_is_left_out(deal):
    deal({"P&L": PNL}, {"P&L": answer("pnl", "Statement of profit and loss", owner="other_company", entity="Bidder Co")})
    s = runner.run_agent("d", "data_entry")
    assert not s.financials.historicals
    assert any("belong to Bidder Co" in n for n in s.agents["data_entry"].notes)


def test_unclear_owner_is_held_until_answered(deal):
    deal({"P&L": PNL}, {"P&L": answer("pnl", "Statement of profit and loss", owner="not_stated")}, several=True)
    s = runner.run_agent("d", "data_entry")
    q = next(q for q in s.questions if "was not used" in q.text)
    assert not s.financials.historicals
    with store.edit("d") as st:
        next(x for x in st.questions if x.id == q.id).answer = q.options[0]
    s = runner.run_agent("d", "data_entry")
    assert s.financials.historicals["cogs"]["FY26A"].value == 70


def test_owner_not_named_in_a_one_company_file_is_used(deal):
    deal({"P&L": PNL}, {"P&L": answer("pnl", "Statement of profit and loss", owner="not_stated")})
    assert runner.run_agent("d", "data_entry").financials.historicals


def test_invented_evidence_is_held(deal):
    deal({"P&L": PNL}, {"P&L": answer("pnl", "audited accounts of the Target Company")})
    assert not runner.run_agent("d", "data_entry").financials.historicals


def test_a_list_called_a_statement_is_held(deal):
    deal({"P&L": PARTIES}, {"P&L": answer("pnl", "Sales by party")})
    assert not runner.run_agent("d", "data_entry").financials.historicals


def test_no_model_answer_means_no_figures_not_a_keyword_guess(deal):
    deal({"P&L": PNL}, {}, fail=True)
    s = runner.run_agent("d", "data_entry")
    assert not s.financials.historicals


def test_quantity_columns_named_by_the_model_are_skipped(deal):
    said = cols(B=("quantity", "FY25"), C="FY25", D=("quantity", "FY26"), E="FY26")
    deal({"Parties": WIDE}, {"Parties": answer("customer_revenue", "Sales by party", columns=said)}, role="customer_list")
    s = runner.run_agent("d", "customer_relationships")
    text = str(_customers(s))
    assert "70" in text and "950" not in text, (s.questions, s.agents.get("customer_relationships"))


def test_a_column_the_model_did_not_explain_holds_the_table(deal):
    deal({"P&L": PNL}, {"P&L": answer("pnl", "Statement of profit and loss", columns=cols(B="FY25"))})
    s = runner.run_agent("d", "data_entry")
    assert not s.financials.historicals and any("column C" in q.text for q in s.questions)


def test_a_customer_column_the_model_did_not_explain_holds_the_file(deal):
    deal({"Parties": PARTIES}, {"Parties": answer("customer_revenue", "Sales by party", columns=cols(B="FY25"))},
         role="customer_list")
    s = runner.run_agent("d", "customer_relationships")
    assert "Gamma Mart" not in str(_customers(s)) and any("column C" in q.text for q in s.questions)


def test_a_filename_tag_does_not_replace_the_check(deal):
    deal({"Parties": PARTIES}, {}, role="customer_list", fail=True)
    s = runner.run_agent("d", "customer_relationships")
    assert "Gamma Mart" not in str(_customers(s)) and any("could not be confirmed" in q.text for q in s.questions)


def test_net_and_gross_match_however_the_year_is_written():
    from ppa.intake.reading import Reading, TableReading, column_verdict
    r = Reading(reading=TableReading(table=1, **answer("customer_revenue", "x", columns=[
        {"column": "B", "measure": "money", "period": "FY25", "basis": "gross_of_tax"},
        {"column": "C", "measure": "money", "period": "2024-25", "basis": "net_of_tax"}])))
    assert column_verdict(r, {"B", "C"}) == ({"B"}, set())


def test_every_heading_is_shown_however_wide_the_sheet():
    from ppa.intake.reading import _sheet_text
    grid = [["Party"] + [f"M{i}" for i in range(1, 60)] + ["Year total"]] + [["A Co"] + [1] * 60 for _ in range(12)]
    text = _sheet_text("S", grid)
    assert "Year total" in text and "more cells to the right not shown" in text


def test_a_changed_model_is_asked_again(deal, monkeypatch):
    asked = deal({"P&L": PNL}, {"P&L": answer("pnl", "Statement of profit and loss")})
    runner.run_agent("d", "data_entry")
    runner.run_agent("d", "data_entry")
    assert len(asked) == 1
    monkeypatch.setenv("LLM_MODEL_MAPPING", "another-model")
    runner.run_agent("d", "data_entry")
    assert len(asked) == 2


def test_two_amount_columns_without_a_basis_are_asked_about(tmp_path, monkeypatch):
    from ppa.intake.customers import read_customer_file
    wb = Workbook()
    ws = wb.active
    for r in [["Party", "FY25", None, "FY26", None], [None, "Amount A", "Amount B", "Amount A", "Amount B"],
              ["Alpha Co", 118, 100, 130, 110], ["Beta Co", 59, 50, 65, 55], ["Gamma Co", 24, 20, 12, 10]]:
        ws.append(r)
    wb.save(tmp_path / "c.xlsx")
    read = read_customer_file(tmp_path / "c.xlsx")
    assert [x for _, x in read.amount_options] == [207, 175]
    assert read_customer_file(tmp_path / "c.xlsx", amount_column=1).rows[0].values == {2025: 100, 2026: 110}


def test_the_mapping_step_can_reject_a_table(deal, monkeypatch):
    from ppa.llm import provider
    deal({"P&L": PNL}, {})
    monkeypatch.setenv("PPA_TABLE_CHECK", "off")
    grid = PNL[:3] + [["Alpha Traders", 5, 6], ["Beta Stores", 7, 8]] + PNL[3:]
    wb = Workbook()
    for r in grid:
        wb.active.append(r)

    def reply(req):
        rows = re.findall(r"^#(\d+) \| ([^|]+) \|", req.user_content, re.M)
        return {"table_is": "not_a_statement", "mappings": [
            {"row": int(n), "fsa_id": "revenue_from_operations", "confidence": "high", "reasoning": "x"} for n, _ in rows]}
    monkeypatch.setattr(provider, "get_provider", lambda name=None: provider.MockProvider(reply))
    path = store.load("d").files[0].name
    from ppa import config
    wb.save(config.DATA_DIR / "uploads" / "d" / path)
    s = runner.run_agent("d", "data_entry")
    assert not s.financials.historicals and any("do not look like lines" in q.text for q in s.questions)


def _two_companies(tmp_path, monkeypatch, names, target="", acquirer=""):
    """One P&L per company, each in its own file, each read by the model as 'the company this file is about'."""
    monkeypatch.setenv("PPA_TABLE_CHECK", "on")

    def reply(req):
        if re.search(r"^## Table", req.user_content, re.M):
            who = next(n for n in names if n in req.user_content)
            return {"several_companies": False, "tables": [{"table": 1} | answer("pnl", "Statement of profit and loss", entity=who)]}
        rows = re.findall(r"^#(\d+) \| ([^|]+) \|", req.user_content, re.M)
        return {"mappings": [{"row": int(n), "fsa_id": "revenue_from_operations", "confidence": "high",
                              "reasoning": "recorded"} for n, _ in rows]}
    monkeypatch.setattr(llm_provider, "get_provider", lambda name=None: llm_provider.MockProvider(reply))
    store.create_deal(DealMeta(id="d", name="Example", base_unit="INR_mn", target=target, acquirer=acquirer))
    for i, n in enumerate(names):
        wb = Workbook()
        wb.active.title = "P&L"
        for r in [[n], PNL[0], PNL[1], ["Revenue from operations", 100 + 900 * i, 120 + 900 * i], *PNL[3:]]:
            wb.active.append(r)
        wb.save(tmp_path / f"file{i}.xlsx")
        add_local_file("d", tmp_path / f"file{i}.xlsx", role="client_data")
    with store.edit("d") as st:
        for f in st.files:
            f.role, f.role_set_by = "client_data", "user"
    return runner.run_agent("d", "data_entry")


def _revenue(s):
    return s.financials.historicals["revenue_from_operations"]["FY26A"].value


@pytest.mark.parametrize("target,acquirer", [("Orchid Paper", ""), ("ORM", "Banyan Global"), ("", "Banyan Global Ltd")])
def test_the_buyers_own_accounts_are_left_out(tmp_path, monkeypatch, target, acquirer):
    s = _two_companies(tmp_path, monkeypatch, ["Orchid Paper Mills Ltd".replace("Paper", "Rice") if target == "ORM"
                                               else "Orchid Paper Mills Ltd", "Banyan Global Limited"], target, acquirer)
    assert _revenue(s) == 120


def test_names_that_settle_nothing_are_asked_about_once_and_the_answer_is_used(tmp_path, monkeypatch):
    s = _two_companies(tmp_path, monkeypatch, ["Orchid Paper Mills Ltd", "Banyan Global Limited"], target="Project X")
    q = [q for q in s.questions if q.text == "Which company is the target?"]
    assert not s.financials.historicals and len(q) == 1
    assert q[0].options == ["Orchid Paper Mills Ltd", "Banyan Global Limited"]
    with store.edit("d") as st:
        next(x for x in st.questions if x.id == q[0].id).answer = "Orchid Paper Mills Ltd"
    assert _revenue(runner.run_agent("d", "data_entry")) == 120


def test_only_the_buyers_file_is_held_not_used(tmp_path, monkeypatch):
    s = _two_companies(tmp_path, monkeypatch, ["Banyan Global Limited"], "Orchid", "Banyan Global")
    assert not s.financials.historicals and any("Is it the target's own?" in q.text for q in s.questions)


def test_one_company_is_used_whatever_the_deal_is_called(tmp_path, monkeypatch):
    s = _two_companies(tmp_path, monkeypatch, ["Orchid Paper Mills Ltd"], "Project X")
    assert _revenue(s) == 120 and any("assumed to be the target's" in n for n in s.agents["data_entry"].notes)


@pytest.mark.parametrize("printed,typed,score", [
    ("Acme Paper Ltd", "ACME Paper Private Limited", 2), ("South Coast Rice Mills Ltd", "SCRM", 2), ("Acme Paper", "Acme", 1),
    ("Acme Holdings Ltd", "Acme", 0), ("Acme India Ltd", "Acme UK Ltd", 0), ("Acme Ltd and its subsidiaries", "Acme", 2),
    ("Acme", "Acme Paper", 0), ("Acme Ltd", "", 0)])
def test_company_names_match_only_when_clear(printed, typed, score):
    from ppa.intake.reading import _match
    assert _match(printed, typed) == score


def test_a_company_the_text_does_not_print_is_not_believed():
    from ppa.intake.reading import _printed
    assert _printed("Orchid Ltd.", "Accounts of ORCHID LTD for 2025") and not _printed("Banyan", "Accounts of Orchid")


def test_year_heading_over_quantity_and_value_survives_dropping_the_quantity(tmp_path):
    from openpyxl import Workbook

    from ppa.intake.customers import read_customer_file
    wb = Workbook()
    ws = wb.active
    ws.append(["Code", "Party", "FY 2022-23", None, "FY 2023-24", None])
    ws.append([None, None, "Qty", "Value", "Qty", "Value"])
    for i in range(1, 7):
        ws.append([f"C{i}", f"Party {chr(64 + i)} Traders", 900 + i, 10.5 * i, 950 + i, 11.5 * i])
    path = tmp_path / "parties.xlsx"
    wb.save(path)
    read = read_customer_file(path, skip_columns={ws.title: {2, 4}})
    assert read.years == [2023, 2024]
    assert read.rows[0].values == {2023: 10.5, 2024: 11.5}


def test_exceptional_gain_is_not_taken_as_a_cost():
    from types import SimpleNamespace as N

    from ppa.agents.data_entry.agent import DataEntryAgent
    rows = [N(key="a", label="Profit before exceptional items and tax", values={"FY24A": 500.0}),
            N(key="b", label="Profit on sale of land", values={"FY24A": 80.0}),
            N(key="c", label="Profit before tax", values={"FY24A": 580.0})]
    flips = DataEntryAgent._sign_flips(N(rows=rows), {"b": N(fsa_id="exceptional_items"), "c": N(fsa_id="pbt")})
    assert flips["id:exceptional_items"] is True
    rows[2].values = {"FY24A": 420.0}
    assert DataEntryAgent._sign_flips(N(rows=rows), {"b": N(fsa_id="exceptional_items"), "c": N(fsa_id="pbt")}
                                      )["id:exceptional_items"] is False


def test_a_total_of_costs_does_not_add_the_net_sales_line_above():
    from types import SimpleNamespace as N

    from ppa.intake import reconcile
    def row(key, label, a, b):
        return N(key=key, label=label, values={"FY24A": a, "FY25A": b}, heading="")
    rows = [row("1", "Boxes", 60.0, 70.0), row("2", "Paper", 40.0, 50.0), row("3", "Net sales", 100.0, 120.0),
            row("4", "Pulp", 30.0, 33.0), row("5", "Power", 20.0, 21.0), row("6", "Total running cost", 50.0, 54.0)]
    assert [c.status for c in reconcile.source_arithmetic(N(rows=rows, where="plan"), 0.5)] == ["pass"]
