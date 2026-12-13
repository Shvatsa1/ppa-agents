"""Save a download before it is parsed, and never overwrite an earlier copy."""
from __future__ import annotations

import hashlib
import json
from datetime import datetime, timezone
from pathlib import Path


def save_raw(directory: Path, stem: str, content: bytes, url: str, fmt: str) -> Path:
    day = datetime.now().strftime("%Y%m%d")
    return write_new(directory, f"{stem}_{day}", content, url, fmt)


def write_new(directory: Path, filename: str, content: bytes, url: str, fmt: str) -> Path:
    """Write `filename.fmt` and a sidecar. A name that already exists gets _2, _3, ..."""
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / f"{filename}.{fmt}"
    n = 2
    while path.exists():
        path = directory / f"{filename}_{n}.{fmt}"
        n += 1
    path.write_bytes(content)
    meta = {
        "url": url,
        "fetched_at_utc": datetime.now(timezone.utc).isoformat(),
        "format": fmt,
        "sha256": hashlib.sha256(content).hexdigest(),
    }
    Path(str(path) + ".meta.json").write_text(json.dumps(meta, indent=2), encoding="utf-8")
    return path
