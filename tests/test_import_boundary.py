"""ppa/ is the engine: it imports nothing from the web app (app/, fastapi, starlette, jinja2, uvicorn) or from a
host platform (backend). The one exception is the command-line entry point, ppa/__main__.py, whose `serve`
command starts the web server."""
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
FORBIDDEN = re.compile(r"^\s*(?:from|import)\s+(app|fastapi|starlette|jinja2|uvicorn|backend)\b", re.M)
ENTRY_POINT = ROOT / "ppa" / "__main__.py"


def test_engine_has_no_web_or_platform_imports():
    hits = []
    for p in sorted((ROOT / "ppa").rglob("*.py")):
        if p == ENTRY_POINT:
            continue
        for m in FORBIDDEN.finditer(p.read_text(encoding="utf-8")):
            hits.append(f"{p.relative_to(ROOT)}: {m.group(0).strip()}")
    assert hits == []


def test_the_check_would_catch_one():
    assert FORBIDDEN.search("    from fastapi import APIRouter") and FORBIDDEN.search("import app.web")
    assert not FORBIDDEN.search("from ppa.apply import x") and not FORBIDDEN.search("import applications")
