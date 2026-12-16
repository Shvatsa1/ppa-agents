"""Input and output stores (ppa/io.py): agents reach files only through these."""
import pytest

from ppa.agents.base import RunContext
from ppa.io import InputStore, LocalInputs, LocalOutputs, OutputStore


def test_run_context_defaults_to_local_folders(tmp_path):
    ctx = RunContext(deal_id="d", run_ts="r", run_dir=tmp_path / "run", upload_dir=tmp_path / "up")
    assert isinstance(ctx.inputs, InputStore) and isinstance(ctx.outputs, OutputStore)
    assert ctx.inputs.path("a.xlsx") == tmp_path / "up" / "a.xlsx"
    assert ctx.outputs.put("raw/x.bin", b"1") == "raw/x.bin" and (tmp_path / "run" / "raw" / "x.bin").read_bytes() == b"1"


def test_names_cannot_escape_their_folder(tmp_path):
    with pytest.raises(ValueError):
        LocalInputs(tmp_path).path("../secret.txt")
    with pytest.raises(ValueError):
        LocalOutputs(tmp_path / "run").put("../../x", b"")


def test_inputs_list_and_roles(tmp_path):
    (tmp_path / "a.csv").write_text("x")
    store = LocalInputs(tmp_path, {"a.csv": "customer_list"})
    assert store.list() == ["a.csv"] and store.role("a.csv") == "customer_list" and store.role("b") is None
