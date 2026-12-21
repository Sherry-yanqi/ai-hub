"""Resolve the configured vault only when a caller needs a default path."""
import os
from pathlib import Path


def vault_dir() -> Path:
    value = os.environ.get("JARVIS_VAULT_DIR", "").strip()
    if not value:
        raise RuntimeError("JARVIS_VAULT_DIR 未配置或为空，请设置 export JARVIS_VAULT_DIR=<VAULT_DIR>")
    try:
        path = Path(value).expanduser()
        if path.is_dir():
            return path
    except (RuntimeError, OSError) as exc:
        raise RuntimeError(f"无法解析或检查 JARVIS_VAULT_DIR={value!r}") from exc
    raise RuntimeError(f"JARVIS_VAULT_DIR={value!r} 不是有效目录")
