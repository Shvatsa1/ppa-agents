"""Agent specs vs implementation: the tracker is generated from these, so they must stay true."""
from openpyxl import load_workbook

from ppa.agents.registry import BUILT, all_agents
from ppa.agents.specs import SPECS, spec_by_name
from ppa.intake.classifier import classify_sheet
from ppa.orchestrator.graph import paths_overlap, stages
from ppa.tools import agent_tracker

EXTERNAL = ("files", "deal")


def test_every_agent_has_a_spec_and_built_agents_match_it():
    agents = all_agents()
    assert [a.name for a in agents] == [s.name for s in SPECS]
    assert len(agents) == 14
    for name, cls in BUILT.items():
        sp = spec_by_name()[name]
        assert sorted(cls.reads) == sorted(sp.reads), name
        assert sorted(cls.writes) == sorted(sp.writes), name


def test_spec_inputs_consistent_with_reads_and_producers():
    by = {a.name: a for a in all_agents()}
    for sp in SPECS:
        a = by[sp.name]
        assert set(sp.required) <= set(sp.reads), sp.name
        for x in sp.inputs:
            if x.path:
                assert any(paths_overlap(x.path, r) for r in a.reads), (sp.name, x.path)
            if x.source.startswith("agent:"):
                producer = by[x.source.split(":", 1)[1]]
                assert any(paths_overlap(x.path, w) for w in producer.writes), (sp.name, x.path, producer.name)
            if x.source.startswith("agent:") and x.path:      # "Required" means the runner blocks without it
                assert x.required == any(paths_overlap(x.path, r) for r in sp.required), (sp.name, x.path)
        # every read is explained by at least one input row
        for r in a.reads:
            assert any(x.path and paths_overlap(x.path, r) for x in sp.inputs), (sp.name, r)
        # every output row is under a declared write
        for o in sp.outputs:
            assert any(paths_overlap(o.path, w) for w in a.writes), (sp.name, o.path)


def test_every_internal_read_has_a_producer_and_no_double_writers():
    agents = all_agents()
    for a in agents:
        for r in a.reads:
            if r.split(".")[0] in EXTERNAL and r != "deal.valuation_date":
                continue
            assert any(paths_overlap(r, w) for b in agents if b is not a for w in b.writes), (a.name, r)
    writes = [(a.name, w) for a in agents for w in a.writes]
    for i, (n1, w1) in enumerate(writes):
        for n2, w2 in writes[i + 1:]:
            if n1 != n2:
                assert not paths_overlap(w1, w2), (n1, w1, n2, w2)


def test_stages():
    st = stages(all_agents())
    assert st["data_entry"] == st["spa_reader"] == st["customer_relationships"] == 1
    assert st["contributory_assets"] == st["comparables"] == 2
    assert st["identification"] == st["fair_value"] == 2
    assert st["customer_contracts"] == 2 and st["wacc"] == 3
    assert st["consideration_fv"] == 4
    assert st["dcf"] == 5
    assert st["dcf"] < st["rfr"] < st["mpeem"] < st["assembly"]
    assert st["customer_relationships"] < st["mpeem"]


def test_new_sheet_types():
    assert classify_sheet("Order Book", ["Customer", "Order value", "Unexecuted"], [])[0] == "order_book"
    assert classify_sheet("Headcount", ["Grade", "Designation", "Headcount"], [])[0] == "headcount"


def test_tracker_workbook(tmp_path):
    out = agent_tracker.build(tmp_path / "tracker.xlsx")
    wb = load_workbook(out)
    assert wb.sheetnames[:3] == ["Overview", "External Inputs", "IO Mapping"]
    assert len(wb.sheetnames) == 3 + len(SPECS)
    text = " ".join(str(c) for ws in wb for row in ws.iter_rows(values_only=True) for c in row if c)
    ext = " ".join(str(c) for row in wb["External Inputs"].iter_rows(values_only=True) for c in row if c)
    for src in ("Share purchase agreement", "Market data", "Deal documents", "Analyst judgement"):
        assert src in ext
    for section in ("1. Agent responsibilities", "2. Input requirements", "3. Output requirements",
                    "4. Data dependencies", "5. Inter-agent communication", "6. Validation and error handling",
                    "A. Workflow order", "C. Agent-to-agent handoffs", "G. Gaps"):
        assert section in text
    assert "Gap (derived)" not in text and "Overlap (derived)" not in text
