"""Where an agent's input files come from and where its run outputs go.

Agents never build upload or run paths themselves: they ask `ctx.inputs` for an uploaded file and hand bytes to
`ctx.outputs`. The local implementation wraps today's folders (`data/uploads/<deal>`, `data/runs/<deal>/<ts>`);
another host (a per-run temporary folder fed from blob storage, say) implements the same two protocols.
"""
from __future__ import annotations

from pathlib import Path
from typing import Protocol, runtime_checkable


@runtime_checkable
class InputStore(Protocol):
    def list(self) -> list[str]: ...                 # stored file names (FileRecord.name)

    def path(self, file_id: str) -> Path: ...        # a local path the readers can open

    def role(self, file_id: str) -> str | None: ...  # client_data, customer_list, template...


@runtime_checkable
class OutputStore(Protocol):
    def put(self, name: str, data: bytes) -> str: ...   # stores bytes under a relative name; returns that name

    def path(self, name: str) -> Path: ...              # a local path for writers that save files themselves


class LocalInputs:
    def __init__(self, folder: Path, roles: dict[str, str] | None = None):
        self.folder, self._roles = Path(folder), roles or {}

    def list(self) -> list[str]:
        return sorted(p.name for p in self.folder.iterdir() if p.is_file()) if self.folder.exists() else []

    def path(self, file_id: str) -> Path:
        p = self.folder / file_id
        if p.resolve().parent != self.folder.resolve():
            raise ValueError(f"not an uploaded file name: {file_id!r}")
        return p

    def role(self, file_id: str) -> str | None:
        return self._roles.get(file_id)


class LocalOutputs:
    def __init__(self, folder: Path):
        self.folder = Path(folder)

    def path(self, name: str) -> Path:
        p = (self.folder / name)
        if not p.resolve().is_relative_to(self.folder.resolve()):
            raise ValueError(f"output name escapes the run folder: {name!r}")
        p.parent.mkdir(parents=True, exist_ok=True)
        return p

    def put(self, name: str, data: bytes) -> str:
        self.path(name).write_bytes(data)
        return name
