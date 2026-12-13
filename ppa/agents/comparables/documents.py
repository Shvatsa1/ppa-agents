"""Business-description text for the comparables agent, and quote checks against it."""
from __future__ import annotations

import hashlib
from pathlib import Path

from ppa.intake.doc_text import full_text, locate, passages

KEYWORDS = ("services", "products", "customers", "industry", "solutions")
TEXT_EXT = {".pdf", ".docx", ".html", ".htm", ".txt", ".md"}
TEXT_ROLES = {"business_profile", "spa", "deal_doc", "client_data"}
FILE_BUDGET = 6_000
TOTAL_BUDGET = 20_000


def is_description_file(record) -> bool:
    ext = Path(record.original_name or record.name).suffix.lower()
    if ext not in TEXT_EXT:
        return False
    if record.role in TEXT_ROLES:
        return True
    name = (record.original_name or "").lower()
    return record.role == "other" and any(
        token in name for token in ("msa", "work order", "master service", "statement of work"))


def collect(state, ctx) -> dict:
    """Excerpts and the pages they came from. Total text is at most 20,000 characters."""
    docs = []
    chunks = []
    used = 0
    answer = description_answer(state)
    if answer:
        chunks.append(answer)
        used += len(answer)
        docs.append({"file": "consultant", "original": "consultant", "pages": [(1, answer)]})
    labels = getattr(state.financials, "segment_labels", None) or {}
    if any(str(v).strip() for v in labels.values()):
        line = "Revenue segments: " + "; ".join(f"{k}: {v}" for k, v in labels.items() if str(v).strip())
        chunks.append(line)
        used += len(line)
    for record in state.files:
        if used >= TOTAL_BUDGET or not is_description_file(record):
            continue
        path = ctx.inputs.path(record.name)
        if not path.exists():
            continue
        try:
            from ppa.intake.doc_text import pages_of
            pages = pages_of(path, allow_ocr=False)
        except (OSError, ValueError):
            continue
        piece = _excerpt(pages)[: FILE_BUDGET]
        # Keyword passages sit after the opening excerpt, still inside the file cap,
        # and the running total stops at 20,000 characters.
        extra = _keyword_text(pages, piece)
        piece = (piece + ("\n" + extra if extra else ""))[: max(0, TOTAL_BUDGET - used)]
        if not piece.strip():
            continue
        chunks.append(f"FILE {record.original_name}\n{piece}")
        used += len(piece)
        docs.append({"file": record.name, "original": record.original_name, "pages": pages})
    text = "\n\n".join(chunks)[:TOTAL_BUDGET]
    return {
        "text": text,
        "docs": docs,
        "digest": hashlib.sha256(text.encode("utf-8")).hexdigest()[:16],
    }


def description_answer(state) -> str:
    answers = []
    for question in state.questions:
        if question.answer and question.id.startswith("comparables:describe"):
            answers.append(question.answer.strip())
    return "\n".join(a for a in answers if a)


def verify_profile(profile: dict, docs: list[dict]) -> bool:
    """Mark each quote verified or not. Returns True when every quote was found."""
    quotes = profile.get("quotes") or []
    if not quotes:
        profile["confidence"] = "low"
        return False
    all_ok = True
    for quote in quotes:
        found = _find(quote.get("text") or "", docs, quote.get("file"))
        quote["verified"] = found is not None
        if found is not None and not quote.get("page"):
            quote["page"] = found
        if not quote["verified"]:
            all_ok = False
    profile["confidence"] = "high" if all_ok else "low"
    return all_ok


def _find(quote: str, docs: list[dict], file_name: str | None) -> int | None:
    ordered = docs
    if file_name:
        named = [d for d in docs if file_name in (d["file"], d["original"])]
        ordered = named + [d for d in docs if d not in named]
    for doc in ordered:
        page = locate(quote, doc["pages"])
        if page is not None:
            return page
    return None


def _excerpt(pages) -> str:
    return full_text(pages)[:FILE_BUDGET]


def _keyword_text(pages, already: str) -> str:
    parts = []
    for passage in passages(pages):
        lowered = passage.text.lower()
        if any(word in lowered for word in KEYWORDS) and passage.text not in already:
            parts.append(passage.text)
    return "\n".join(parts)
