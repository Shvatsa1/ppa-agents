"""Pre-commit data guard (CLAUDE.md section 2.1).

Blocks staging of spreadsheet/PDF/Word files outside the allowed folders (synthetic fixtures,
public SPA filings, the agent tracker, GT's blank template), anything under
local/ or data/, and any staged text containing a term from local/denylist.txt (client, deal
and person names — one per line; that file is itself gitignored). Run by .githooks/pre-commit; enable with `git config core.hooksPath .githooks`.
"""
from __future__ import annotations

import io
import re
import subprocess
import sys
import zipfile
from pathlib import Path, PurePosixPath

BLOCKED_EXT = {".xlsx", ".xls", ".xlsm", ".csv", ".pdf", ".docx", ".doc", ".jpeg", ".jpg", ".png"}
# Data files may be committed only here: fictional fixtures, publicly filed SPAs, and the agent tracker
# (structure only, no client data) and GT's blank template (approved by GT; cleaned with
# ppa.tools.sanitize_template). Everything is still scanned against local/denylist.txt.
ALLOWED_DATA_PREFIXES = ("fixtures/synthetic/", "fixtures/public_spa/", "docs/tracker/", "templates/")
# Saved filings (e.g. an SPA from EDGAR) are HTML; only the app's own templates may be HTML.
HTML_EXT = {".htm", ".html"}
ALLOWED_HTML_PREFIX = "app/templates/"
BLOCKED_PREFIXES = ("local/", "data/", "Master SHeet refernce/")


def violations(paths: list[str]) -> list[str]:
    bad = []
    for raw in paths:
        p = raw.replace("\\", "/")
        if p.startswith(BLOCKED_PREFIXES):
            bad.append(f"{p}: files under local/ or data/ must never be committed")
        elif PurePosixPath(p).suffix.lower() in BLOCKED_EXT and not p.startswith(ALLOWED_DATA_PREFIXES):
            bad.append(f"{p}: data files are only allowed under {', '.join(ALLOWED_DATA_PREFIXES)}")
        elif PurePosixPath(p).suffix.lower() in HTML_EXT and not p.startswith((*ALLOWED_DATA_PREFIXES, ALLOWED_HTML_PREFIX)):
            bad.append(f"{p}: HTML documents are only allowed under {', '.join(ALLOWED_DATA_PREFIXES)} (or app templates)")
    return bad


def load_denylist(path: Path = Path("local/denylist.txt")) -> list[str]:
    if not path.exists():
        return []
    terms = []
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if line and not line.startswith("#"):
            terms.append(line)
    return terms


def denylist_hits(name: str, text: str, terms: list[str]) -> list[str]:
    """Whole-word, case-insensitive: 'ACME' matches 'Acme Ltd' but not the cell address 'ACME12'."""
    return [f"{name}: contains a denylisted client/deal term (#{i + 1} in local/denylist.txt)"
            for i, t in enumerate(terms)
            if re.search(r"(?<![A-Za-z0-9])" + re.escape(t) + r"(?![A-Za-z0-9])", text, re.I)]


def blob_text(blob: bytes) -> str:
    """Office files are zip packages: scan the XML inside, not the compressed bytes."""
    if blob[:2] == b"PK":
        try:
            with zipfile.ZipFile(io.BytesIO(blob)) as z:
                return " ".join(z.read(n).decode("utf-8", errors="ignore") for n in z.namelist())
        except zipfile.BadZipFile:
            pass
    return blob.decode("utf-8", errors="ignore")


def main() -> int:
    staged = subprocess.run(["git", "diff", "--cached", "--name-only", "--diff-filter=ACMR"],
                            capture_output=True, text=True, check=True).stdout.splitlines()
    bad = violations(staged)
    terms = load_denylist()
    for name in staged:
        if bad and any(b.startswith(name + ":") for b in bad):
            continue
        blob = subprocess.run(["git", "show", f":{name}"], capture_output=True, check=False).stdout
        bad += denylist_hits(name, blob_text(blob), terms)
    if bad:
        print("Commit blocked by data guard (no client data in the repo):", file=sys.stderr)
        for b in bad:
            print("  - " + b, file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
