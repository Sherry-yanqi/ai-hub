"""Resolve the configured vault only when a caller needs a default path."""
import os
from pathlib import Path


def vault_dir() -> Path:
    value = os.environ.get("JARVIS_VAULT_DIR", "").strip()
    if not value:
        raise RuntimeError("JARVIS_VAULT_DIR 未配置或为空，请设置 export JARVIS_VAULT_DIR=<VAULT_DIR>")
    return Path(value)
