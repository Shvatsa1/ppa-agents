"""Text from HTML filings (e.g. EDGAR exhibits) as numbered pages.

HTML has no pages. Page breaks are taken from <hr> and CSS page-break markers; when the document
has none (or they are too far apart), the text is cut into ~PAGE_CHARS chunks at line ends, so every
passage still gets a [p.N] reference the analyst can find with the browser's search.
Standard library only (html.parser).
"""
from __future__ import annotations

import re
from html.parser import HTMLParser

PAGE_CHARS = 3_000
BREAK = "\f"
_BLOCK = {"p", "div", "br", "tr", "li", "h1", "h2", "h3", "h4", "h5", "h6", "table", "section", "article",
          "blockquote", "pre", "dt", "dd", "center", "ul", "ol"}
_SKIP = {"script", "style", "head", "title", "noscript"}
_PAGE_STYLE = re.compile(r"page-break-(?:before|after):always|break-(?:before|after):page")


class _Text(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []
        self.skip = 0
        self.pending_after: list[str] = []

    def handle_starttag(self, tag, attrs):
        if tag in _SKIP:
            self.skip += 1
            return
        style = " ".join(v or "" for k, v in attrs if k == "style").lower().replace(" ", "")
        page = _PAGE_STYLE.search(style)
        if tag == "hr" or (page and "before" in page.group(0)):
            self.parts.append(BREAK)
        elif tag in ("td", "th"):
            self.parts.append(" ")
        elif tag in _BLOCK:
            self.parts.append("\n")
        if page and "after" in page.group(0):
            if tag in ("br", "hr"):
                self.parts.append("\n" + BREAK)
            else:
                self.pending_after.append(tag)

    def handle_endtag(self, tag):
        if tag in _SKIP:
            self.skip = max(0, self.skip - 1)
            return
        if tag in _BLOCK:
            self.parts.append("\n")
        if tag in self.pending_after:
            self.pending_after.remove(tag)
            self.parts.append(BREAK)

    def handle_data(self, data):
        if not self.skip:
            self.parts.append(data)


def _clean(text: str) -> str:
    lines = [re.sub(r"[ \t\r ​]+", " ", ln).strip() for ln in text.split("\n")]
    return "\n".join(ln for ln in lines if ln)


def _chunk(text: str, size: int = PAGE_CHARS) -> list[str]:
    out, cur, n = [], [], 0
    for ln in text.split("\n"):
        if n and n + len(ln) > size:
            out.append("\n".join(cur))
            cur, n = [], 0
        cur.append(ln)
        n += len(ln) + 1
    if cur:
        out.append("\n".join(cur))
    return out


def html_pages(html: str) -> list[tuple[int, str]]:
    parser = _Text()
    parser.feed(html)
    parser.close()
    pieces = [p for p in (_clean(x) for x in "".join(parser.parts).split(BREAK)) if p]
    # Keep the document's own page breaks only when they look like pages; re-chunk oversized ones.
    out: list[str] = []
    for p in pieces:
        out.extend(_chunk(p) if len(p) > 2 * PAGE_CHARS else [p])
    return [(i, p) for i, p in enumerate(out, 1)]
