#!/usr/bin/env python3
"""Read-only quota snapshots for the providers this hub actually uses.

DeepSeek balance is requested only when a key is present in the environment
or a read-only config, and only after an explicit refresh. The domestic Qwen
Token Plan is not polled on a timer: a local summary file is read, and one
explicit click may read that summary a single time. Codex, Grok, Gemini, and
Antigravity use local summary files only. Unknown usage stays null.

Browser sessions, secret stores, and proxy products are out of scope.
"""

from __future__ import annotations

import json
import math
import os
import re
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from threading import Lock
from urllib.request import Request, build_opener, HTTPRedirectHandler


OPERATOR_CLICK = "operator_click"
PUBLIC_FIELDS = (
    "provider",
    "display_name",
    "status",
    "used_percent",
    "remaining_display",
    "reset_at",
    "collected_at",
    "refresh_mode",
)
STATUSES = frozenset({"ok", "unconfigured", "unavailable", "stale"})
DEEPSEEK_BALANCE_URL = "https://api.deepseek.com/user/balance"
SNAPSHOT_MAX_AGE = timedelta(hours=6)
FUTURE_SKEW = timedelta(minutes=5)
MAX_SNAPSHOT_BYTES = 65536
MIN_REFRESH_INTERVAL = 30.0

_FORBIDDEN_PATH = re.compile(
    r"cookie|keychain|safe[\s_\-]*storage|login[\s_\-]*data|auth\.json|credentials",
    re.IGNORECASE,
)
_TIME = re.compile(
    r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d{1,6})?(?:Z|[+-]\d{2}:\d{2})"
)
_BALANCE = re.compile(r"\d+(?:\.\d{1,8})?")
_KEY = re.compile(r"[\x21-\x7e]{8,256}")
_DISPLAY = re.compile(r"^[\w .,%¥$€£+-]{1,64}$")
_LEAK = re.compile(r"sk-|bearer|cookie|api[_ -]?key|traceback", re.IGNORECASE)


class Provider:
    def __init__(self, provider, display_name, refresh_mode, filename):
        self.provider = provider
        self.display_name = display_name
        self.refresh_mode = refresh_mode
        self.filename = filename


PROVIDERS = (
    Provider("deepseek", "DeepSeek", "on_demand", "deepseek.json"),
    Provider("qwen_token_plan", "千问 Token Plan", "manual_only", "qwen_token_plan.json"),
    Provider("codex", "Codex", "snapshot", "codex.json"),
    Provider("grok", "Grok", "snapshot", "grok.json"),
    Provider("gemini", "Gemini", "snapshot", "gemini.json"),
    Provider("antigravity", "Antigravity", "snapshot", "antigravity.json"),
)
_BY_ID = {item.provider: item for item in PROVIDERS}
AUTOMATIC_POLLING = {item.provider: False for item in PROVIDERS}


class InteractiveOnly(RuntimeError):
    """The caller did not present an explicit operator click."""


class RateLimited(RuntimeError):
    """Another refresh is still inside the minimum interval."""


class Unavailable(RuntimeError):
    """A provider read failed without a public detail."""


class _Unreadable(Exception):
    """A local summary could not be used. The message stays empty."""


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


_OPENER = build_opener(_NoRedirect())


class RefreshGate:
    """One in-process gap between explicit refreshes. The first call is allowed."""

    def __init__(self, min_interval=MIN_REFRESH_INTERVAL, clock=None):
        self.min_interval = min_interval
        self.clock = clock or time.monotonic
        self._lock = Lock()
        self._next = None

    def allow(self):
        now = self.clock()
        with self._lock:
            if self._next is not None and now < self._next:
                return False
            self._next = now + self.min_interval
            return True


def allows_automatic_polling(provider):
    """No provider in this module is eligible for an unattended timer."""
    return bool(AUTOMATIC_POLLING.get(provider, False))


def empty_board(status="unconfigured"):
    return {"providers": [_empty(spec, status) for spec in PROVIDERS]}


def read_quota_status(*, root, vault, now=None, env=None, config=None, snapshot_dir=None, memory=None):
    """Return the current public board. This path never opens a network connection."""
    env = os.environ if env is None else env
    now = now or datetime.now(timezone.utc)
    config = _resolve_config(env, config, root, vault)
    directory = _snapshot_dir(root, vault, env, snapshot_dir)
    key = _configured_key(env, config)
    secrets = [key] if key else []
    remembered = _memory_rows(memory, secrets)
    rows = []
    for spec in PROVIDERS:
        fallback = "unavailable" if spec.provider == "deepseek" and key else "unconfigured"
        file_row = _provider_from_file(spec, directory, now, secrets, fallback)
        rows.append(_prefer(file_row, remembered.get(spec.provider)))
    return {"providers": rows}


def refresh_quota_status(
    trigger,
    *,
    root,
    vault,
    now=None,
    env=None,
    config=None,
    snapshot_dir=None,
    deepseek_query=None,
    qwen_query=None,
):
    """Refresh once after an operator click. Any other trigger stops first."""
    if trigger != OPERATOR_CLICK:
        raise InteractiveOnly("interactive_only")
    env = os.environ if env is None else env
    now = now or datetime.now(timezone.utc)
    config = _resolve_config(env, config, root, vault)
    directory = _snapshot_dir(root, vault, env, snapshot_dir)
    key = _configured_key(env, config)
    secrets = [key] if key else []
    rows = []
    for spec in PROVIDERS:
        if spec.provider == "deepseek":
            rows.append(_refresh_deepseek(spec, directory, now, key, secrets, deepseek_query))
        elif spec.provider == "qwen_token_plan":
            rows.append(_refresh_qwen(spec, directory, now, secrets, qwen_query))
        else:
            rows.append(_provider_from_file(spec, directory, now, secrets, "unconfigured"))
    return {"providers": rows}


def default_deepseek_query(api_key, opener=None):
    """GET the official balance endpoint. The key stays on the request header."""
    if not isinstance(api_key, str) or not api_key:
        raise Unavailable("unavailable")
    request = Request(
        DEEPSEEK_BALANCE_URL,
        headers={"Accept": "application/json", "User-Agent": "ai-hub-quota"},
        method="GET",
    )
    request.add_unredirected_header("Authorization", "Bearer " + api_key)
    client = opener or _OPENER
    try:
        with client.open(request, timeout=5) as response:
            raw = response.read(MAX_SNAPSHOT_BYTES + 1)
        if len(raw) > MAX_SNAPSHOT_BYTES:
            raise Unavailable("unavailable")
        payload = json.loads(raw.decode("utf-8"))
    except Unavailable:
        raise
    except Exception:
        raise Unavailable("unavailable") from None
    if not isinstance(payload, dict):
        raise Unavailable("unavailable")
    return payload


def _refresh_deepseek(spec, directory, now, key, secrets, query):
    if not key:
        return _provider_from_file(spec, directory, now, secrets, "unconfigured")
    caller = query or default_deepseek_query
    try:
        payload = caller(key)
    except Exception:
        return _empty(spec, "unavailable")
    return _project_deepseek(payload, now, spec, secrets)


def _refresh_qwen(spec, directory, now, secrets, query):
    caller = query or _default_qwen_query
    try:
        payload = caller(directory)
    except Exception:
        return _empty(spec, "unavailable")
    if payload is None:
        return _empty(spec, "unconfigured")
    if not isinstance(payload, dict):
        return _empty(spec, "unavailable")
    return _project_snapshot(spec, payload, now, secrets)


def _default_qwen_query(directory):
    """One local summary read. There is no network call on this path."""
    return _load_snapshot(directory, "qwen_token_plan.json")


def _provider_from_file(spec, directory, now, secrets, fallback):
    try:
        payload = _load_snapshot(directory, spec.filename)
    except _Unreadable:
        return _empty(spec, "unavailable")
    if payload is None:
        return _empty(spec, fallback)
    try:
        return _project_snapshot(spec, payload, now, secrets)
    except Exception:
        return _empty(spec, "unavailable")


def _project_deepseek(payload, now, spec, secrets):
    if not isinstance(payload, dict):
        return _empty(spec, "unavailable")
    infos = payload.get("balance_infos")
    if not isinstance(infos, list):
        return _empty(spec, "unavailable")
    chosen = None
    for currency in ("CNY", "USD"):
        for item in infos:
            if not isinstance(item, dict) or item.get("currency") != currency:
                continue
            amount = _balance(item.get("total_balance"))
            if amount is None:
                continue
            chosen = (amount, currency)
            break
        if chosen:
            break
    if chosen is None:
        return _empty(spec, "unavailable")
    amount, currency = chosen
    remaining = _display(f"{amount} {currency}", secrets)
    if remaining is None:
        return _empty(spec, "unavailable")
    return _row(
        spec,
        status="ok",
        used_percent=None,
        remaining_display=remaining,
        reset_at=None,
        collected_at=_format_time(now),
    )


def _project_snapshot(spec, raw, now, secrets):
    collected = _parse_time(raw.get("collected_at"))
    if collected is None or collected - now > FUTURE_SKEW:
        return _empty(spec, "unavailable")
    status = "stale" if now - collected > SNAPSHOT_MAX_AGE else "ok"
    used = _percent(raw.get("used_percent")) if "used_percent" in raw else None
    return _row(
        spec,
        status=status,
        used_percent=used,
        remaining_display=_display(raw.get("remaining_display"), secrets),
        reset_at=_format_time(_parse_time(raw.get("reset_at"))),
        collected_at=_format_time(collected),
    )


def _row(spec, *, status, used_percent, remaining_display, reset_at, collected_at):
    return {
        "provider": spec.provider,
        "display_name": spec.display_name,
        "status": status if status in STATUSES else "unavailable",
        "used_percent": used_percent,
        "remaining_display": remaining_display,
        "reset_at": reset_at,
        "collected_at": collected_at,
        "refresh_mode": spec.refresh_mode,
    }


def _empty(spec, status):
    return _row(
        spec,
        status=status if status in STATUSES else "unavailable",
        used_percent=None,
        remaining_display=None,
        reset_at=None,
        collected_at=None,
    )


def _percent(value):
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    if isinstance(value, float) and not math.isfinite(value):
        return None
    if value < 0 or value > 100:
        return None
    if isinstance(value, float) and value.is_integer():
        return int(value)
    return value


def _balance(value):
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, int):
        return None if value < 0 else str(value)
    if isinstance(value, float):
        if not math.isfinite(value) or value < 0:
            return None
        text = format(value, "f").rstrip("0").rstrip(".")
        return text or "0"
    if isinstance(value, str) and _BALANCE.fullmatch(value.strip()):
        return value.strip()
    return None


def _display(value, secrets):
    if not isinstance(value, str):
        return None
    text = " ".join(value.split())
    if not text or len(text) > 64 or not _DISPLAY.fullmatch(text) or _LEAK.search(text):
        return None
    lowered = text.lower()
    for secret in secrets:
        if isinstance(secret, str) and secret and secret.lower() in lowered:
            return None
    return text


def _parse_time(value):
    if not isinstance(value, str) or not _TIME.fullmatch(value):
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return None
    return parsed.astimezone(timezone.utc)


def _format_time(value):
    if value is None:
        return None
    return value.astimezone(timezone.utc).isoformat(timespec="seconds")


def _configured_key(env, config):
    for name in ("DEEPSEEK_API_KEY", "DEEPSEEK_KEY"):
        cleaned = _clean_key(env.get(name) if isinstance(env, dict) or hasattr(env, "get") else None)
        if cleaned:
            return cleaned
    if isinstance(config, dict):
        return _clean_key(config.get("deepseek_api_key"))
    return ""


def _clean_key(value):
    if not isinstance(value, str):
        return ""
    token = value.strip()
    if not _KEY.fullmatch(token):
        return ""
    return token


def _resolve_config(env, config, root, vault):
    if config is not None:
        return config if isinstance(config, dict) else {}
    return _load_config(env, root, vault)


def _load_config(env, root, vault):
    raw = env.get("AI_HUB_QUOTA_CONFIG", "") if hasattr(env, "get") else ""
    if not isinstance(raw, str) or not raw.strip() or _FORBIDDEN_PATH.search(raw):
        return {}
    raw = raw.strip()
    path = Path(raw)
    if path.is_absolute():
        candidates = [path]
    elif _relative(raw):
        candidates = [Path(vault) / raw, Path(root) / raw]
    else:
        return {}
    for candidate in candidates:
        loaded = _read_config(candidate, (Path(vault), Path(root)))
        if loaded is not None:
            return loaded
    return {}


def _read_config(path, bases):
    try:
        if path.is_symlink() or not path.is_file():
            return None
        resolved = path.resolve()
        if _FORBIDDEN_PATH.search(str(resolved)) or not any(_inside(resolved, base) for base in bases):
            return None
        if path.stat().st_size > MAX_SNAPSHOT_BYTES:
            return {}
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError):
        return {}
    if not isinstance(value, dict):
        return {}
    key = _clean_key(value.get("deepseek_api_key"))
    return {"deepseek_api_key": key} if key else {}


def _snapshot_dir(root, vault, env, override):
    if override is not None:
        return _existing_dir(Path(override), bases=None)
    raw = env.get("AI_HUB_QUOTA_DIR", "") if hasattr(env, "get") else ""
    raw = raw.strip() if isinstance(raw, str) else ""
    bases = (Path(vault), Path(root))
    if raw:
        if _FORBIDDEN_PATH.search(raw):
            return None
        path = Path(raw)
        if path.is_absolute():
            return _existing_dir(path, bases)
        if not _relative(raw):
            return None
        for base in bases:
            found = _existing_dir(base / raw, bases)
            if found is not None:
                return found
        return None
    for base in bases:
        found = _existing_dir(base / "outputs" / "quota", bases)
        if found is not None:
            return found
    return None


def _existing_dir(path, bases):
    if _FORBIDDEN_PATH.search(str(path)):
        return None
    try:
        if path.is_symlink() or not path.is_dir():
            return None
        resolved = path.resolve()
    except OSError:
        return None
    if _FORBIDDEN_PATH.search(str(resolved)):
        return None
    if bases is not None and not any(_inside(resolved, base) for base in bases):
        return None
    return resolved


def _load_snapshot(directory, name):
    if directory is None:
        return None
    if not re.fullmatch(r"[A-Za-z0-9_.-]+", name) or _FORBIDDEN_PATH.search(name):
        raise _Unreadable()
    path = directory / name
    try:
        if path.is_symlink():
            raise _Unreadable()
        if not path.exists():
            return None
        if not path.is_file():
            raise _Unreadable()
        resolved = path.resolve()
        if not resolved.is_relative_to(directory) or path.stat().st_size > MAX_SNAPSHOT_BYTES:
            raise _Unreadable()
        value = json.loads(path.read_text(encoding="utf-8"))
    except _Unreadable:
        raise
    except (OSError, UnicodeError, json.JSONDecodeError):
        raise _Unreadable()
    if not isinstance(value, dict):
        raise _Unreadable()
    return value


def _memory_rows(memory, secrets):
    rows = memory.get("providers") if isinstance(memory, dict) else None
    if not isinstance(rows, list):
        return {}
    found = {}
    for item in rows:
        if not isinstance(item, dict):
            continue
        spec = _BY_ID.get(item.get("provider"))
        if spec is None or spec.provider in found:
            continue
        found[spec.provider] = _sanitize_public_row(spec, item, secrets)
    return found


def _sanitize_public_row(spec, item, secrets):
    status = item.get("status")
    collected = _format_time(_parse_time(item.get("collected_at")))
    if collected is None:
        return _empty(spec, "unconfigured" if status == "unconfigured" else "unavailable")
    if status not in STATUSES or status == "unconfigured":
        status = "unavailable"
    return _row(
        spec,
        status=status,
        used_percent=_percent(item.get("used_percent")) if "used_percent" in item else None,
        remaining_display=_display(item.get("remaining_display"), secrets),
        reset_at=_format_time(_parse_time(item.get("reset_at"))),
        collected_at=collected,
    )


def _prefer(file_row, remembered):
    if remembered is None:
        return file_row
    file_time = file_row.get("collected_at")
    remembered_time = remembered.get("collected_at")
    if file_time and (not remembered_time or file_time >= remembered_time):
        return file_row
    if remembered_time:
        return remembered
    return file_row


def _inside(path, base):
    try:
        root = Path(base).resolve()
    except OSError:
        return False
    return path == root or path.is_relative_to(root)


def _relative(value):
    return (
        isinstance(value, str)
        and not re.match(r"^[A-Za-z]:", value)
        and "\\" not in value
        and "\x00" not in value
        and all(part not in ("", ".", "..") for part in value.split("/"))
    )
