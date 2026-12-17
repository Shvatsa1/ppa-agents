"""What each uploaded file is: one model reply per file, from a preview of its contents.

The reply names the existing file type (`FileRecord.role`), any second use (an offer letter that also prints the
target's accounts), and what each sheet holds. The six groups on the Files panel are derived from the type. A
file the model is not sure of, or could not be asked about, is held: no agent reads it until the user says what
it is. The user's own choice is never replaced. A filename is shown to the model as weak evidence only.
"""
from __future__ import annotations

import hashlib
import json
import re
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, Field

from ppa import config
from ppa.intake import pdf_cache
from ppa.state import store
from ppa.state.models import FileRecord, RunEvent

PROMPT = Path(__file__).with_name("about_prompt.md")
PREVIEW_CHARS, PAGE_CHARS, OPENING_PAGES, AT_ONCE = 12000, 1500, 3, 3
Kind = Literal["financial_statements", "projections", "customer_revenue", "order_book", "contract", "spa",
               "deal_document", "workforce", "fixed_asset_register", "other_cost", "tax_report", "business_profile",
               "market_data", "other"]
SheetKind = Literal["pnl", "bs", "cashflow", "projections", "customer_list", "order_book", "headcount",
                    "fixed_asset_register", "notes", "other"]
ROLE_OF: dict[str, str] = {
    "financial_statements": "client_data", "projections": "client_data", "customer_revenue": "customer_list",
    "order_book": "order_book", "contract": "client_data", "spa": "spa", "deal_document": "deal_doc",
    "workforce": "headcount", "fixed_asset_register": "client_data", "other_cost": "client_data",
    "tax_report": "tax_report", "business_profile": "business_profile", "market_data": "market_data",
    "other": "other"}
GROUP_OF: dict[str, str] = {
    "financial_statements": "Financial statements", "projections": "Projections",
    "customer_revenue": "Customer revenue", "order_book": "Customer revenue", "contract": "Customer revenue",
    "spa": "SPA and deal documents", "deal_document": "SPA and deal documents",
    "workforce": "Workforce and other costs", "fixed_asset_register": "Workforce and other costs",
    "other_cost": "Workforce and other costs", "tax_report": "Other", "business_profile": "Other",
    "market_data": "Other", "other": "Other"}
FIXED = {"template", "model"}                    # found by code, from the workbook's own sheets
_guard = threading.Lock()
_deal_locks: dict[str, threading.Lock] = {}


class SheetAbout(BaseModel):
    sheet: str = Field(max_length=100)
    holds: SheetKind


class FileAbout(BaseModel):
    kind: Kind
    also: list[Kind] = Field(default=[], description="Other uses of the same file, when parts of it hold them")
    sheets: list[SheetAbout] = []
    reason: str = Field(max_length=160)
    may_help_with: str | None = Field(default=None, max_length=160)
    evidence: str = Field(max_length=200)
    confidence: Literal["high", "medium", "low"]


# ------------------------------------------------------------------------------------------------ the preview
_STATEMENT = re.compile(r"balance sheet|profit (?:and|&) loss|cash flow|income statement|total assets|"
                        r"revenue from operations|profit before tax|financial (?:information|highlights|statements)", re.I)


def preview(path: Path, record: FileRecord) -> tuple[str, bool, list[bytes]]:
    """(text, whether enough of the file could be seen, page images for a scanned PDF)."""
    images: list[bytes] = []
    if record.kind in ("excel", "csv"):
        text = _workbook(path)
    elif record.kind == "pdf":
        text, images = _pdf(path)
    else:
        from ppa.intake.doc_text import pages_of
        text = "\n".join(t for _, t in pages_of(path, allow_ocr=False))[:PREVIEW_CHARS]
    return text, bool(images) or len(re.sub(r"\W", "", text)) >= 40, images


def _workbook(path: Path) -> str:
    from ppa.intake.customers import load_grids
    from ppa.intake.reading import _show
    grids = load_grids(path)
    room = max(400, PREVIEW_CHARS // max(1, len(grids)))
    out = []
    for name, grid in grids.items():
        rows = [r for r in grid if any(v not in (None, "") for v in r)]
        shown = rows if len(rows) <= 17 else [*rows[:14], ["..."], *rows[-3:]]
        body = "\n".join(" | ".join(_show(v) for v in r[:20] if v not in (None, "")) for r in shown)
        out.append(f"## Sheet '{name}' ({len(rows)} rows)\n{body[:room]}")
    return "\n\n".join(out)[:PREVIEW_CHARS * 2]


def _pdf(path: Path) -> tuple[str, list[bytes]]:
    import pypdfium2 as pdfium
    pages: list[str] = []
    with pdf_cache.PDFIUM_LOCK:
        doc = pdfium.PdfDocument(str(path))
        try:
            n = len(doc)
            for i in range(n):
                tp = doc[i].get_textpage()
                pages.append(tp.get_text_bounded() or "")
                tp.close()
        finally:
            doc.close()
    opening = list(enumerate(pages[:OPENING_PAGES], 1))
    note, images = "", []
    if sum(len(t.strip()) for _, t in opening) < 200:
        found = [(i, t) for i, t in enumerate(pages, 1) if len(t.strip()) > 100][:OPENING_PAGES]
        if found:                                                # blank covers in front of a text document
            opening = found
        else:
            # scanned throughout: the opening pages go to the model as pictures, as data entry sends scanned
            # pages (seconds; reading them on this machine took about 30 s a page)
            from ppa.intake.scanned import _render
            images = [_render(path, i) for i, _ in opening]
            note = " The pages are scanned: the opening pages are attached as images."
    text = f"{n} pages.{note}\n" + "\n\n".join(f"## Page {i}\n{t.strip()[:PAGE_CHARS]}" for i, t in opening)
    later = []
    for i, t in enumerate(pages, 1):
        hit = _STATEMENT.search(t)
        if i > OPENING_PAGES and hit and len(re.findall(r"\d[\d,]*\.\d", t)) >= 8:
            later.append(f"p.{i}: " + re.sub(r"\s+", " ", t[max(0, hit.start() - 150):hit.end() + 150]))
    if later:                                                    # spread over the document, not only its start
        step = max(1, len(later) // 14)
        text += "\n\n## Later pages with financial figures\n" + "\n".join(later[::step][:15])
    return text[:PREVIEW_CHARS], images


# ---------------------------------------------------------------------------------------------------- asking
def ask(path: Path, record: FileRecord, llm, cwd: Path) -> FileAbout | None:
    """The checked reply, or None when too little of the file can be seen. Raises LLMError."""
    from ppa.intake.reading import _MODEL_SETTINGS, quoted
    from ppa.llm.provider import LLMRequest
    text, enough, images = preview(path, record)
    if not enough:
        return None
    prompt = f"File: {record.original_name}\n\n{text}"
    key = hashlib.sha256(json.dumps([prompt, PROMPT.read_text(encoding="utf-8"), FileAbout.model_json_schema(),
                                     [str(config.setting(k, "") or "") for k in _MODEL_SETTINGS],
                                     [hashlib.sha256(i).hexdigest() for i in images]],
                                    sort_keys=True).encode()).hexdigest()

    def call() -> dict:
        return llm.complete(LLMRequest(agent="files", purpose=f"what the file is · {record.original_name}",
                                       role="mapping", system_prompt_file=PROMPT, user_content=prompt,
                                       schema=FileAbout, cwd=cwd, images=images)).data.model_dump()
    got = FileAbout.model_validate(pdf_cache.cached("about", path, key, (__file__,), call))

    if not images and not quoted(got.evidence, prompt):          # a picture's words cannot be checked against text
        got.confidence = "low"
    return got


def _shown(text: str | None) -> str | None:
    """The model's sentence as the user sees it; left out when it talks about how the file was read."""
    if not text or re.search(r"\b(preview|prompt|model'?s?|json|schema|evidence|confidence|classif\w+|instructions?)\b", text, re.I):
        return None
    return text.strip()


def apply(record: FileRecord, got: FileAbout | None) -> None:
    """Put the reply on the file. Never called for a file whose type the user set."""
    record.read_status = "read" if got else "failed"
    if got is None or got.confidence == "low":
        record.suggested_role = ROLE_OF[got.kind] if got else None
        record.role, record.also, record.held = "other", [], True
    else:
        record.role, record.held, record.suggested_role = ROLE_OF[got.kind], False, None
    record.role_set_by = "model"
    if got is None:
        return
    record.file_kind, record.reason = got.kind, _shown(got.reason)
    record.helps_with = _shown(got.may_help_with) if got.kind == "other" else None
    also = list(dict.fromkeys(ROLE_OF[k] for k in got.also))
    record.also = [r for r in also if r != ROLE_OF[got.kind] and r not in ("other", "spa")]
    holds = {s.sheet: s.holds for s in got.sheets}
    for sheet in record.sheets:
        if sheet.name in holds and not sheet.classification_overridden:
            sheet.classification, sheet.classification_confidence = holds[sheet.name], got.confidence


def needs_reading(record: FileRecord) -> bool:
    if record.role in FIXED or record.role_set_by == "user" or record.read_status == "read":
        return False
    # a deal from before the file carried who set its type: one that is not the filename's guess was the user's
    from ppa.intake.uploads import assign_role
    return record.role_set_by is not None or record.role == assign_role(record.original_name, record.kind,
                                                                        [s.name for s in record.sheets])


def classify_deal(deal_id: str, llm=None) -> None:
    """Read every file not read yet, a few at a time, and save each answer as it comes. A user's choice made
    meanwhile is kept. A second caller for the same deal waits, then finds nothing left to do."""
    from ppa.intake.reading import enabled
    if not enabled():
        return
    with _guard:
        lock = _deal_locks.setdefault(deal_id, threading.Lock())
    with lock:
        state = store.load(deal_id)
        todo = [f for f in state.files if needs_reading(f)]
        if not todo:
            return
        if llm is None:
            from ppa.orchestrator.flow import LazyLLM
            llm = LazyLLM(lambda rec: store.log_event(state, RunEvent(
                kind="llm_call", agent="files", message=rec.get("purpose", ""), data=rec)))
        folder, cwd = store.upload_dir(deal_id), store.deal_dir(deal_id) / "files_read"

        def one(record: FileRecord) -> None:
            got = None
            try:
                got = ask(folder / record.name, record, llm,
                          cwd / re.sub(r"[^A-Za-z0-9]+", "_", record.name)[:60])
            except Exception as exc:                  # held for the user; asked again on the next run
                store.log_event(state, RunEvent(kind="agent_error", agent="files", message=f"{record.original_name}: not recognised",
                                                data={"error": f"{type(exc).__name__}: {exc}"[:300]}))
            with store.edit(deal_id) as saved:
                live = next((f for f in saved.files if f.name == record.name), None)
                if live is not None and needs_reading(live):
                    apply(live, got)
        with ThreadPoolExecutor(AT_ONCE) as pool:
            list(pool.map(one, todo))
        with store.edit(deal_id) as saved:
            hold_second_agreement(saved.files)


def hold_second_agreement(files: list[FileRecord]) -> None:
    """Only one agreement is read. Two that the model calls the SPA are both put to the user, unless the user has
    already said which one it is."""
    spas = [f for f in files if f.role == "spa"]
    if len(spas) < 2:
        return
    chosen = any(f.role_set_by == "user" for f in spas)
    for f in spas:
        if f.role_set_by != "user":
            f.role, f.held, f.suggested_role = "other", True, "deal_doc" if chosen else "spa"


_reading: dict[str, int] = {}


def start(deal_id: str) -> None:
    """Read new uploads without holding up the page."""
    def work():
        try:
            classify_deal(deal_id)
        finally:
            with _guard:
                _reading[deal_id] -= 1
    with _guard:
        _reading[deal_id] = _reading.get(deal_id, 0) + 1
    threading.Thread(target=work, daemon=True, name=f"files-{deal_id}").start()


def is_reading(deal_id: str) -> bool:
    return _reading.get(deal_id, 0) > 0


def waiting(state) -> str:
    """' Waiting for you to confirm: a.pdf, b.xlsx.' for an agent that has no file to read; '' when none is held."""
    held = [f.original_name for f in state.files if f.held]
    return f" Waiting for you to confirm: {', '.join(held)}." if held else ""


# agents to run again when the user settles a file of this type, with everything that reads from them
READERS = {"client_data": {"data_entry", "customer_relationships", "customer_contracts"},
           "customer_list": {"customer_relationships", "wacc"}, "order_book": {"customer_contracts"},
           "headcount": {"contributory_assets"}, "spa": {"spa_reader"}, "deal_doc": {"spa_reader"},
           "tax_report": {"dcf", "wacc"}, "business_profile": {"comparables", "wacc"}, "market_data": {"comparables"}}


def rerun_after_choice(deal_id: str, record: FileRecord) -> bool:
    """Only for a deal that has already been run."""
    from ppa.agents.registry import active_agents
    from ppa.orchestrator import runner
    from ppa.orchestrator.graph import downstream
    agents = active_agents()
    names = {a.name for a in agents if a.built}
    roots = set().union(*(READERS.get(r, set()) for r in record.uses)) & names
    ran = any(a.last_run for a in store.load(deal_id).agents.values())
    return bool(ran and roots) and runner.start_run(deal_id, downstream(agents, roots) & names)


def set_by_user(record: FileRecord, role: str) -> None:
    """The user's choice, or their yes to the suggestion (which keeps the file's second use)."""
    if role != record.suggested_role:
        record.also, record.reason, record.helps_with, record.file_kind = [], None, None, None
    record.role, record.role_set_by, record.held, record.suggested_role = role, "user", False, None


ROLE_GROUP = {"client_data": "Financial statements", "customer_list": "Customer revenue",
              "order_book": "Customer revenue", "spa": "SPA and deal documents", "deal_doc": "SPA and deal documents",
              "headcount": "Workforce and other costs"}


GROUPS = ["Financial statements", "Projections", "Customer revenue", "SPA and deal documents",
          "Workforce and other costs", "Other"]
CHOICES = [("Financial statements", [("client_data", "Financial statements or plan")]),
           ("Customer revenue", [("customer_list", "Customer list (revenue by customer)"), ("order_book", "Order book")]),
           ("SPA and deal documents", [("spa", "SPA"), ("deal_doc", "Deal document")]),
           ("Workforce and other costs", [("headcount", "Headcount")]),
           ("Other", [("tax_report", "Tax report"), ("business_profile", "Business profile"),
                      ("market_data", "Market data"), ("template", "GT template"), ("model", "GT model"),
                      ("other", "Other (not read)")])]
ROLE_LABEL = {r: label for _, choices in CHOICES for r, label in choices}


def grouped(files: list[FileRecord]) -> list[tuple[str, list[FileRecord]]]:
    """Files to confirm first (group ""), then the rest by group."""
    out = [("", [f for f in files if f.held])]
    out += [(g, [f for f in files if not f.held and group(f) == g]) for g in GROUPS]
    return [(g, fs) for g, fs in out if fs]


def group(record: FileRecord) -> str:
    """The group shown. The file's kind is finer than its type (a plan and the accounts are both client data)."""
    if record.file_kind and ROLE_OF[record.file_kind] == (record.suggested_role or record.role):
        return GROUP_OF[record.file_kind]
    return ROLE_GROUP.get(record.role, "Other")
