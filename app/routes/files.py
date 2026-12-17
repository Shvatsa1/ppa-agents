"""Uploads: save, profile, tag role, override sheet classification, remove."""
from __future__ import annotations

import shutil
from pathlib import Path

from fastapi import APIRouter, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import HTMLResponse

from app.web import templates, workspace_context
from ppa import config
from ppa.intake import about
from ppa.intake.profiler import kind_of, profile_file
from ppa.intake.uploads import assign_role, note_model_upload, safe_name as _safe_name, unique_dest
from ppa.state import store
from ppa.state.models import FileRecord, RunEvent

router = APIRouter()

# Upload limits, shown on the upload area. Override with PPA_MAX_FILES / PPA_MAX_FILE_MB in local/.env.
MAX_FILES = int(config.setting("PPA_MAX_FILES", "20") or 20)
MAX_FILE_MB = int(config.setting("PPA_MAX_FILE_MB", "50") or 50)
MAX_BYTES = MAX_FILE_MB * 1024 * 1024
templates.env.globals.update(MAX_FILES=MAX_FILES, MAX_FILE_MB=MAX_FILE_MB)
ROLES = {"client_data", "customer_list", "template", "spa", "deal_doc", "market_data", "other",
         "order_book", "headcount", "tax_report", "model", "business_profile"}


FS_KINDS = {"fs_historic": "financial_statements", "fs_projection": "projections"}


def _files_panel(request: Request, deal_id: str):
    resp = templates.TemplateResponse(request, "partials/files.html", workspace_context(store.load(deal_id)))
    resp.headers["HX-Trigger-After-Settle"] = "files-changed"     # refresh the summary tiles
    return resp


@router.post("/deals/{deal_id}/files", response_class=HTMLResponse)
async def upload(request: Request, deal_id: str, files: list[UploadFile] = File(...)):
    state = store.load(deal_id)  # 404s via exception if the deal is unknown
    named = [f for f in files if f.filename]
    if len(state.files) + len(named) > MAX_FILES:
        raise HTTPException(413, f"A deal holds up to {MAX_FILES} files: it has {len(state.files)}, "
                                 f"and {len(named)} more were added. Remove some first.")
    dest_dir = store.upload_dir(deal_id)
    dest_dir.mkdir(parents=True, exist_ok=True)
    records = []
    for up in files:
        if not up.filename:
            continue
        name = _safe_name(up.filename)
        dest = unique_dest(dest_dir, name)
        size = 0
        with dest.open("wb") as fh:
            while chunk := await up.read(1024 * 1024):
                size += len(chunk)
                if size > MAX_BYTES:
                    fh.close()
                    dest.unlink(missing_ok=True)
                    raise HTTPException(413, f"{up.filename} is larger than {MAX_FILE_MB} MB")
                fh.write(chunk)
        kind = kind_of(name)
        rec = profile_file(dest, FileRecord(name=dest.name, original_name=up.filename, kind=kind,
                                            size_bytes=size, role="other"))
        rec.role = assign_role(up.filename, kind, [s.name for s in rec.sheets])
        records.append((rec, dest))

    with store.edit(deal_id) as state:
        for rec, dest in records:
            state.files.append(rec)
            note_model_upload(state, rec, dest)
            store.log_event(state, RunEvent(kind="upload", message=rec.original_name,
                                            data={"kind": rec.kind, "role": rec.role}))
    from ppa.workbook import store as workbook
    (workbook.folder(deal_id) / "answering.json").unlink(missing_ok=True)      # new files are confirmed first
    about.start(deal_id)
    return _files_panel(request, deal_id)


@router.post("/deals/{deal_id}/files/{name}/role", response_class=HTMLResponse)
def set_role(request: Request, deal_id: str, name: str, role: str = Form(...)):
    choice = role
    kind = FS_KINDS.get(role)               # historical and projected statements share one role
    role = "client_data" if kind else role
    if role not in ROLES:
        raise HTTPException(400, "bad role")
    with store.edit(deal_id) as state:
        f = next((f for f in state.files if f.name == name), None)
        if f is None:
            raise HTTPException(404)
        was_held = f.held
        before = (f.role, f.file_kind if f.role == "client_data" else None)
        about.set_by_user(f, role)
        if kind:
            f.file_kind = kind
        changed = before != (f.role, f.file_kind if f.role == "client_data" else None)
        store.log_event(state, RunEvent(kind="override", message=f"{f.original_name} = {choice}"))
    if was_held or changed:
        about.rerun_after_choice(deal_id, f)
    return _files_panel(request, deal_id)


@router.post("/deals/{deal_id}/files/{name}/sheets/{sheet:path}/class", response_class=HTMLResponse)
def set_sheet_class(request: Request, deal_id: str, name: str, sheet: str, classification: str = Form(...)):
    with store.edit(deal_id) as state:
        f = next((f for f in state.files if f.name == name), None)
        sh = next((s for s in (f.sheets if f else []) if s.name == sheet), None)
        if sh is None:
            raise HTTPException(404)
        sh.classification, sh.classification_confidence = classification, "high"
        sh.classification_overridden = True
        store.log_event(state, RunEvent(kind="override", message=f"{f.original_name} › {sheet} = {classification}"))
    return _files_panel(request, deal_id)


@router.delete("/deals/{deal_id}/files/{name}", response_class=HTMLResponse)
def remove(request: Request, deal_id: str, name: str):
    with store.edit(deal_id) as state:
        state.files = [f for f in state.files if f.name != name]
    path = store.upload_dir(deal_id) / Path(name).name
    if path.exists():
        path.unlink()
    return _files_panel(request, deal_id)


def purge_uploads(deal_id: str) -> None:  # used by tests / future retention job
    shutil.rmtree(store.upload_dir(deal_id), ignore_errors=True)
