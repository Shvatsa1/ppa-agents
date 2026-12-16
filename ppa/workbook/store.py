"""Files of one case's workbook: base, edits, versions, who is editing. All writes replace the file whole."""
from __future__ import annotations

import json
import shutil
import threading
import time
from datetime import datetime, timezone
from pathlib import Path

from ppa.state import store as deals

LOCK_MINUTES = 10
_guard = threading.Lock()
_locks: dict[str, threading.RLock] = {}


def lock(deal_id: str) -> threading.RLock:
    with _guard:
        return _locks.setdefault(deal_id, threading.RLock())


def folder(deal_id: str) -> Path:
    return deals.deal_dir(deal_id) / "workbook"


def exists(deal_id: str) -> bool:
    return (folder(deal_id) / "base.xlsx").exists()


def building(deal_id: str) -> bool:
    """True until the first run has finished: agents are still filling the workbook."""
    return (folder(deal_id) / "building.json").exists()


def now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def read(deal_id: str, name: str, default=None):
    p = folder(deal_id) / name
    return json.loads(p.read_text(encoding="utf-8")) if p.exists() else default


def write(deal_id: str, name: str, data) -> None:
    p = folder(deal_id) / name
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(p.suffix + ".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=1, default=str), encoding="utf-8")
    tmp.replace(p)


def log(deal_id: str) -> list[dict]:
    p = folder(deal_id) / "edits.jsonl"
    return [json.loads(x) for x in p.read_text(encoding="utf-8").splitlines() if x.strip()] if p.exists() else []


def append(deal_id: str, record: dict) -> None:
    p = folder(deal_id) / "edits.jsonl"
    with p.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(record, ensure_ascii=False, default=str) + "\n")


def effective(records: list[dict]) -> tuple[list[dict], list[dict]]:
    """(edits in force, edits that can be redone)."""
    done: list[dict] = []
    undone: list[dict] = []
    for r in records:
        if r["type"] == "undo":
            if done:
                undone.append(done.pop())
        elif r["type"] == "redo":
            if undone:
                done.append(undone.pop())
        elif r["type"] == "drop":
            done = [d for d in done if d["id"] not in r["ids"]]
        else:
            done.append(r)
            undone = []
    return done, undone


def editor(deal_id: str) -> str | None:
    rec = read(deal_id, "lock.json")
    return rec["user"] if rec and time.time() - rec["at"] < LOCK_MINUTES * 60 else None


def take_lock(deal_id: str, user: str) -> None:
    write(deal_id, "lock.json", {"user": user, "at": time.time()})


def release_lock(deal_id: str) -> None:
    (folder(deal_id) / "lock.json").unlink(missing_ok=True)


def copy_in(src: Path, deal_id: str, name: str) -> None:
    folder(deal_id).mkdir(parents=True, exist_ok=True)
    tmp = folder(deal_id) / (name + ".tmp")
    shutil.copyfile(src, tmp)
    tmp.replace(folder(deal_id) / name)
