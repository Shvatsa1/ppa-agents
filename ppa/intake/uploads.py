"""Shared upload helpers: safe names, role guessing, registering a file on a deal."""
from __future__ import annotations

import re
import shutil
from pathlib import Path

from ppa.intake.profiler import kind_of, profile_file
from ppa.state import store
from ppa.state.models import FileRecord, RunEvent


def safe_name(name: str) -> str:
    base = Path(name).name
    stem, ext = Path(base).stem, Path(base).suffix.lower()
    stem = re.sub(r"[^A-Za-z0-9._ -]+", "_", stem).strip(" .") or "file"
    return f"{stem[:80]}{ext}"


def guess_role(name: str, kind: str) -> str:
    low = name.lower()
    if kind in ("pdf", "word", "html") and re.search(r"(\bspa\b|share purchase|share subscription|purchase agreement)",
                                                     low.replace("_", " ").replace("-", " ")):
        return "spa"
    spaced = low.replace("_", " ")
    if kind == "excel" and re.search(r"\b(template|skeleton)\b", spaced):
        return "template"
    if re.search(r"\b(funds? flow|closing statement|completion statement|completion accounts|disclosure letter)\b",
                 spaced):
        return "deal_doc"
    if re.search(r"\b(capital ?iq|ciq|bloomberg|peers?|comparables|beta|risk free|erp|size premium)\b", spaced):
        return "market_data"
    return "client_data"


def unique_dest(dest_dir: Path, name: str) -> Path:
    dest, i = dest_dir / name, 1
    while dest.exists():
        dest = dest_dir / f"{Path(name).stem} ({i}){Path(name).suffix}"
        i += 1
    return dest


def add_local_file(deal_id: str, src: Path, role: str | None = None) -> FileRecord:
    """Copy a file from disk into the deal's uploads and profile it (demo button, tests, CLI)."""
    dest_dir = store.upload_dir(deal_id)
    dest_dir.mkdir(parents=True, exist_ok=True)
    dest = unique_dest(dest_dir, safe_name(src.name))
    shutil.copyfile(src, dest)
    kind = kind_of(dest.name)
    rec = profile_file(dest, FileRecord(name=dest.name, original_name=src.name, kind=kind,
                                        size_bytes=dest.stat().st_size, role=role or guess_role(src.name, kind)))
    with store.edit(deal_id) as state:
        state.files.append(rec)
        store.log_event(state, RunEvent(kind="upload", message=rec.original_name,
                                        data={"kind": rec.kind, "role": rec.role}))
    return rec
