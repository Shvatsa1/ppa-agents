"""The deal state stays small enough to checkpoint: the run log lives in events.jsonl, not in state.json."""
import json

from ppa.orchestrator import runner
from ppa.state import store
from ppa.state.models import DealMeta, DealState, RunEvent
from conftest import load_into_deal

LIMIT = 1_000_000


def test_run_log_is_not_in_the_state_and_is_still_readable(tmp_data_dir):
    s = store.create_deal(DealMeta(id="sz", name="sz"))
    store.log_event(s, RunEvent(kind="info", message="hello"))
    assert "run_log" not in json.loads(s.model_dump_json())
    assert [e.message for e in store.run_log("sz")] == ["hello"]


def test_old_state_with_a_run_log_still_loads():
    raw = {"deal": {"id": "o", "name": "o"}, "run_log": [{"kind": "info", "message": "x"}]}
    assert DealState.model_validate(raw).deal.id == "o"


def test_full_synthetic_deal_state_is_under_a_megabyte(recorded_llm):
    store.create_deal(DealMeta(id="big", name="big"))
    load_into_deal("big", "acme_full")
    state = runner.run_all("big")
    size = len(state.model_dump_json().encode())
    assert state.agents["data_entry"].status == "done" and size < LIMIT, size
