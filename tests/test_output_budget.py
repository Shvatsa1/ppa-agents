"""One model reply stays under 4,000 output tokens: Data Entry maps a long table in bounded batches
(ppa/llm/budget.py). The bound is computed from the reply schema, so it holds for any table."""
import re

from ppa.agents.base import RunContext
from ppa.agents.data_entry.agent import DataEntryAgent
from ppa.agents.data_entry.schema import RowMapping
from ppa.intake.tables import SourceRow, SourceTable
from ppa.llm import budget, provider
from ppa.state.models import DealMeta, DealState


def test_estimated_reply_fits_the_budget():
    n = budget.items_per_call(RowMapping)
    assert n >= 10
    assert n * budget.item_tokens(RowMapping) + budget.ENVELOPE_TOKENS <= budget.OUTPUT_BUDGET_TOKENS


def test_batches_cover_every_item_once():
    items = list(range(100))
    parts = budget.batches(items, RowMapping)
    assert [x for p in parts for x in p] == items and max(len(p) for p in parts) <= budget.items_per_call(RowMapping)


def test_long_table_is_mapped_in_bounded_calls_with_rows_kept_in_order(tmp_path, monkeypatch):
    def reply(req):
        rows = re.findall(r"^#(\d+) \| ([^|]+) \|", req.user_content, re.M)
        return {"mappings": [{"row": int(i), "fsa_id": "unmapped", "confidence": "low",
                              "reasoning": label.strip()} for i, label in rows]}
    mock = provider.MockProvider(reply)
    rows = [SourceRow(key=f"k{i}", label=f"Line {i}", values={"FY24A": float(i)}, cells={}) for i in range(70)]
    table = SourceTable(file="f.xlsx", sheet="S", page=None, orientation="columns", unit=None, unit_evidence=None,
                        periods=["FY24A"], rows=rows, classification="pnl")
    ctx = RunContext(deal_id="d", run_ts="r", run_dir=tmp_path / "r", upload_dir=tmp_path / "u")
    ctx.llm = provider.LLMClient(mock)
    out = DataEntryAgent()._llm_map(ctx, table, rows, [], DealState(deal=DealMeta(id="d", name="d")))
    per = budget.items_per_call(RowMapping)
    assert len(mock.calls) == -(-70 // per)
    assert all(len(re.findall(r"^#\d+ \|", c.user_content, re.M)) <= per for c in mock.calls)
    assert [why for _, _, why, _ in out] == [f"Line {i}" for i in range(70)]
