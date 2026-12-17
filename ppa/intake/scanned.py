"""Statement pages that are pictures (a scanned PDF, or scanned pages inside one): the model transcribes them.

A page with almost no text layer is rendered (pypdfium2, installed with pdfplumber) and sent to the model with
the prompt in scanned_prompt.md. The model copies what is printed: the page's kind, its column headings, and each
line's label, note number and figures as printed. It does no arithmetic. Code parses the figures, reads the periods
from the headings and builds ordinary tables, which then go through the same checks as any other page (the
subtotal arithmetic of reconcile.source_arithmetic catches a misread figure).

The transcription is kept next to the uploaded file (`<file>.scan.json`, under data/, gitignored) before anything
is built from it, so a page is read once.
"""
from __future__ import annotations

import io
import json
import re
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, Field

from ppa.intake.periods import parse_period
from ppa.intake.tables import (ANNUAL_PERIOD, PARTIAL_YEAR, SourceRow, SourceTable, _full_date, month_range_end,
                               parse_number)
from ppa.intake.units import detect_unit

PROMPT = Path(__file__).with_name("scanned_prompt.md")
MIN_TEXT = 60            # fewer characters of text than this: the page is a picture
MAX_PAGES = 60           # pages sent per file: the statements and their notes (a set of accounts runs to ~40-60)
WORKERS = 4              # pages read at once; rendering stays one at a time (pdfium lock)
SCALE = 2.0


class ScannedLine(BaseModel):
    label: str
    note: str | None = Field(default=None, description="Note number printed against the line, if any")
    values: list[str | None] = Field(description="The figures as printed, one per column, null where blank")


class ScannedPage(BaseModel):
    kind: Literal["pnl", "bs", "cashflow", "notes", "other"]
    title: str = ""
    unit: str = Field(default="", description="The unit caption as printed, e.g. '(Rs. in lakhs)'")
    columns: list[str] = Field(default_factory=list, description="Headings of the figure columns, as printed")
    lines: list[ScannedLine] = Field(default_factory=list)


def picture_pages(path: Path) -> list[int]:
    """1-based numbers of the pages with (almost) no text layer."""
    from ppa.intake.tables import picture_pages as quick
    found = quick(path)                     # seconds for a whole document; the layout reader below, minutes
    if found is not None:
        return found
    import pdfplumber
    out = []
    with pdfplumber.open(str(path)) as pdf:
        for i, page in enumerate(pdf.pages, 1):
            if len((page.extract_text() or "").strip()) < MIN_TEXT:
                out.append(i)
    return out


def _render(path: Path, pno: int) -> bytes:
    import pypdfium2 as pdfium
    from ppa.intake.pdf_cache import PDFIUM_LOCK          # one thread inside pdfium at a time
    with PDFIUM_LOCK:
        doc = pdfium.PdfDocument(str(path))
        try:
            page = doc[pno - 1]
            bitmap = page.render(scale=SCALE)
            buf = io.BytesIO()
            bitmap.to_pil().save(buf, format="PNG")
            bitmap.close()
            page.close()
            return buf.getvalue()
        finally:
            doc.close()


def _cache(path: Path) -> Path:
    return path.with_name(path.name + ".scan.json")


def read(path: Path, display_name: str, llm, agent: str, cwd: Path, pages: list[int]) -> tuple[list[SourceTable], list[int]]:
    """Tables from the picture pages, and the pages that could not be read."""
    from ppa.llm.provider import LLMError, LLMRequest, PolicyDenied
    cache = _cache(path)
    try:
        saved = json.loads(cache.read_text(encoding="utf-8")) if cache.exists() else {}
    except (OSError, ValueError):
        saved = {}
    from concurrent.futures import ThreadPoolExecutor

    def ask(pno: int):
        try:
            res = llm.complete(LLMRequest(agent=agent, purpose=f"read scanned page · {display_name} p.{pno}",
                                          role="mapping", system_prompt_file=PROMPT, schema=ScannedPage,
                                          user_content=f"Page {pno} of {display_name}.", cwd=cwd,
                                          images=[_render(path, pno)]))
        except (LLMError, PolicyDenied):
            return None
        return res.data.model_dump()

    todo = [p for p in pages[:MAX_PAGES] if str(p) not in saved]
    failed = []
    if todo:
        with ThreadPoolExecutor(max_workers=min(WORKERS, len(todo))) as pool:
            for pno, got in zip(todo, pool.map(ask, todo)):      # saved in this thread, in page order
                if got is None:
                    failed.append(pno)
                    continue
                saved[str(pno)] = got
                try:
                    cache.write_text(json.dumps(saved, ensure_ascii=False, indent=1), encoding="utf-8")
                except OSError:
                    pass
    tables = []
    for pno in pages[:MAX_PAGES]:
        if str(pno) in saved:
            t = _table(ScannedPage.model_validate(saved[str(pno)]), display_name, pno)
            if t is not None:
                tables.append(t)
    failed += pages[MAX_PAGES:]
    return tables, failed


def page_lines(path: Path, pno: int) -> list[str] | None:
    """A transcribed page as printed lines, one per line the model read, so line i is 'p<n> line <i>' in sources.
    Figures stand in the columns of their years, a blank as '-'. None when the page was not transcribed."""
    try:
        got = json.loads(_cache(path).read_text(encoding="utf-8")).get(str(pno))
        page = ScannedPage.model_validate(got) if got else None
    except (OSError, ValueError):
        return None
    if page is None:
        return None
    labels, _ = _labels(page)
    out = []
    for ln in page.lines:
        vals = list(ln.values) + [None] * (len(labels) - len(ln.values))
        figs = [(v or "-").strip() or "-" for lab, v in zip(labels, vals) if lab]
        figs = figs if any(f != "-" for f in figs) else []          # a heading: no figures
        out.append(" ".join([ln.label.strip()] + ([ln.note.strip()] if (ln.note or "").strip() else []) + figs))
    return out


def _labels(page: ScannedPage) -> tuple[list[str | None], dict[str, str]]:
    labels, dated = [], {}
    for col in page.columns:
        p = parse_period(col)
        iso = _full_date(col) or month_range_end(col)
        if p is None and iso:
            p = parse_period(iso)
        lab = p.label("A") if p else None
        if lab in labels:
            lab = None
        labels.append(lab)
        if lab and iso:
            dated[lab] = iso
    return labels, dated


def _table(page: ScannedPage, display_name: str, pno: int) -> SourceTable | None:
    if page.kind not in ("pnl", "bs", "notes") or not page.columns or not page.lines:
        return None
    heads = " ".join(page.columns)
    part_year = bool(PARTIAL_YEAR.search(f"{page.title} {heads}")) and not ANNUAL_PERIOD.search(page.title)
    labels, dated = _labels(page)
    if not any(labels):
        return None
    rows = []
    for i, ln in enumerate(page.lines, 1):
        vals = {}
        for lab, v in zip(labels, ln.values):
            n = parse_number(v) if lab and v not in (None, "") else None
            if n is not None:
                vals[lab] = n
        if not vals or not ln.label.strip():
            continue
        note = (ln.note or "").strip() or None
        if note and not re.fullmatch(r"\d{1,2}(?:\.\d{1,2}){0,3}", note):
            note = None
        rows.append(SourceRow(key=f"{display_name}|p{pno}|S{i}", label=ln.label.strip(), values=vals,
                              cells={k: f"p{pno} line {i}" for k in vals}, note=note))
    if len(rows) < 2:
        return None
    periods = [lab for lab in labels if lab]
    t = SourceTable(file=display_name, sheet=None, page=pno, orientation="columns", unit=detect_unit([page.unit]),
                    unit_evidence=page.unit or None, periods=periods, rows=rows, title=page.title,
                    period_dates=dated if page.kind != "notes" else {},
                    interim_partial=[f"I:{d}" for d in dated.values()] if part_year and page.kind != "notes" else [])
    t.classification, t.classification_confidence = page.kind, "medium"
    for k, r in enumerate(rows):
        r.prev_label = rows[k - 1].label if k else ""
        r.next_label = rows[k + 1].label if k + 1 < len(rows) else ""
    return t
