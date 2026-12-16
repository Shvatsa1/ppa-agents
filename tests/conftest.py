import json
import re
import shutil
from pathlib import Path

import pytest

from ppa import config
from ppa.llm import provider as llm_provider
from ppa.orchestrator import runner

ROOT = Path(__file__).resolve().parents[1]
FIXTURES = ROOT / "fixtures" / "synthetic"


@pytest.fixture(autouse=True)
def tmp_data_dir(tmp_path, monkeypatch):
    """Every test gets its own empty data/ and local/ so nothing touches real deal folders or the
    real client mapping memory, and the model defaults to a mock (never a paid call)."""
    monkeypatch.setattr(config, "DATA_DIR", tmp_path / "data")
    monkeypatch.setattr(config, "LOCAL_DIR", tmp_path / "local")
    from ppa.excel import writer
    monkeypatch.setattr(writer, "REPO_TEMPLATES", tmp_path / "templates")   # tests opt in explicitly
    monkeypatch.setenv("LLM_PROVIDER", "mock")
    # most tests record mapping answers only; tests/test_reading.py turns the table check on
    monkeypatch.setenv("PPA_TABLE_CHECK", "off")
    # The product default rebuilds the model after every agent. Graph tests opt out; test_contributions
    # calls write_model itself.
    monkeypatch.setenv("EXPORT_EACH_STEP", "false")
    yield tmp_path / "data"
    # a run started from the UI works in the background: let it finish while data/ is still the test's own,
    # or it would write its last files into the real data folder
    for t in list(runner._active.values()):
        t.join(timeout=60)


@pytest.fixture(scope="session", autouse=True)
def synthetic_fixtures():
    """Fixtures are committed; regenerate them if missing (e.g. a fresh checkout without them)."""
    if not (FIXTURES / "acme_full" / "Acme_SPA.pdf").exists():
        from ppa.tools.make_synthetic import main
        main(["--out", str(FIXTURES)])
    return FIXTURES


# ---------------------------------------------------------------------------- recorded model answers
MAPPING_ANSWERS = {
    # notes to accounts (fresh case)
    "interest on term loans": ("finance_costs", "high"),
    "interest on working capital loans": ("finance_costs", "high"),
    "bank charges": ("finance_costs", "high"),
    "outstanding for more than six months": ("trade_receivables", "high"),
    "others": ("trade_receivables", "high"),
    "interest accrued on deposits": ("other_current_assets", "medium"),
    "export incentives receivable": ("other_current_assets", "medium"),   # what the model answered on the live run (cassette)
    "changes in inventories of fg & wip": ("cogs", "high"),
    "capital expenditure": ("ignore", "medium"),
    "total income": ("unmapped", "medium"),
    "total expenses": ("unmapped", "medium"),
}


def _mapping_reply(req):
    rows = re.findall(r"^#(\d+) \| ([^|]+) \|", req.user_content, re.M)
    out = []
    for n, label in rows:
        fid, conf = MAPPING_ANSWERS.get(label.strip().lower(), ("unmapped", "low"))
        out.append({"row": int(n), "fsa_id": fid, "confidence": conf, "reasoning": "recorded answer"})
    return {"mappings": out}


SPA_REPLY = {
    "buyer": "Zenith Holdings Inc", "sellers": ["R. Example", "S. Specimen"], "target": "Acme Components Pvt Ltd",
    "signing_date": {"iso": "2024-06-20", "cite": {"clause": None, "page": 1,
                     "quote": "This Share Purchase Agreement is made on 20 June 2024 (the Execution Date)"}},
    "closing_date": {"iso": "2024-07-15", "cite": {"clause": "1.1", "page": 1,
                     "quote": "Closing Date means 15 July 2024 or such other date as the Parties agree in writing."}},
    "pct_acquired_text": "100%",
    "pct_cite": {"clause": "1.1", "page": 1, "quote": "representing 100% of its"},
    "price_mechanism": "completion_accounts",
    "components": [
        {"type": "cash_at_close", "description": "Closing Payment in cash", "amount_text": "INR 1,250,000,000",
         "cite": {"clause": "3.2", "page": 2, "quote": "INR 1,250,000,000 (Indian Rupees one hundred and twenty five crore) in cash"}},
        {"type": "deferred", "description": "Deferred Consideration", "amount_text": "INR 150,000,000",
         "timing": "12 months after Closing",
         "cite": {"clause": "3.3", "page": 2, "quote": "The Purchaser shall pay to the Sellers INR 150,000,000 on the"}},
        {"type": "contingent_earnout", "description": "Earn-out on FY26 EBITDA", "amount_text": "INR 200,000,000",
         "amount_is_maximum": True, "conditions": "FY26 EBITDA >= INR 320,000,000, linear to INR 380,000,000",
         "cite": {"clause": "3.4", "page": 2, "quote": "an additional amount of up to INR 200,000,000"}},
        {"type": "escrow_holdback", "description": "Escrow out of Closing Payment", "amount_text": "INR 125,000,000",
         "part_of_component": "cash_at_close",
         "cite": {"clause": "3.5", "page": 2, "quote": "Out of the Closing Payment, INR 125,000,000 shall be deposited"}},
    ],
    "adjustments": [{"kind": "working_capital", "description": "Rupee for rupee vs Target Working Capital",
                     "cite": {"clause": "4.1", "page": 2, "quote": "which Closing Working Capital exceeds (or falls short of) Target Working Capital."}}],
    "non_compete": [{"who": "Each Seller", "duration_text": "three (3) years", "scope": "India",
                     "cite": {"clause": "9.1", "page": 3, "quote": "Each Seller undertakes that for a period of three (3) years"}}],
    "open_points": ["FY26 EBITDA is defined in Schedule 4, which is not attached."],
}


def recorded_reply(req):
    if req.agent == "data_entry":
        return _mapping_reply(req)
    if req.agent == "spa_reader":
        return SPA_REPLY
    raise llm_provider.LLMError("no recording")


@pytest.fixture
def recorded_llm(monkeypatch):
    mock = llm_provider.MockProvider(recorded_reply)
    monkeypatch.setattr(llm_provider, "get_provider", lambda name=None: mock)
    return mock


def load_into_deal(deal_id: str, folder: str, only: list[str] | None = None):
    from ppa.intake.uploads import add_local_file
    for f in sorted((FIXTURES / folder).iterdir()):
        if only is None or f.name in only:
            add_local_file(deal_id, f)


def client_link(wb, v):
    """A Master Data figure: typed, or a link to client cells (='C1 P&L'!D16*'Client Files'!$G$6-'C2 ...'!B4).
    Read here with a plain pattern, not with ppa/excel/calc.py, so the two check each other."""
    if not (isinstance(v, str) and v.startswith("=")):
        return v
    term = re.compile(r"([+-]?)'((?:[^']|'')+)'!([A-Z]+\d+)(?:\*'((?:[^']|'')+)'!\$G\$(\d+))?")
    total, pos = 0.0, 1
    while pos < len(v):
        m = term.match(v, pos)
        assert m, f"not a client link: {v}"
        x = wb[m.group(2).replace("''", "'")][m.group(3)].value
        assert isinstance(x, (int, float)), f"{m.group(2)}!{m.group(3)} holds {x!r}"
        if m.group(4):
            f = str(wb[m.group(4)][f"G{m.group(5)}"].value)
            a, b = f.lstrip("=").split("/")
            x = x * float(a) / float(b)
        total += -x if m.group(1) == "-" else x
        pos = m.end()
    return total


def linked_value(wb, sheet: str, coord: str):
    """Evaluate an FSA input cell: a number, or a SUMIFS link into the Master Data sheet."""
    import re
    from openpyxl.utils import column_index_from_string as ci
    v = wb[sheet][coord].value
    m = re.match(r"=SUMIFS\('([^']+)'!\$([A-Z]+)\$(\d+):\$[A-Z]+\$(\d+),'[^']+'!\$E\$\d+:\$E\$\d+,\"(.*)\"\)$", str(v))
    if not m:
        return v
    md, col, r0, r1, key = wb[m.group(1)], ci(m.group(2)), int(m.group(3)), int(m.group(4)), m.group(5).lower()
    from ppa.excel.calc import Calc
    calc = Calc(wb)
    return round(sum(calc.value(md.title, r, col) or 0 for r in range(r0, min(r1, md.max_row) + 1)
                     if str(md.cell(r, 5).value or "").lower() == key), 6)


# ---------------------------------------------------------------------------- customer attrition fixtures
@pytest.fixture(scope="session")
def customer_files(tmp_path_factory):
    """Synthetic customer revenue files, generated per test session (never committed)."""
    import importlib.util
    spec = importlib.util.spec_from_file_location(
        "make_customer_files", ROOT / "tests" / "fixtures" / "customers" / "make_customer_files.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    files = mod.make_all(tmp_path_factory.mktemp("customers"))
    files["module"] = mod
    return files


# recorded judgements for the ambiguous name pairs (what a model answered for these invented names)
PAIR_ANSWERS = {
    frozenset({"Fenwick Hydraulics Ltd", "Fenwick Hydraulic Ltd"}): "same",
    frozenset({"Ostrava Glassworks", "Ostrava Glasswork"}): "same",
    frozenset({"Kilnworth Refractories", "Kilnworth Refractory"}): "same",
    frozenset({"Sterling Paints Pvt Ltd", "Sterling Prints Pvt Ltd"}): "different",
}


def cr_reply(req):
    if req.agent == "data_entry":
        return _mapping_reply(req)
    if req.agent == "customer_relationships" and req.purpose.startswith("pairs"):
        out = []
        for n, a, b in re.findall(r"^#(\d+) \| ([^|]+) \| ([^|]+) \|", req.user_content, re.M):
            v = PAIR_ANSWERS.get(frozenset({a.strip(), b.strip()}), "unsure")
            out.append({"pair": int(n), "verdict": v, "reason": "recorded answer"})
        return {"verdicts": out}
    raise llm_provider.LLMError("no recording")


@pytest.fixture
def cr_llm(monkeypatch):
    mock = llm_provider.MockProvider(cr_reply)
    monkeypatch.setattr(llm_provider, "get_provider", lambda name=None: mock)
    return mock
