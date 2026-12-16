"""Model answers are paired to rows by number and label: a reply numbered from 0, or shifted by one, can never land
on the wrong row."""
from types import SimpleNamespace as NS

from ppa.agents.data_entry.agent import DataEntryAgent
from ppa.agents.data_entry.schema import MappingBatch
from ppa.intake.tables import SourceRow, SourceTable


class _Shifted:
    """Answers each row with the next row's line, numbered from 0, as a shifted reply would."""
    def __init__(self):
        self.calls = 0

    def complete(self, req):
        import re
        self.calls += 1
        rows = re.findall(r"^#(\d+) \| ([^|]+) \|", req.user_content, re.M)
        ids = {"Share capital": "share_capital", "Other equity": "reserves_and_surplus", "Trade payables": "trade_payables"}
        out = [{"row": int(n) - 1, "label": lab.strip(), "fsa_id": ids.get(lab.strip(), "unmapped"), "confidence": "high"}
               for n, lab in rows]
        return NS(data=MappingBatch.model_validate({"mappings": out}))


def test_zero_based_reply_pairs_by_label(tmp_path, monkeypatch):
    from ppa import config
    monkeypatch.setattr(config, "DATA_DIR", tmp_path)
    rows = [SourceRow(key=f"k{i}", label=lab, values={"FY25A": 1.0}, cells={}) for i, lab in
            enumerate(["Share capital", "Other equity", "Trade payables"])]
    t = SourceTable(file="f.pdf", sheet=None, page=1, orientation="columns", unit="INR_mn", unit_evidence=None,
                    periods=["FY25A"], rows=rows, classification="bs")
    llm = _Shifted()
    ctx = NS(llm=llm, llm_dir=lambda *a: tmp_path, log=lambda *a, **k: None)
    agent = DataEntryAgent()
    agent._rejected = set()
    got = agent._llm_map(ctx, t, rows, [], NS(deal=NS(client="c", id="d")))
    assert [g[0] for g in got] == ["share_capital", "reserves_and_surplus", "trade_payables"]
