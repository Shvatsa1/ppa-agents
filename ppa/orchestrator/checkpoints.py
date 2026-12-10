"""Where the LangGraph run checkpoints live.

One function, `saver()`, returns the checkpointer every graph run uses. Today:

* `sqlite` (default): `data/checkpoints.sqlite`, a local file beside the deal folders (gitignored with data/).
* `memory`: in-process only, for tests that do not need a file.

The seam for a hosted store (Cosmos DB, say) is this function: implement LangGraph's `BaseCheckpointSaver`
(`get_tuple`, `list`, `put`, `put_writes`) over that store and return it here for `PPA_CHECKPOINTER=<name>`.
Nothing else in the orchestrator knows which store is in use. A checkpoint holds the deal state and run
bookkeeping, never credentials.
"""
from __future__ import annotations

import sqlite3
import threading

from langgraph.checkpoint.base import BaseCheckpointSaver
from langgraph.checkpoint.memory import InMemorySaver

from ppa import config
from ppa.config import setting

_lock = threading.Lock()
_savers: dict[str, BaseCheckpointSaver] = {}


def saver() -> BaseCheckpointSaver:
    kind = (setting("PPA_CHECKPOINTER", "sqlite") or "sqlite").lower()
    if kind == "memory":
        key = "memory"
    elif kind == "sqlite":
        key = f"sqlite:{config.DATA_DIR / 'checkpoints.sqlite'}"
    else:
        raise ValueError(f"unknown PPA_CHECKPOINTER '{kind}' (sqlite | memory)")
    with _lock:
        if key not in _savers:
            if kind == "memory":
                _savers[key] = InMemorySaver()
            else:
                from langgraph.checkpoint.sqlite import SqliteSaver
                path = config.DATA_DIR / "checkpoints.sqlite"
                path.parent.mkdir(parents=True, exist_ok=True)
                # one connection shared by the run threads; SqliteSaver serialises access with its own lock
                _savers[key] = SqliteSaver(sqlite3.connect(str(path), check_same_thread=False))
        return _savers[key]
