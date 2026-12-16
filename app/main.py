"""FastAPI app. Start with run.sh / run.bat, or: python -m ppa serve"""
from __future__ import annotations

from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles

from app.routes import api, page, case, deals, evidence, files, issues, review, sheet, workbook
from app import web
from app.web import APP_DIR

app = FastAPI(title="PPA Workbench", docs_url=None, redoc_url=None)
app.mount("/static", StaticFiles(directory=str(APP_DIR / "static")), name="static")
app.include_router(api.router)
app.include_router(page.router)
app.include_router(workbook.router)
app.include_router(case.router)
app.include_router(deals.router)
app.include_router(files.router)
app.include_router(review.router)
app.include_router(evidence.router)
app.include_router(sheet.router)
app.include_router(issues.router)


@app.get("/brand/logo.svg", include_in_schema=False)
def brand_logo() -> FileResponse:
    if not web.BRAND_LOGO.is_file():
        raise HTTPException(404)
    return FileResponse(web.BRAND_LOGO, media_type="image/svg+xml")


@app.get("/healthz")
def healthz() -> dict:
    return {"ok": True}
