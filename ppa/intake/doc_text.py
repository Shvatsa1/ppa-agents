"""Text from legal documents (PDF / Word / HTML) as clause-numbered passages with page numbers.

Used by the SPA reader: search by section first, send only relevant clauses to the model, then
verify every quote the model returns against the real text.
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path

CLAUSE = re.compile(r"^\s*(?:clause\s+|article\s+|section\s+)?(\d{1,2}(?:\.\d{1,2}){0,3})\.?\s+(\S.*)$", re.I)
SCHEDULE = re.compile(r"^\s*(schedule|annex(?:ure)?|appendix)\s+([0-9A-Z]{1,3})\b", re.I)


@dataclass
class Passage:
    page: int | None
    clause: str | None
    text: str

    @property
    def ref(self) -> str:
        bits = []
        if self.clause:
            bits.append(f"clause {self.clause}")
        if self.page:
            bits.append(f"p.{self.page}")
        return ", ".join(bits) or "preamble"


class _HTMLText:
    """Visible text of an HTML filing (e.g. an SEC EDGAR exhibit), one line per block element."""
    BLOCK = {"p", "div", "br", "tr", "li", "h1", "h2", "h3", "h4", "h5", "h6", "table", "td", "center"}

    @classmethod
    def text(cls, raw: str) -> str:
        from html.parser import HTMLParser

        class P(HTMLParser):
            def __init__(self):
                super().__init__(convert_charrefs=True)
                self.out, self.skip = [], 0

            def handle_starttag(self, tag, attrs):
                if tag in ("script", "style", "head"):
                    self.skip += 1
                elif tag in cls.BLOCK:
                    self.out.append("\n")

            def handle_endtag(self, tag):
                if tag in ("script", "style", "head"):
                    self.skip = max(0, self.skip - 1)
                elif tag in cls.BLOCK:
                    self.out.append("\n")

            def handle_data(self, data):
                if not self.skip:
                    self.out.append(data)

        p = P()
        p.feed(raw)
        lines = (re.sub(r"[ \t\xa0]+", " ", ln).strip() for ln in "".join(p.out).splitlines())
        return "\n".join(ln for ln in lines if ln)


def read_by_ocr(path: Path) -> bool:
    """True if this PDF's text came from OCR (for notes and confidence)."""
    from ppa.intake import ocr
    return ocr.cache_path(path).exists()


def pages_of(path: Path, allow_ocr: bool = True) -> list[tuple[int, str]]:
    ext = path.suffix.lower()
    if ext == ".pdf":
        from ppa.intake import pdf_cache

        def read() -> list:
            import pdfplumber

            from ppa.intake.tables import fast_text, page_sort
            quick = fast_text(path)
            with pdfplumber.open(str(path)) as pdf:
                out = []
                for i, page in enumerate(pdf.pages, 1):
                    # a scanned page has no text to give, and the layout reader took 24 s to find that out
                    picture = bool(quick) and i <= len(quick) and page_sort(quick[i - 1]) == "picture"
                    out.append([i, "" if picture else page.extract_text() or ""])
                    page.close()                       # else every parsed page stays in memory
                return out
        pages = [(int(i), t) for i, t in pdf_cache.cached("text", path, "", (__file__,), read)]
        from ppa.intake import ocr
        if allow_ocr and len(full_text(pages).strip()) < ocr.MIN_CHARS and ocr.enabled() and ocr.available():
            return ocr.ocr_pdf(path)
        return pages
    if ext in (".htm", ".html"):
        text = _HTMLText.text(path.read_text(encoding="utf-8", errors="replace"))
        chunks = [c for c in re.split(r"\n(?=\s*(?:page\s+)?\d{1,3}\s*\n)", text) if c.strip()] or [text]
        return [(i, c) for i, c in enumerate(chunks, 1)] if len(chunks) > 1 else [(1, text)]
    if ext == ".docx":
        from docx import Document
        doc = Document(str(path))
        pages, cur, n = [], [], 1
        for para in doc.paragraphs:
            if para.text.strip():
                cur.append(para.text)
            if any(br.get("{http://schemas.openxmlformats.org/wordprocessingml/2006/main}type") == "page"
                   for br in para._p.iter("{http://schemas.openxmlformats.org/wordprocessingml/2006/main}br")):
                pages.append((n, "\n".join(cur)))
                cur, n = [], n + 1
        for table in doc.tables:
            for row in table.rows:
                cur.append(" | ".join(c.text for c in row.cells))
        pages.append((n, "\n".join(cur)))
        return pages
    if ext in (".htm", ".html"):
        from ppa.intake.html_text import html_pages
        return html_pages(path.read_bytes().decode("utf-8", errors="replace"))
    if ext in (".txt", ".md"):
        return [(1, path.read_text(encoding="utf-8", errors="replace"))]
    raise ValueError(f"unsupported document type: {ext}")


NUMBER_ONLY = re.compile(r"^\s*(?:clause\s+|article\s+|section\s+)?\(?\d{1,2}(?:\.\d{1,2}){0,3}\.?\)?\s*$", re.I)
PART_CHARS = 2_500     # long clauses (definitions, schedules) are cut into parts so search stays precise


def _joined_lines(text: str) -> list[str]:
    """A clause number printed on its own line ('3.7.') is joined to the heading line after it."""
    out: list[str] = []
    pending = ""
    for line in text.splitlines():
        if not line.strip():
            continue
        if NUMBER_ONLY.match(line):
            pending = (pending + " " + line.strip()).strip()
            continue
        out.append(f"{pending} {line.strip()}" if pending else line)
        pending = ""
    if pending:
        out.append(pending)
    return out


def passages(pages: list[tuple[int, str]], part_chars: int = PART_CHARS) -> list[Passage]:
    out: list[Passage] = []
    cur = Passage(page=pages[0][0] if pages else None, clause=None, text="")
    for pno, text in pages:
        for line in _joined_lines(text):
            if len(cur.text) > part_chars:          # same clause continues in a new part
                out.append(cur)
                cur = Passage(page=pno, clause=cur.clause, text="")
            m = CLAUSE.match(line)
            s = SCHEDULE.match(line)
            if m and len(m.group(1)) <= 8 and not re.match(r"^\d{1,2}\s+(?:months?|years?|days?|jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)", line.strip(), re.I):
                if cur.text.strip():
                    out.append(cur)
                cur = Passage(page=pno, clause=m.group(1), text=line.strip())
            elif s:
                if cur.text.strip():
                    out.append(cur)
                cur = Passage(page=pno, clause=f"{s.group(1).title()} {s.group(2)}", text=line.strip())
            else:
                if not cur.text:
                    cur.page = pno
                cur.text += ("\n" if cur.text else "") + line.strip()
    if cur.text.strip():
        out.append(cur)
    return out


def full_text(pages: list[tuple[int, str]]) -> str:
    return "\n".join(t for _, t in pages)


def norm(s: str) -> str:
    s = s.replace("’", "'").replace("‘", "'").replace("“", '"').replace("”", '"')
    s = s.replace("–", "-").replace("—", "-").replace(" ", " ")
    return re.sub(r"\s+", " ", s).strip().lower()


def locate(quote: str, pages: list[tuple[int, str]]) -> int | None:
    """Page number on which the quote appears verbatim (whitespace/quote-style tolerant), else None."""
    q = norm(quote).strip(" .\"'…")
    if len(q) < 6:
        return None
    for pno, text in pages:
        if q in norm(text):
            return pno
    joined = norm(" ".join(t for _, t in pages))   # quote spanning a page break
    if q in joined:
        return pages[-1][0] if pages else None
    return None


def score(p: Passage, keywords: dict[str, float]) -> float:
    t = p.text.lower()
    return sum(w for k, w in keywords.items() if k in t)


def select(ps: list[Passage], keywords: dict[str, float], topics: dict[str, list[str]], budget: int,
           min_score: float = 2) -> list[Passage]:
    """Pick passages for the model within a character budget.

    1. the opening passage (parties, date) · 2. the best two passages for every topic that the
    document mentions at all, so one long section cannot crowd out the earn-out or the closing
    clause · 3. the rest by keyword score. A passage that would overflow the budget is skipped, not
    truncated, so quotes stay verbatim. Returned in document order.
    """
    if not ps:
        return []
    scores = [score(p, keywords) for p in ps]
    keep: list[int] = [0]
    size = len(ps[0].text)

    def add(i: int) -> None:
        nonlocal size
        if i not in keep and size + len(ps[i].text) <= budget:
            keep.append(i)
            size += len(ps[i].text)

    for words in topics.values():
        hits = [i for i, p in enumerate(ps) if any(w in p.text.lower() for w in words)]
        for i in sorted(hits, key=lambda i: -scores[i])[:2]:
            add(i)
    for i in sorted(range(len(ps)), key=lambda i: -scores[i]):
        if scores[i] < min_score:
            break
        add(i)
    return [ps[i] for i in sorted(keep)]
