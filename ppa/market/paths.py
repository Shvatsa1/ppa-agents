"""Where the market pack lives. The directory is gitignored under data/."""
from __future__ import annotations

import sqlite3
from contextlib import contextmanager
from pathlib import Path

from ppa.config import ROOT, setting


def pack_dir() -> Path:
    raw = setting("MARKET_PACK_DIR") or "data/market"
    path = Path(raw)
    if not path.is_absolute():
        path = ROOT / path
    return path


def pack_db() -> Path:
    return pack_dir() / "pack.sqlite"


def manifest_path() -> Path:
    return pack_dir() / "manifest.json"


def sqlite_uri(path: Path, mode: str) -> str:
    """Read-only opens must encode spaces. `TrueData - Copy` is a real path we open."""
    posix = path.resolve().as_posix().replace(" ", "%20")
    return f"file:{posix}?mode={mode}"


@contextmanager
def open_db(path: Path, *, readonly: bool):
    """Open and close. sqlite3's own context manager commits, and leaves the file locked on Windows."""
    conn = connect(path, readonly=readonly)
    try:
        yield conn
    finally:
        conn.close()


@contextmanager
def open_ro(path: Path):
    conn = sqlite3.connect(sqlite_uri(path, "ro"), uri=True)
    conn.execute("PRAGMA query_only=ON")
    try:
        yield conn
    finally:
        conn.close()


def connect(path: Path, *, readonly: bool) -> sqlite3.Connection:
    if readonly:
        conn = sqlite3.connect(sqlite_uri(path, "ro"), uri=True)
        conn.execute("PRAGMA query_only=ON")
        return conn
    conn = sqlite3.connect(path)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA synchronous=NORMAL")
    # 200 MB page cache. The build streams one symbol at a time; this cap is the bulk of its memory.
    conn.execute("PRAGMA cache_size=-200000")
    return conn
