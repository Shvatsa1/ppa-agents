"""OCR for scanned PDFs (optional; CLAUDE.md section 3: never a hard dependency).

Uses RapidOCR (`rapidocr-onnxruntime`): prebuilt wheels, no compiler, no admin rights, no Tesseract.
Install with `pip install -r requirements-ocr.txt`. Turned off with OCR=off in local/.env.

Pages are rendered with pypdfium2 (already installed with pdfplumber). The text is cached next to the
uploaded file (`<file>.ocr.json`, under data/, gitignored), so a long SPA is read once.
"""
from __future__ import annotations

import json
import os
from pathlib import Path

MIN_CHARS = 200          # below this a PDF is treated as scanned
SCALE = 2.0              # render at ~144 dpi: enough for printed agreements


def enabled() -> bool:
    return os.environ.get("OCR", "auto").strip().lower() not in ("off", "0", "false", "no")


def available() -> bool:
    try:
        import rapidocr_onnxruntime  # noqa: F401
        return True
    except Exception:
        return False


def cache_path(pdf: Path) -> Path:
    return pdf.with_name(pdf.name + ".ocr.json")


def _lines(result) -> str:
    """RapidOCR returns [box, text, score] per text fragment; rebuild reading order line by line."""
    frags = []
    for box, text, score in result or []:
        ys = [p[1] for p in box]
        xs = [p[0] for p in box]
        frags.append((sum(ys) / len(ys), min(xs), max(ys) - min(ys), text))
    frags.sort()
    lines: list[list[tuple[float, str]]] = []
    last_y, last_h = None, 0.0
    for y, x, h, text in frags:
        if last_y is not None and abs(y - last_y) <= max(h, last_h) * 0.6:
            lines[-1].append((x, text))
        else:
            lines.append([(x, text)])
            last_y, last_h = y, h
    return "\n".join(" ".join(t for _, t in sorted(line)) for line in lines)


def ocr_pages(pdf: Path, count: int) -> list[tuple[int, str]]:
    """The first `count` pages only, not cached: enough to tell what a scanned document is."""
    import numpy as np
    import pypdfium2 as pdfium

    from ppa.intake.pdf_cache import PDFIUM_LOCK
    from rapidocr_onnxruntime import RapidOCR

    engine, images = RapidOCR(), []
    with PDFIUM_LOCK:
        doc = pdfium.PdfDocument(str(pdf))
        for i in range(min(count, len(doc))):
            images.append(doc[i].render(scale=SCALE).to_pil().convert("RGB"))
        doc.close()
    return [(i, _lines(engine(np.asarray(img))[0])) for i, img in enumerate(images, 1)]


def ocr_pdf(pdf: Path, progress=None) -> list[tuple[int, str]]:
    cache = cache_path(pdf)
    if cache.exists():
        return [(int(p), t) for p, t in json.loads(cache.read_text(encoding="utf-8"))]
    import numpy as np
    import pypdfium2 as pdfium

    from ppa.intake.pdf_cache import PDFIUM_LOCK
    from rapidocr_onnxruntime import RapidOCR

    engine = RapidOCR()
    with PDFIUM_LOCK:
        doc = pdfium.PdfDocument(str(pdf))
        n_pages = len(doc)
    pages = []
    for i in range(n_pages):
        with PDFIUM_LOCK:
            img = doc[i].render(scale=SCALE).to_pil().convert("RGB")
        result, _ = engine(np.asarray(img))
        pages.append((i + 1, _lines(result)))
        if progress:
            progress(i + 1, n_pages)
    cache.write_text(json.dumps(pages, ensure_ascii=False), encoding="utf-8")
    return pages
