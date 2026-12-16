"""What was read from a PDF, kept on disk so one document is read once.

An annual report takes minutes to read, and several agents need the same one, in one run and again after every
answered question. Results are stored as JSON under DATA_DIR/cache/pdf, keyed by the file's content, the
display name and the code that read it: a changed file or a changed reader is read afresh. The cache holds
client text, so it stays under data/ (gitignored). Deleting the folder is always safe.

PDFIUM_LOCK: pypdfium2 must not be used from two threads at once, and agents now run side by side.
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import threading
import uuid
from functools import lru_cache
from pathlib import Path
from typing import Any, Callable

from ppa import config

PDFIUM_LOCK = threading.RLock()
_guard = threading.Lock()
_locks: dict[str, threading.Lock] = {}
_log = logging.getLogger(__name__)


def _lock_pdfium_cleanup() -> None:
    """Python may free a PDF page on any thread, at any moment. That call into pdfium takes the lock too;
    without it two threads enter the library together and the whole process is killed."""
    from pypdfium2.internal import bases
    free = bases._close_template
    if getattr(free, "takes_lock", False):
        return

    def locked(*args, **kwargs):
        with PDFIUM_LOCK:
            parent = args[4] if len(args) > 4 else None
            if parent is not None and parent._tree_closed():      # the document closed its pages already
                return None
            return free(*args, **kwargs)
    locked.takes_lock = True
    bases._close_template = locked


_lock_pdfium_cleanup()


@lru_cache(maxsize=32)
def _code_hash(files: tuple[str, ...]) -> str:
    h = hashlib.sha256()
    for f in files:
        h.update(Path(f).read_bytes())
    return h.hexdigest()


def _key(kind: str, path: Path, name: str, code: tuple[str, ...]) -> str:
    h = hashlib.sha256(f"{kind}|{name}|{_code_hash(code)}|".encode())
    with path.open("rb") as fh:
        for block in iter(lambda: fh.read(1 << 20), b""):
            h.update(block)
    return h.hexdigest()[:40]


def _file(kind: str, key: str) -> Path:
    return config.DATA_DIR / "cache" / "pdf" / f"{kind}-{key}.json"


def has(kind: str, path: Path, name: str, code: tuple[str, ...]) -> bool:
    return _file(kind, _key(kind, path, name, code)).exists()


def cached(kind: str, path: Path, name: str, code: tuple[str, ...], read: Callable[[], Any]) -> Any:
    """read()'s result (JSON-serialisable), from the cache when there. Two agents asking for the same document
    at the same time read it once: the second waits. A cache that cannot be written never fails the read."""
    key = _key(kind, path, name, code)
    with _guard:
        lock = _locks.setdefault(key, threading.Lock())
    with lock:
        f = _file(kind, key)
        if f.exists():
            try:
                return json.loads(f.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                pass                                   # damaged: read the document again
        data = read()
        try:
            f.parent.mkdir(parents=True, exist_ok=True)
            tmp = f.with_name(f"{f.name}.{os.getpid()}-{uuid.uuid4().hex[:6]}.tmp")
            tmp.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
            tmp.replace(f)
        except (OSError, TypeError, ValueError) as exc:
            _log.warning("PDF cache not written: %s", exc)
        return data
