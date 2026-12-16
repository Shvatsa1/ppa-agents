"""Evidence drawer and document viewer: every figure shown on the document it came from."""
from __future__ import annotations

from urllib.parse import quote

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import FileResponse, HTMLResponse, RedirectResponse

from app import evidence as E
from app.web import templates, view_globals
from ppa.state import store
from ppa.state.models import SourceRef

router = APIRouter()

VIEWABLE = {"excel", "csv", "pdf"}


def _load(deal_id: str):
    try:
        return store.load(deal_id)
    except (FileNotFoundError, ValueError):
        raise HTTPException(404, "Deal not found")


def _over_case(request: Request, deal_id: str):
    """An evidence panel opened as a page of its own: show it over the case instead."""
    if request.headers.get("sec-fetch-dest") == "document":
        return RedirectResponse(f"/deals/{quote(deal_id)}?view=agents&evidence={quote(str(request.url.path) + '?' + request.url.query, safe='')}")
    return None


def _file(state, name: str):
    rec = E.file_record(state, name)
    path = E.file_path(state, rec) if rec else None
    if path is None:
        raise HTTPException(404, "File not found")
    return rec, path


@router.get("/deals/{deal_id}/evidence/cell", response_class=HTMLResponse)
def cell(request: Request, deal_id: str, fid: str, period: str):
    if page := _over_case(request, deal_id):
        return page
    state = _load(deal_id)
    try:
        ev = E.cell_evidence(state, fid, period)
    except KeyError:
        raise HTTPException(404, "Unknown FSA line")
    return templates.TemplateResponse(request, "partials/evidence.html", {**view_globals(state), "ev": ev})


def _outside_source(ref: SourceRef) -> dict:
    """A source that is not an uploaded document (a market-data series, a published table, a default). Only
    the name a reader can recognise is shown: never a folder path, and never our own data store's name."""
    from pathlib import PureWindowsPath
    name = PureWindowsPath(ref.file or "").name
    if name.lower().endswith((".sqlite", ".db", ".json", ".jsonl", ".parquet")) or name in ("default", "consultant"):
        name = ""
    return {"file": name, "sheet": ref.sheet, "cell": ref.cell, "page": ref.page, "quote": ref.quote}


# Agent sections a figure in the Valuation agents panels may point into.
_FIGURE_ROOTS = ("comparables.", "wacc.", "consideration_fv.", "dcf.", "intangibles.")


@router.get("/deals/{deal_id}/evidence/figure", response_class=HTMLResponse)
def figure(request: Request, deal_id: str, path: str, label: str = "", agent: str = ""):
    """A valuation agent's figure: its value, the agent's reasoning, and each source, with the uploaded
    document opened at the cell or page where it was read."""
    from app.results import figure_at, fmt
    if not path.startswith(_FIGURE_ROOTS):
        raise HTTPException(404, "Unknown figure")
    if page := _over_case(request, deal_id):
        return page
    state = _load(deal_id)
    v, questions = figure_at(state, path)
    if v is None:
        raise HTTPException(404, "Unknown figure")
    cache: dict = {}
    files, other = [], []
    for i, raw in enumerate(v.get("sources") or []):
        try:
            ref = raw if isinstance(raw, SourceRef) else SourceRef.model_validate(raw)
        except Exception:
            continue
        if E.file_record(state, ref.file):
            files.append(E.source_view(state, E.loc_of(ref), cache, preview=i < 4))
        else:
            other.append(_outside_source(ref))
    unit = v.get("unit")
    ctx = {**view_globals(state), "label": label or path.rsplit(".", 1)[-1], "agent": agent,
           "text": fmt(v.get("value"), unit), "v": v, "files": files, "other": other, "questions": questions,
           "unit_label": "" if unit in ("decimal", "%", "x", None, "") else E.units.LABELS.get(unit, unit)}
    return templates.TemplateResponse(request, "partials/evidence_figure.html", ctx)


@router.get("/deals/{deal_id}/evidence/mapping", response_class=HTMLResponse)
def mapping(request: Request, deal_id: str, mid: str):
    if page := _over_case(request, deal_id):
        return page
    state = _load(deal_id)
    try:
        me = E.mapping_evidence(state, mid)
    except KeyError:
        raise HTTPException(404, "Unknown line")
    return templates.TemplateResponse(request, "partials/evidence_mapping.html", {**view_globals(state), "me": me})


@router.get("/deals/{deal_id}/evidence/total", response_class=HTMLResponse)
def total(request: Request, deal_id: str, key: str, period: str):
    """A failed check's evidence: the client's reported total on its own document, not the first line under it."""
    state = _load(deal_id)
    try:
        te = E.total_evidence(state, key, period)
    except KeyError:
        raise HTTPException(404, "This check is no longer there.")
    return templates.TemplateResponse(request, "partials/evidence_total.html", {**view_globals(state), "te": te})


@router.get("/deals/{deal_id}/docs")
def docs_home(deal_id: str):
    state = _load(deal_id)
    first = next((f for f in state.files if f.kind in VIEWABLE and f.role != "template"), None)
    if first is None:
        return RedirectResponse(f"/deals/{deal_id}?step=documents", status_code=303)
    return RedirectResponse(f"/deals/{deal_id}/docs/{first.name}", status_code=303)


def _focus_loc(state, focus: str | None):
    """A mapping id / row key ("file|sheet|B4", "file|p2|L17") as a location."""
    if not focus:
        return None, None
    m = next((m for m in state.mapping_log if m.id == focus), None)
    if m is not None:
        return E.loc_of(m.source, m.id), m.id
    parts = focus.split("|")
    if len(parts) == 3:
        if parts[1].startswith("p") and parts[2].startswith("L"):
            return E.loc_of(SourceRef(file=parts[0]), focus), None
        return E.loc_of(SourceRef(file=parts[0], sheet=parts[1], cell=parts[2])), None
    return None, None


@router.get("/deals/{deal_id}/docs/{name}", response_class=HTMLResponse)
def doc(request: Request, deal_id: str, name: str, sheet: str | None = None, cell: str | None = None,
        page: int | None = None, line: int | None = None, focus: str | None = None):
    state = _load(deal_id)
    rec, path = _file(state, name)
    floc, fmid = _focus_loc(state, focus)
    if floc:
        sheet, cell, page, line = floc.sheet or sheet, floc.cell or cell, floc.page or page, floc.line or line
    marks = E.marks_for(state, rec.original_name)
    labels = {m.id: m for m in state.mapping_log if m.source.file == rec.original_name}

    ctx = {**view_globals(state), "current": rec, "grid": None, "pages": None, "parts": [], "focus_cell": None}
    viewable = [f for f in state.files if f.kind in VIEWABLE and f.role != "template"]
    counts = E.doc_counts(state)
    ctx["docs"] = [{"name": f.name, "original_name": f.original_name, "kind": f.kind,
                    "ext": f.original_name.rsplit(".", 1)[-1][:4] if "." in f.original_name else f.kind,
                    "count": counts.get(f.original_name, 0)} for f in viewable]

    items = []
    if rec.kind in ("excel", "csv"):
        names = E.sheet_names(path)
        cur = sheet if sheet in names else None
        if cur is None:          # open on the sheet with the most extracted figures
            by_sheet = {n: sum(1 for mk in marks if mk.loc.sheet == n and mk.kind == "value") for n in names}
            cur = max(names, key=lambda n: by_sheet[n]) if names else None
        ctx["parts"] = [{"label": n, "on": n == cur, "href": f"/deals/{deal_id}/docs/{quote(rec.name)}?sheet={quote(n, safe='')}",
                         "count": sum(1 for mk in marks if mk.loc.sheet == n and mk.kind == "value")} for n in names]
        ctx["grid"] = E.sheet_view(path, cur, marks, focus=cell.upper() if cell else None)
        ctx["focus_cell"] = cell.upper() if cell else None
        for mid, m in labels.items():
            loc = E.loc_of(m.source, mid)
            if loc.sheet not in (None, ctx["grid"]["sheet"]):
                continue
            items.append({"mid": mid, "label": m.source_label, "where": loc.cell or "", "anchor": f"c-{loc.cell}",
                          "fsa": E.fsa_label(m.fsa_id), "focus": mid == fmid or (cell and loc.cell == cell.upper()),
                          "sort": (loc.row or 0, loc.col or 0)})
    elif rec.kind == "pdf":
        n = E.pdf_page_count(path)
        pages = sorted({mk.loc.page for mk in marks if mk.loc.kind == "pdf" and mk.loc.page} | ({page} if page else set()))
        pages = [p for p in pages if 1 <= p <= n] or list(range(1, min(n, 3) + 1))
        ctx["parts"] = [{"label": f"Page {p}", "on": p == page, "href": f"#page-{p}",
                         "count": sum(1 for mk in marks if mk.loc.page == p and mk.kind == "value")} for p in pages]
        ctx["pages"] = [{"page": p, **E.page_boxes(path, p, marks, focus_line=line if p == page else None,
                                                   order=E.period_order(state, rec.original_name, p))} for p in pages]
        for mid, m in labels.items():
            loc = E.loc_of(m.source, mid)
            items.append({"mid": mid, "label": m.source_label, "where": f"p.{loc.page} line {loc.line}",
                          "anchor": f"line-{loc.page}-{loc.line}", "fsa": E.fsa_label(m.fsa_id),
                          "focus": mid == fmid or (loc.page == page and loc.line == line),
                          "sort": (loc.page or 0, loc.line or 0)})
    items.sort(key=lambda it: it["sort"])
    ctx["items"] = items
    return templates.TemplateResponse(request, "docs.html", ctx)


@router.get("/deals/{deal_id}/docs/{name}/page/{page_no}.png")
def page_image(deal_id: str, name: str, page_no: int):
    state = _load(deal_id)
    rec, path = _file(state, name)
    if rec.kind != "pdf":
        raise HTTPException(404)
    png = E.page_png(state, path, page_no)
    if png is None:
        raise HTTPException(404)
    return FileResponse(png, media_type="image/png", headers={"Cache-Control": "private, max-age=86400"})


@router.get("/deals/{deal_id}/docs/{name}/raw")
def raw(deal_id: str, name: str):
    state = _load(deal_id)
    rec, path = _file(state, name)
    return FileResponse(path, filename=rec.original_name)
