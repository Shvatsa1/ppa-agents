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
    spaced = low.replace("_", " ").replace("-", " ")
    if kind == "excel" and re.search(r"\b(template|skeleton)\b", spaced):
        return "template"
    if re.search(r"\b(funds? flow|closing statement|completion statement|completion accounts|disclosure letter)\b",
                 spaced):
        return "deal_doc"
    if re.search(r"\b(capital ?iq|ciq|bloomberg|peers?|comparables|beta|risk free|erp|size premium)\b", spaced):
        return "market_data"
    if re.search(r"\b(order book|backlog|signed sows?|unexecuted)\b", spaced):
        return "order_book"
    if re.search(r"\b(headcount|employees?|payroll|ctc|staff(?:ing)? list)\b", spaced):
        return "headcount"
    if re.search(r"\b(tax due diligence|tdd|tax dd)\b", spaced):
        return "tax_report"
    if re.search(r"\b(information memorandum|\bim\b|company profile|pitch|overview)\b", spaced):
        return "business_profile"
    return "client_data"


def assign_role(name: str, kind: str, sheet_names: list[str], explicit: str | None = None) -> str:
    """Filename rules, then the model rule: an Excel file with a sheet named Inputs_v2.

    An explicit role, including one the consultant picked, is left as given. A file already
    recognised as the template stays a template.
    """
    if explicit:
        return explicit
    role = guess_role(name, kind)
    if kind == "excel" and "Inputs_v2" in sheet_names and role != "template":
        return "model"
    return role


def note_model_upload(state, rec, path: Path) -> None:
    """Record consultant edits where a re-uploaded model differs from the last export."""
    if rec.role != "model":
        return
    from ppa.excel.contributions import record_model_overrides
    from ppa.excel.model import latest_model_inputs
    record_model_overrides(state, path, latest_model_inputs(state.deal.id))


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
                                        size_bytes=dest.stat().st_size, role="other"))
    rec.role = assign_role(src.name, kind, [s.name for s in rec.sheets], explicit=role)
    rec.role_set_by = "user" if role else None
    with store.edit(deal_id) as state:
        state.files.append(rec)
        note_model_upload(state, rec, dest)
        store.log_event(state, RunEvent(kind="upload", message=rec.original_name,
                                        data={"kind": rec.kind, "role": rec.role}))
    return rec
