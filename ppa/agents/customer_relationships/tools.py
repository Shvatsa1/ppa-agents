"""Thin wrappers over the plain-Python tools the Customer Attrition & CR agent uses. No model calls here."""
from __future__ import annotations

import hashlib
import json
import re
import shutil
from pathlib import Path

from ppa import config
from ppa.intake import customers as customers_mod
from ppa.intake import names as names_mod
from ppa.excel import attrition_cr
from ppa.state.models import now_iso

read_customer_file = customers_mod.read_customer_file
read_with_guess = customers_mod.read_with_guess
preview_text = customers_mod.preview_text
infer_unit = customers_mod.infer_unit
normalise = names_mod.normalise
candidate_pairs = names_mod.candidate_pairs
python_stats = attrition_cr.python_stats


def save_raw(src: Path, run_dir: Path, original_name: str, sheets: list[str] | None, uploaded_at: str | None) -> Path:
    """Byte copy of a customer file plus a JSON sidecar, before anything parses it (root rule 12)."""
    dest_dir = run_dir / "raw" / "customers"
    dest_dir.mkdir(parents=True, exist_ok=True)
    dest = dest_dir / src.name
    shutil.copyfile(src, dest)
    digest = hashlib.sha256(dest.read_bytes()).hexdigest()
    sidecar = {"source_file": original_name, "stored_as": src.name, "sheets": sheets, "uploaded_at": uploaded_at,
               "copied_at": now_iso(), "sha256": digest, "format": src.suffix.lower().lstrip(".")}
    (dest_dir / (src.name + ".json")).write_text(json.dumps(sidecar, indent=1), encoding="utf-8")
    return dest


def merge_map_path(client: str) -> Path | None:
    safe = re.sub(r"[^a-z0-9_-]+", "-", (client or "").lower()).strip("-")
    return config.DATA_DIR / "clients" / safe / "merge_map.json" if safe else None


def load_merge_map(client: str) -> dict:
    p = merge_map_path(client)
    if p and p.exists():
        try:
            d = json.loads(p.read_text(encoding="utf-8"))
            return {"confirmed": [tuple(x) for x in d.get("confirmed", [])],
                    "rejected": [tuple(x) for x in d.get("rejected", [])]}
        except (OSError, ValueError):
            pass
    return {"confirmed": [], "rejected": []}


def save_merge_map(client: str, confirmed: set[tuple[str, str]], rejected: set[tuple[str, str]]) -> None:
    p = merge_map_path(client)
    if not p or not (confirmed or rejected):
        return
    cur = load_merge_map(client)
    new_c = {tuple(sorted(x)) for x in confirmed}
    new_r = {tuple(sorted(x)) for x in rejected}
    conf = ({tuple(sorted(x)) for x in cur["confirmed"]} - new_r) | new_c     # the latest answer wins
    rej = ({tuple(sorted(x)) for x in cur["rejected"]} - new_c) | new_r
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps({"confirmed": sorted(conf), "rejected": sorted(rej)}, indent=1), encoding="utf-8")


def file_digest(path: Path) -> str:
    """First 12 hex characters of the file's SHA-256: a question tied to a file is asked again for a new file."""
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()[:12]


def verdicts_path(client: str) -> Path | None:
    p = merge_map_path(client)
    return p.with_name("pair_verdicts.json") if p else None


def load_verdicts(client: str) -> dict[str, dict]:
    """The model's earlier verdicts for this client, keyed "<name key a>|<name key b>" (sorted keys), so the
    same pair is never sent to the model twice."""
    p = verdicts_path(client)
    if p and p.exists():
        try:
            d = json.loads(p.read_text(encoding="utf-8"))
            return d if isinstance(d, dict) else {}
        except (OSError, ValueError):
            pass
    return {}


def save_verdicts(client: str, fresh: dict[str, dict]) -> None:
    p = verdicts_path(client)
    if not p or not fresh:
        return
    cur = load_verdicts(client)
    cur.update({k: v | {"at": now_iso()} for k, v in fresh.items()})
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(cur, indent=1, sort_keys=True), encoding="utf-8")
