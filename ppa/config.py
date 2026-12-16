"""Configuration loader.

Order of precedence (CLAUDE.md section 2.8):
  * YAML: config/<name>.yaml, then local/<name>.yaml deep-merged on top.
  * Env:  .env, then local/.env, then real environment variables (highest).

`local/` is gitignored, so laptop-specific edits never conflict with `git pull`.
"""
from __future__ import annotations

import os
from functools import lru_cache
from pathlib import Path
from typing import Any

import yaml
from dotenv import dotenv_values

ROOT = Path(__file__).resolve().parent.parent
CONFIG_DIR = ROOT / "config"
LOCAL_DIR = ROOT / "local"
DATA_DIR = Path(os.environ.get("PPA_DATA_DIR", ROOT / "data"))


def deep_merge(base: Any, override: Any) -> Any:
    """Dicts merge recursively; any other type in `override` replaces `base`."""
    if isinstance(base, dict) and isinstance(override, dict):
        out = dict(base)
        for k, v in override.items():
            out[k] = deep_merge(base.get(k), v) if k in base else v
        return out
    return override if override is not None else base


def load_yaml(name: str, config_dir: Path = CONFIG_DIR, local_dir: Path = LOCAL_DIR) -> dict:
    """Load config/<name>.yaml with local/<name>.yaml layered on top. Missing files are empty."""
    result: dict = {}
    for d in (config_dir, local_dir):
        p = d / f"{name}.yaml"
        if p.exists():
            with p.open(encoding="utf-8") as fh:
                result = deep_merge(result, yaml.safe_load(fh) or {})
    return result


@lru_cache(maxsize=1)
def env() -> dict[str, str]:
    values: dict[str, str] = {}
    for p in (ROOT / ".env", LOCAL_DIR / ".env"):
        if p.exists():
            values.update({k: v for k, v in dotenv_values(p).items() if v is not None})
    for k in values:
        if k in os.environ:
            values[k] = os.environ[k]
    return values


def setting(key: str, default: str | None = None) -> str | None:
    return os.environ.get(key) or env().get(key, default)


def file_setting(key: str) -> str | None:
    """The value written in .env or local/.env, even when the shell exports a different one."""
    found = None
    for p in (ROOT / ".env", LOCAL_DIR / ".env"):
        if p.exists():
            found = dotenv_values(p).get(key) or found
    return found
def flag(key: str, default: bool = False) -> bool:
    """A boolean setting. Environment wins, then config/platform.yaml, then `default`."""
    raw = os.environ.get(key)
    if raw is None or str(raw).strip() == "":
        raw = env().get(key)
    if raw is not None and str(raw).strip() != "":
        return str(raw).strip().lower() in ("1", "true", "yes", "on")
    data = load_yaml("platform")
    if key in data:
        return bool(data[key])
    return default
