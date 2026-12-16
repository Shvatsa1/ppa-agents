"""Words a GT analyst reads must not describe how this tool works.

Reads every sentence the screens can show: text between JSX tags and quoted strings in ui/src, text in the
Jinja templates, and question texts in the agents. Fails on our working words (agent, model, synonym, SUMIFS,
template, parser, pipeline, run log, exception names) unless the exact text is on ALLOWED below.
ALLOWED only shrinks: new wording is approved by Shantanu before it is added.
"""
from __future__ import annotations

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
BANNED = re.compile(r"\b(agents?|model(?:'s)?|synonyms?|SUMIFS|template's|parser|parsing|pipeline|run log|"
                    r"reasoning|fallback|JSON|traceback|__name__|exc\}|second look|reading plan)\b", re.I)

# Existing wording, kept until it is reworded with approval. Remove a line when its text goes.
ALLOWED = {
    # on screen, to be reworded once approved
    "Agents are still filling the workbook",
    "Run agents",
    "The model could not be reached",
    "The model call was blocked by policy. Enter the ",
    "The model was unavailable. Re-run, or enter the ",
    "Re-run once the model is available.",
    # "the model" meaning the valuation workbook
    "should the model use",
    "read back from the model is",
    # run notes: kept for us in the run record, not shown to the analyst
    "checked by parsing the year headers.",
    "judged by the model now.",
    "{blk.ref} of '{row.label}': {m.reasoning}",
    "chars) to the model.",
    "No model is configured, so the company-specific risk premium",
    "Model call for the company-specific risk premium failed",
    # code, not text
    "json({ sheet",
    "step === 'agents'",
}
# Pages for us, not linked from anything the analyst opens: the run record and the per-agent pages.
NOT_SHOWN = {"runlog.html", "panel.jsx"}


def _sentences(path: Path) -> list[tuple[int, str]]:
    text = path.read_text(encoding="utf-8", errors="replace")
    out = []
    for n, line in enumerate(text.splitlines(), 1):
        code = line.split("//", 1)[0] if path.suffix in (".js", ".jsx") else line
        if path.suffix == ".py":
            if code.lstrip().startswith("#"):
                continue
            parts = re.findall(r"(?:text|title)\s*=\s*f?\"([^\"]{8,})\"", code) + re.findall(r"^\s+f?\"([^\"]{8,})\"", code)
        elif path.suffix in (".js", ".jsx"):
            parts = re.findall(r">([^<>{}]{8,})<", code) + re.findall(r"'([^'\n]{8,})'", code) + re.findall(r"`([^`\n]{8,})`", code)
        else:
            parts = re.findall(r">([^<>{}]{8,})<", re.sub(r"\{#.*?#\}", "", code))
        out += [(n, p) for p in parts if " " in p.strip()]
    return out


def _screens():
    for p in [*(ROOT / "ui" / "src").rglob("*.js*"), *(ROOT / "app" / "templates").rglob("*.html")]:
        if p.name not in NOT_SHOWN:
            yield p


def _questions():
    for p in (ROOT / "ppa" / "agents").rglob("agent.py"):
        yield p


def test_no_internal_references_on_screen():
    hits = []
    for path in [*_screens(), *_questions()]:
        for n, s in _sentences(path):
            if BANNED.search(s) and not any(a in s for a in ALLOWED):
                hits.append(f"{path.relative_to(ROOT)}:{n}: {s.strip()[:120]}")
    assert not hits, "Internal wording on a screen:\n" + "\n".join(hits)
