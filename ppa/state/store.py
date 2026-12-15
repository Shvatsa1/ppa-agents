"""Filesystem store for deal state (no database in v1).

Layout under DATA_DIR (gitignored):
  runs/<deal_id>/state.json            latest state
  runs/<deal_id>/events.jsonl          append-only event log: the run log (not kept inside state.json)
  runs/<deal_id>/<run_ts>/state.json   snapshot after every agent step of that run
  runs/<deal_id>/<run_ts>/...          run outputs (output.xlsx, questions.json, llm/ call folders)
  uploads/<deal_id>/<file>             uploaded client files
"""
from __future__ import annotations

import json
import re
import threading
import uuid
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator

from ppa import config
from ppa.state.models import DealMeta, DealState, RunEvent

_lock = threading.RLock()


def data_dir() -> Path:
    return config.DATA_DIR


def deal_dir(deal_id: str) -> Path:
    return data_dir() / "runs" / _safe_id(deal_id)


def upload_dir(deal_id: str) -> Path:
    return data_dir() / "uploads" / _safe_id(deal_id)


def _safe_id(deal_id: str) -> str:
    if not re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,80}", deal_id):
        raise ValueError(f"invalid deal id: {deal_id!r}")
    return deal_id


def new_deal_id(name: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")[:40] or "deal"
    return f"{slug}-{uuid.uuid4().hex[:6]}"


def create_deal(meta: DealMeta) -> DealState:
    with _lock:
        d = deal_dir(meta.id)
        if (d / "state.json").exists():
            raise FileExistsError(meta.id)
        state = DealState(deal=meta)
        save(state)
        return state


def load(deal_id: str) -> DealState:
    with _lock:
        p = deal_dir(deal_id) / "state.json"
        return DealState.model_validate_json(p.read_text(encoding="utf-8"))


def save(state: DealState, snapshot_dir: Path | None = None) -> None:
    """Write latest state atomically; optionally also snapshot into a run folder."""
    with _lock:
        d = deal_dir(state.deal.id)
        d.mkdir(parents=True, exist_ok=True)
        payload = state.model_dump_json(indent=2)
        tmp = d / "state.json.tmp"
        tmp.write_text(payload, encoding="utf-8")
        tmp.replace(d / "state.json")
        if snapshot_dir is not None:
            snapshot_dir.mkdir(parents=True, exist_ok=True)
            (snapshot_dir / "state.json").write_text(payload, encoding="utf-8")


@contextmanager
def edit(deal_id: str, snapshot_dir: Path | None = None) -> Iterator[DealState]:
    """Load, let the caller mutate, save — under the store lock."""
    with _lock:
        state = load(deal_id)
        yield state
        save(state, snapshot_dir)


def log_event(state: DealState, event: RunEvent) -> None:
    """Append to the deal's run log, events.jsonl (append-only; shown in the UI's run log)."""
    with _lock:
        d = deal_dir(state.deal.id)
        d.mkdir(parents=True, exist_ok=True)
        with (d / "events.jsonl").open("a", encoding="utf-8") as fh:
            fh.write(event.model_dump_json() + "\n")


def run_log(deal_id: str, last: int | None = None) -> list[RunEvent]:
    """The deal's run log, oldest first (the last `last` events when given). A damaged line is skipped."""
    p = deal_dir(deal_id) / "events.jsonl"
    if not p.exists():
        return []
    with _lock:
        lines = p.read_text(encoding="utf-8").splitlines()
    out = []
    for line in lines[-last:] if last else lines:
        try:
            out.append(RunEvent.model_validate_json(line))
        except ValueError:
            continue
    return out


def list_deals() -> list[DealMeta]:
    root = data_dir() / "runs"
    if not root.exists():
        return []
    metas = []
    for p in sorted(root.glob("*/state.json")):
        try:
            metas.append(DealMeta.model_validate(json.loads(p.read_text(encoding="utf-8"))["deal"]))
        except Exception:  # a corrupt deal must not break the deals page
            continue
    return sorted(metas, key=lambda m: m.created_at, reverse=True)
