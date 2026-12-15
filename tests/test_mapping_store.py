from types import SimpleNamespace

from ppa.agents.data_entry.agent import DataEntryAgent
from ppa.intake.tables import SourceRow, SourceTable
from ppa.state.models import DealMeta, DealState, Financials


class ReplyModel:
    def __init__(self, valid=True):
        self.calls = []
        self.valid = valid

    def complete(self, req):
        self.calls.append(req)
        fid = "revenue_from_operations" if self.valid else "made_up_line"
        return SimpleNamespace(data=SimpleNamespace(
            table_is="statement",
            mappings=[SimpleNamespace(row=1, fsa_id=fid, confidence="high", reasoning="Revenue line.")]))


class Ctx:
    def __init__(self, llm, tmp_path):
        self.llm = llm
        self.tmp_path = tmp_path

    def llm_dir(self, agent, call_id):
        path = self.tmp_path / agent / call_id
        path.mkdir(parents=True, exist_ok=True)
        return path


def _state(client="client-a"):
    return DealState(deal=DealMeta(id="mapping-store-test", name="Test", client=client), files=[],
                     financials=Financials())


def _table(label):
    row = SourceRow(key=f"sample.xlsx|Sheet1|A1", label=label, values={"FY25A": 10}, cells={"FY25A": "B1"})
    return SourceTable(file="sample.xlsx", sheet="Sheet1", page=None, orientation="columns", unit="INR_mn",
                       unit_evidence="INR million", periods=["FY25A"], rows=[row], classification="pnl")


def test_saved_answer_skips_model_and_new_label_calls_once(tmp_path):
    model = ReplyModel(); ctx = Ctx(model, tmp_path); state = _state()
    agent = DataEntryAgent(); notes = []; table = _table("Turnover")
    first = agent._llm_map(ctx, table, table.rows, notes, state, allowed_ids={"revenue_from_operations"})
    assert first[0][0] == "revenue_from_operations" and len(model.calls) == 1
    second = agent._llm_map(ctx, table, table.rows, notes, state, allowed_ids={"revenue_from_operations"})
    assert second == first and len(model.calls) == 1
    new = _table("Product sales")
    agent._llm_map(ctx, new, new.rows, notes, state, allowed_ids={"revenue_from_operations"})
    assert len(model.calls) == 2
    assert "Product sales" in model.calls[-1].user_content
    assert "Turnover" not in model.calls[-1].user_content


def test_invalid_reply_is_not_saved(tmp_path):
    model = ReplyModel(valid=False); ctx = Ctx(model, tmp_path); state = _state()
    agent = DataEntryAgent(); notes = []; table = _table("Turnover")
    agent._llm_map(ctx, table, table.rows, notes, state, allowed_ids={"revenue_from_operations"})
    agent._llm_map(ctx, table, table.rows, notes, state, allowed_ids={"revenue_from_operations"})
    assert len(model.calls) == 2
