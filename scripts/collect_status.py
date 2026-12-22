#!/usr/bin/env python3
"""Collect a local status snapshot and a whitelist-only external summary.

Sync default is one-way, from the declared writer to the other directory.
`AI_HUB_SYNC_MODE=off` disables copying. `AI_HUB_SYNC_MODE=bidirectional`
is the explicit rollback and can overwrite either side by mtime; it still
never copies sector card files. Unknown mode values stay on one-way.

Authority (one-way):
- workspace: this repo's collectors write `system_status*`, curated radar
  outputs, and the radar archive. Copy only workspace -> vault.
- vault: no synced product uses this default. Sector cards stay in Vault
  and are excluded from every mode, including rollback.
- unset: authority is not designated (known forks such as quant signals).
  One-way mode does not copy them.
- excluded: `outputs/sector_cards.json` and `outputs/.sector-cards*`.
"""
from __future__ import annotations

import json
import math
import os
import re
import shutil
import subprocess
import sys
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from tempfile import NamedTemporaryFile

if __package__:
    from .vault_paths import vault_dir as configured_vault
else:
    from vault_paths import vault_dir as configured_vault

BASE_DIR = Path(__file__).resolve().parent.parent
OUT_STATUS_NAME = "outputs/system_status.json"
OUT_SUMMARY_NAME = "outputs/system_status.summary.json"
SNAPSHOT_FRESH_HOURS = 6.0
MTIME_SKEW_SECONDS = 1.0
MODULE_CODE = "ai-hub"

SYNC_MODE_ONE_WAY = "one_way"
SYNC_MODE_OFF = "off"
SYNC_MODE_BIDIRECTIONAL = "bidirectional"
DEFAULT_SYNC_MODE = SYNC_MODE_ONE_WAY
SYNC_MODES = frozenset({SYNC_MODE_ONE_WAY, SYNC_MODE_OFF, SYNC_MODE_BIDIRECTIONAL})
SYNC_SUBDIRS = ("outputs", "archives", "context", "logs")

AUTHORITY_WORKSPACE = "workspace"
AUTHORITY_VAULT = "vault"
AUTHORITY_UNSET = "unset"
AUTHORITY_EXCLUDED = "excluded"
AUTHORITY_VALUES = frozenset({
    AUTHORITY_WORKSPACE, AUTHORITY_VAULT, AUTHORITY_UNSET, AUTHORITY_EXCLUDED,
})

# Relative path -> unique writer. Missing paths are unset and are not copied
# in one-way mode. Sector cards are excluded again in resolve_authority().
DEFAULT_SYNC_AUTHORITY: dict[str, str] = {
    "outputs/system_status.json": AUTHORITY_WORKSPACE,
    "outputs/system_status.summary.json": AUTHORITY_WORKSPACE,
    "outputs/curated_candidates.json": AUTHORITY_WORKSPACE,
    "outputs/latest_report.md": AUTHORITY_WORKSPACE,
    "outputs/wechat_digest.txt": AUTHORITY_WORKSPACE,
    "outputs/arxiv_latest.json": AUTHORITY_WORKSPACE,
    "archives/latest_candidates.json": AUTHORITY_WORKSPACE,
    "archives/seen_history.json": AUTHORITY_WORKSPACE,
    "outputs/quant_signals.json": AUTHORITY_UNSET,
    "outputs/quant_sync_health.json": AUTHORITY_UNSET,
    "outputs/roadmap_tasks.json": AUTHORITY_UNSET,
    "outputs/sector_cards.json": AUTHORITY_EXCLUDED,
}

FRESHNESS_FRESH = "fresh"
FRESHNESS_STALE = "stale"
FRESHNESS_UNKNOWN = "unknown"
FRESHNESS_VALUES = frozenset({FRESHNESS_FRESH, FRESHNESS_STALE, FRESHNESS_UNKNOWN})
CONSISTENCY_UNKNOWN = "unknown"
SUMMARY_REASON_STALE = "snapshot_stale"
SUMMARY_REASON_UNKNOWN = "snapshot_time_unknown"
SUMMARY_REASON_UNVERIFIED = "running_version_unverified"
SUMMARY_REASON_CODES = frozenset({
    SUMMARY_REASON_STALE, SUMMARY_REASON_UNKNOWN, SUMMARY_REASON_UNVERIFIED,
})

# Closed set. build_safety_summary() must emit exactly these keys.
SAFETY_SUMMARY_KEYS = (
    "module_code",
    "collected_at",
    "freshness",
    "consistency",
    "reason_code",
    "stale_count",
    "unresolved_count",
    "disk_used_pct",
    "mem_avail_mib",
)

LOG_FIELD_KEYS = frozenset({
    "log_tail",
    "log_text",
    "log_excerpt",
    "log_body",
    "log_stale",
    "debug_stack",
    "stack",
    "stacktrace",
    "traceback",
    "command_line",
    "cmdline",
    "argv",
    "stderr",
    "stdout",
})

REASON_DETAILS = {
    "http_error_unverified": "端口返回 HTTP 错误，不能作为已验收运行版本",
    "endpoint_reachable_unverified": "端点有响应，运行版本未验收",
    "endpoint_unreachable": "端点未响应",
    "crontab_entry_unverified": "仅发现调度条目，不能作为已验收运行版本",
    "crontab_entry_absent": "未发现调度条目",
    "crontab_unreadable": "无法读取调度表",
    "container_name_unverified": "仅匹配到容器名，不能作为已验收运行版本",
    "container_not_observed": "未观察到匹配容器",
    "container_probe_unavailable": "无法读取容器状态",
    "tracked_types_clean": "未发现受限文件类型",
    "tracked_types_flagged": "发现受限文件类型",
    "tracked_types_unreadable": "无法读取跟踪文件",
    "collection_failed": "采集失败，已保留上次比对结果",
}

# Observation four-state. `stale` is applied by the reader from evidence age.
# A failed collection never overwrites the last conclusive comparison.
STATE_MATCH = "match"
STATE_DRIFT = "drift"
STATE_UNKNOWN = "unknown"
STATE_STALE = "stale"
OBSERVATION_STATES = frozenset({STATE_MATCH, STATE_DRIFT, STATE_UNKNOWN, STATE_STALE})
CONCLUSIVE_STATES = frozenset({STATE_MATCH, STATE_DRIFT})
COLLECTION_SUCCEEDED = "succeeded"
COLLECTION_FAILED = "failed"
COLLECTION_RESULTS = frozenset({COLLECTION_SUCCEEDED, COLLECTION_FAILED})

OBSERVATION_IDS = frozenset({"webhook", "caddy", "cron", "tracked_files", "worktree"})
# Checked items can all match and the rollup is still not green while any of
# these remain unmeasured. Removing an entry requires a real probe.
DEFAULT_UNCOVERED = (
    "systemd_system_units",
    "systemd_user_units",
    "systemd_timers",
    "cron_other_accounts",
    "caddy_host_process",
    "mount_paths",
    "local_override_allowlist",
    "service_self_report",
)
UNCOVERED_CODES = frozenset(DEFAULT_UNCOVERED)

OBSERVATION_REASON_CODES = frozenset(REASON_DETAILS) | frozenset({
    "collection_failed",
    "probe_failed",
    "worktree_clean",
    "worktree_unreadable",
    "unmounted_worktree_dirty",
    "unmounted_worktree_clean",
    "mounted_worktree_dirty",
    "mount_unconfirmed",
    "mount_unconfirmed_dirty",
    "unspecified",
})
LEDGER_FIELDS = (
    "id",
    "comparison_state",
    "comparison_confirmed_at",
    "comparison_reason",
    "collection_result",
    "collection_at",
    "collection_reason",
)

SHA_RE = re.compile(r"[0-9a-f]{40}")
PORCELAIN_FLAGS = frozenset(" MADRCU?!")
RUNNING_MATCH = "match"
RUNNING_UNKNOWN = "unknown"
RUNNING_NOT_RUNNING = "not_running"
RUNNING_PENDING = "pending_confirmation"
RUNNING_STATES = frozenset({RUNNING_MATCH, RUNNING_UNKNOWN, RUNNING_NOT_RUNNING, RUNNING_PENDING})
ACCEPTANCE_ACCEPTED = "accepted"
ACCEPTANCE_NOT_ACCEPTED = "not_accepted"
ACCEPTANCE_PENDING = "pending_confirmation"
ACCEPTANCE_UNKNOWN = "unknown"
ACCEPTANCE_STATES = frozenset({
    ACCEPTANCE_ACCEPTED, ACCEPTANCE_NOT_ACCEPTED, ACCEPTANCE_PENDING, ACCEPTANCE_UNKNOWN,
})


def _is_log_field(key: object) -> bool:
    return isinstance(key, str) and key.casefold() in LOG_FIELD_KEYS


def strip_log_fields(value):
    """Drop log-class keys at every level. Scalar values are kept as-is."""
    if isinstance(value, dict):
        return {key: strip_log_fields(item) for key, item in value.items() if not _is_log_field(key)}
    if isinstance(value, list):
        return [strip_log_fields(item) for item in value]
    return value


def _aware(now: datetime) -> datetime:
    if now.tzinfo is None:
        return now.replace(tzinfo=timezone.utc)
    return now.astimezone(timezone.utc)


def parse_timestamp(value: object) -> datetime | None:
    if not isinstance(value, str) or not value.strip():
        return None
    text = value.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return None
    return parsed.astimezone(timezone.utc)


def assess_freshness(generated_at: object, now: datetime, *, max_age_hours: float = SNAPSHOT_FRESH_HOURS) -> str:
    parsed = parse_timestamp(generated_at)
    if parsed is None:
        return FRESHNESS_UNKNOWN
    age_hours = (_aware(now) - parsed).total_seconds() / 3600.0
    if age_hours > max_age_hours:
        return FRESHNESS_STALE
    return FRESHNESS_FRESH


def summary_reason(freshness: str) -> str:
    if freshness == FRESHNESS_STALE:
        return SUMMARY_REASON_STALE
    if freshness == FRESHNESS_UNKNOWN:
        return SUMMARY_REASON_UNKNOWN
    return SUMMARY_REASON_UNVERIFIED


def _plain_number(value: object) -> int | float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    if isinstance(value, float) and not math.isfinite(value):
        return None
    return value


def _nonneg_int(value: object) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        return 0
    return value


def _artifact_stale_count(raw: dict) -> int:
    artifacts = raw.get("artifacts")
    if not isinstance(artifacts, dict):
        return 0
    return sum(isinstance(item, dict) and item.get("status") == "stale" for item in artifacts.values())


def _unresolved_service_count(raw: dict) -> int:
    ops = raw.get("ops")
    services = ops.get("services") if isinstance(ops, dict) else None
    if not isinstance(services, list):
        return 0
    return sum(
        isinstance(item, dict) and item.get("status") in {"unknown", "error", "warn"}
        for item in services
    )


def build_safety_summary(raw: object, *, now: datetime, max_age_hours: float = SNAPSHOT_FRESH_HOURS) -> dict:
    """Project a status object onto the closed external whitelist.

    Unknown keys, log bodies, paths, SHAs, and business counters are not read
    into the result. Consistency stays unknown until a running version is bound.
    """
    document = raw if isinstance(raw, dict) else {}
    moment = _aware(now)
    freshness = assess_freshness(document.get("generated_at"), moment, max_age_hours=max_age_hours)
    host = document.get("host") if isinstance(document.get("host"), dict) else {}
    stale_count = _artifact_stale_count(document)
    unresolved_count = _unresolved_service_count(document) + _observation_unresolved(document)
    if freshness == FRESHNESS_STALE:
        stale_count += 1
    if freshness == FRESHNESS_UNKNOWN:
        unresolved_count += 1
    summary = {
        "module_code": MODULE_CODE,
        "collected_at": moment.isoformat(timespec="seconds"),
        "freshness": freshness,
        "consistency": CONSISTENCY_UNKNOWN,
        "reason_code": summary_reason(freshness),
        "stale_count": stale_count,
        "unresolved_count": unresolved_count,
        "disk_used_pct": _plain_number(host.get("disk_used_pct")),
        "mem_avail_mib": _plain_number(host.get("mem_avail_mb")),
    }
    if set(summary) != set(SAFETY_SUMMARY_KEYS):
        raise RuntimeError("safety summary keys drifted from the whitelist")
    _guard_readonly_summary(summary)
    return summary


def present_public_summary(stored: object, now: datetime) -> dict:
    """Re-check a stored summary. Extra keys and non-enum claims are dropped.

    A summary is stale when its own collection time is old or it already
    recorded a stale snapshot. Collection time is not rewritten to now.
    """
    document = stored if isinstance(stored, dict) else {}
    moment = _aware(now)
    stored_freshness = document.get("freshness")
    if stored_freshness not in FRESHNESS_VALUES:
        stored_freshness = FRESHNESS_UNKNOWN
    age_state = assess_freshness(document.get("collected_at"), moment)
    if age_state == FRESHNESS_STALE or stored_freshness == FRESHNESS_STALE:
        freshness = FRESHNESS_STALE
    elif age_state == FRESHNESS_UNKNOWN or stored_freshness == FRESHNESS_UNKNOWN:
        freshness = FRESHNESS_UNKNOWN
    else:
        freshness = FRESHNESS_FRESH
    parsed = parse_timestamp(document.get("collected_at"))
    stale_count = _nonneg_int(document.get("stale_count"))
    unresolved_count = _nonneg_int(document.get("unresolved_count"))
    if freshness == FRESHNESS_STALE:
        stale_count = max(stale_count, 1)
    if freshness == FRESHNESS_UNKNOWN:
        unresolved_count = max(unresolved_count, 1)
    summary = {
        "module_code": MODULE_CODE,
        "collected_at": parsed.isoformat(timespec="seconds") if parsed else None,
        "freshness": freshness,
        "consistency": CONSISTENCY_UNKNOWN,
        "reason_code": summary_reason(freshness),
        "stale_count": stale_count,
        "unresolved_count": unresolved_count,
        "disk_used_pct": _plain_number(document.get("disk_used_pct")),
        "mem_avail_mib": _plain_number(document.get("mem_avail_mib")),
    }
    if set(summary) != set(SAFETY_SUMMARY_KEYS):
        raise RuntimeError("safety summary keys drifted from the whitelist")
    _guard_readonly_summary(summary)
    return summary


def _guard_readonly_summary(summary: dict) -> None:
    try:
        from guards.outbound_guard import guard_outbound
    except ImportError:  # repo-root import of scripts.collect_status
        from scripts.guards.outbound_guard import guard_outbound
    guard_outbound(summary, channel="readonly_summary")


def is_hard_excluded(rel: str) -> bool:
    parts = rel.replace("\\", "/").lstrip("/").split("/")
    if len(parts) != 2 or parts[0] != "outputs":
        return False
    name = parts[1]
    return name == "sector_cards.json" or name.startswith(".sector-cards")


def resolve_authority(rel: str, table: dict[str, str]) -> str:
    if is_hard_excluded(rel):
        return AUTHORITY_EXCLUDED
    declared = table.get(rel, AUTHORITY_UNSET)
    if declared not in AUTHORITY_VALUES:
        return AUTHORITY_UNSET
    return declared


def _sync_mode(mode: str | None) -> str:
    if mode is None:
        mode = os.environ.get("AI_HUB_SYNC_MODE", DEFAULT_SYNC_MODE)
    normalized = (mode or "").strip().lower()
    if normalized not in SYNC_MODES:
        return SYNC_MODE_ONE_WAY
    return normalized


def _authority_table(authority: dict[str, str] | None) -> dict[str, str]:
    table = dict(DEFAULT_SYNC_AUTHORITY)
    overlay = authority if authority is not None else _authority_overlay_from_env()
    for key, value in overlay.items():
        if isinstance(key, str) and isinstance(value, str) and value in AUTHORITY_VALUES:
            table[key.replace("\\", "/")] = value
    return table


def _authority_overlay_from_env() -> dict[str, str]:
    raw = os.environ.get("AI_HUB_SYNC_AUTHORITY", "").strip()
    if not raw:
        return {}
    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError:
        return {}
    return parsed if isinstance(parsed, dict) else {}


def _inside(path: Path, root: Path) -> bool:
    try:
        path.resolve().relative_to(root.resolve())
    except (OSError, ValueError):
        return False
    return True


def _regular_file_inside(path: Path, root: Path) -> bool:
    if path.is_symlink() or not path.is_file():
        return False
    return _inside(path, root)


def _maybe_copy(source: Path, target: Path, source_root: Path, target_root: Path) -> bool:
    if not _regular_file_inside(source, source_root):
        return False
    if not _inside(target, target_root):
        return False
    if target.exists():
        if not _regular_file_inside(target, target_root):
            return False
        if source.stat().st_mtime <= target.stat().st_mtime + MTIME_SKEW_SECONDS:
            return False
    elif target.parent.exists() and (target.parent.is_symlink() or not _inside(target.parent, target_root)):
        return False
    target.parent.mkdir(parents=True, exist_ok=True)
    if not _inside(target.parent, target_root):
        return False
    shutil.copy2(source, target)
    return True


def _iter_top_files(directory: Path, root: Path, sub: str):
    if not directory.is_dir() or directory.is_symlink() or not _inside(directory, root):
        return
    try:
        children = list(directory.iterdir())
    except OSError:
        return
    for child in children:
        rel = f"{sub}/{child.name}"
        if is_hard_excluded(rel) or not _regular_file_inside(child, root):
            continue
        yield rel, child


def sync_vault(
    vault_dir: Path | None = None,
    hub_dir: Path | None = None,
    *,
    mode: str | None = None,
    authority: dict[str, str] | None = None,
) -> list[tuple[str, str]]:
    """Copy declared artifacts. Returns (direction, relative path) pairs.

    Directions are `workspace_to_vault` and `vault_to_workspace`. Sector card
    files are never included. The default mode does not copy the non-authoritative
    side onto the authoritative side, and does not invent a missing authority
    file from its replica.
    """
    hub_root = Path(hub_dir) if hub_dir is not None else BASE_DIR
    selected = _sync_mode(mode)
    if selected == SYNC_MODE_OFF:
        return []
    vault_root = Path(vault_dir) if vault_dir is not None else configured_vault()
    if not vault_root.is_dir() or not hub_root.is_dir():
        return []
    copied: list[tuple[str, str]] = []
    if selected == SYNC_MODE_BIDIRECTIONAL:
        for sub in SYNC_SUBDIRS:
            pairs = (
                (hub_root / sub, hub_root, vault_root / sub, vault_root, "workspace_to_vault"),
                (vault_root / sub, vault_root, hub_root / sub, hub_root, "vault_to_workspace"),
            )
            for source_dir, source_root, target_dir, target_root, direction in pairs:
                for rel, source in _iter_top_files(source_dir, source_root, sub):
                    if _maybe_copy(source, target_dir / source.name, source_root, target_root):
                        copied.append((direction, rel))
        return copied

    table = _authority_table(authority)
    for rel, role in table.items():
        role = resolve_authority(rel, table)
        source_root, target_root, direction = None, None, None
        if role == AUTHORITY_WORKSPACE:
            source_root, target_root, direction = hub_root, vault_root, "workspace_to_vault"
        elif role == AUTHORITY_VAULT:
            source_root, target_root, direction = vault_root, hub_root, "vault_to_workspace"
        if source_root is None or target_root is None or direction is None:
            continue
        if _maybe_copy(source_root / rel, target_root / rel, source_root, target_root):
            copied.append((direction, rel))
    return copied


def file_meta(rel_path: str, warn_hours: float = 192.0, *, root: Path | None = None) -> dict:
    base = root or BASE_DIR
    path = base / rel_path
    if not path.exists():
        return {"path": rel_path, "exists": False, "status": "missing", "size_bytes": 0, "updated_at": None, "age_hours": None}
    stat = path.stat()
    mtime = datetime.fromtimestamp(stat.st_mtime, tz=timezone.utc)
    age_h = round((datetime.now(timezone.utc) - mtime).total_seconds() / 3600.0, 1)
    return {
        "path": rel_path,
        "exists": True,
        "status": "ok" if age_h <= warn_hours else "stale",
        "size_bytes": stat.st_size,
        "updated_at": mtime.isoformat(timespec="seconds"),
        "age_hours": age_h,
    }


def host_metrics() -> dict:
    usage = shutil.disk_usage("/")
    disk_free_gb = round(usage.free / (1024 ** 3), 1)
    disk_used_pct = round((usage.used / usage.total) * 100.0, 1) if usage.total else 0.0
    mem_total_mb, mem_avail_mb = None, None
    meminfo = Path("/proc/meminfo")
    if meminfo.exists():
        values = {}
        for line in meminfo.read_text(encoding="utf-8", errors="ignore").splitlines():
            parts = line.split()
            if len(parts) >= 2 and parts[1].isdigit():
                values[parts[0].rstrip(":")] = int(parts[1])
        total = values.get("MemTotal")
        available = values.get("MemAvailable", values.get("MemFree"))
        mem_total_mb = round(total / 1024) if total is not None else None
        mem_avail_mb = round(available / 1024) if available is not None else None
    healthy = (disk_used_pct < 85.0) and (mem_avail_mb is None or mem_avail_mb >= 200)
    return {
        "status": "ok" if healthy else "warn",
        "disk_free_gb": disk_free_gb,
        "disk_used_pct": disk_used_pct,
        "mem_avail_mb": mem_avail_mb,
        "mem_total_mb": mem_total_mb,
    }


def probe_webhook() -> dict[str, str]:
    """Probe the loopback listener without treating it as an accepted version."""
    request = urllib.request.Request("http://127.0.0.1:8765/ai-hub/webhook", method="GET")
    try:
        with urllib.request.urlopen(request, timeout=2):
            reason = "endpoint_reachable_unverified"
    except urllib.error.HTTPError:
        reason = "http_error_unverified"
    except Exception:
        reason = "endpoint_unreachable"
    return {"status": "unknown", "reason_code": reason}


def read_cron_state() -> bool | None:
    """Return whether an uncommented ai_radar.py crontab line was observed.

    True is only an observation. It is not an accepted running version.
    """
    try:
        result = subprocess.run(["crontab", "-l"], capture_output=True, text=True, timeout=2)
    except (OSError, subprocess.SubprocessError):
        return None
    if result.returncode:
        return False if "no crontab for" in result.stderr.lower() else None
    return any("ai_radar.py" in line and not line.strip().startswith("#") for line in result.stdout.splitlines())


def cron_reason_code(observed: bool | None) -> str:
    if observed is True:
        return "crontab_entry_unverified"
    if observed is False:
        return "crontab_entry_absent"
    return "crontab_unreadable"


def _service(name: str, endpoint: str, reason_code: str, *, status: str = "unknown") -> dict:
    return {
        "name": name,
        "endpoint": endpoint,
        "status": status,
        "reason_code": reason_code,
        "detail": REASON_DETAILS[reason_code],
    }


def ops_status(cron_active: bool | None, *, root: Path | None = None) -> dict:
    base = root or BASE_DIR
    webhook = probe_webhook()
    caddy_reason = "container_probe_unavailable"
    try:
        result = subprocess.run(
            ["docker", "ps", "--filter", "name=caddy", "--format", "{{.Names}}"],
            capture_output=True, text=True, timeout=2,
        )
        if result.returncode == 0:
            caddy_reason = "container_name_unverified" if result.stdout.strip() else "container_not_observed"
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        print(f"container probe: {type(exc).__name__}", file=sys.stderr)

    try:
        result = subprocess.run(["git", "-C", str(base), "ls-files"], capture_output=True, text=True, timeout=2)
        result.check_returncode()
        leaked_count = sum(
            name.endswith((".env", ".pem", ".key", ".db", ".sqlite")) and not name.endswith(".example.env")
            for name in result.stdout.splitlines()
        )
        security_clean = leaked_count == 0
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        security_clean = None
        leaked_count = None
        print(f"tracked file scan: {type(exc).__name__}", file=sys.stderr)

    if security_clean is True:
        security_reason, security_status = "tracked_types_clean", "ok"
    elif security_clean is False:
        security_reason, security_status = "tracked_types_flagged", "error"
    else:
        security_reason, security_status = "tracked_types_unreadable", "unknown"

    scripts_dir = base / "ops" / "scripts"
    scripts = sorted(path.name for path in scripts_dir.glob("*.sh")) if scripts_dir.is_dir() else []
    templates = []
    template_root = base / "ops" / "templates"
    if template_root.is_dir():
        templates = sorted(str(path.relative_to(base)) for path in template_root.rglob("*") if path.is_file())

    return {
        "security_clean": security_clean,
        "leaked_file_count": leaked_count,
        "services": [
            _service("GitHub Webhook 自动部署总线", "webhook", webhook["reason_code"]),
            _service("Caddy HTTPS 反向代理网关", "caddy", caddy_reason),
            _service("Cron 后台定时调度守护", "cron", cron_reason_code(cron_active)),
            _service("仓库跟踪文件检查", "git-tree", security_reason, status=security_status),
        ],
        "scripts": scripts,
        "templates": templates,
    }


def _is_sha(value: object) -> str | None:
    if not isinstance(value, str):
        return None
    text = value.strip().lower()
    if not SHA_RE.fullmatch(text):
        return None
    return text


def _timestamp_text(value: object) -> str | None:
    parsed = parse_timestamp(value)
    if parsed is None:
        return None
    return parsed.isoformat(timespec="seconds")


def _reason_code(value: object) -> str:
    if isinstance(value, str) and value in OBSERVATION_REASON_CODES:
        return value
    return "unspecified"


def _observation_unresolved(raw: dict) -> int:
    observations = raw.get("observations")
    if not isinstance(observations, dict):
        return 0
    items = observations.get("unresolved_drift")
    if not isinstance(items, list):
        return 0
    return sum(isinstance(item, dict) and item.get("id") in OBSERVATION_IDS for item in items)


def read_head_sha(root: Path) -> str | None:
    """Read HEAD once. Callers keep the result; request handlers must not call this."""
    try:
        result = subprocess.run(
            ["git", "-C", str(root), "rev-parse", "HEAD"],
            capture_output=True, text=True, timeout=2,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if result.returncode != 0:
        return None
    return _is_sha(result.stdout.strip())


def capture_startup_identity(root: Path, *, now: datetime, reader=None) -> dict:
    """Identity of the code loaded when this process started. Not a per-request read."""
    read = reader or (lambda: read_head_sha(root))
    try:
        version_id = read()
    except Exception:
        version_id = None
    return {
        "version_id": _is_sha(version_id),
        "started_at": _aware(now).isoformat(timespec="seconds"),
    }


def sanitize_identity(identity: object) -> dict:
    document = identity if isinstance(identity, dict) else {}
    return {
        "version_id": _is_sha(document.get("version_id")),
        "started_at": _timestamp_text(document.get("started_at")),
    }


def blank_observation(object_id: str) -> dict:
    return {
        "id": object_id,
        "comparison_state": None,
        "comparison_confirmed_at": None,
        "comparison_reason": None,
        "collection_result": None,
        "collection_at": None,
        "collection_reason": None,
    }


def _sanitize_ledger_item(item: object) -> dict | None:
    if not isinstance(item, dict) or item.get("id") not in OBSERVATION_IDS:
        return None
    comparison = item.get("comparison_state")
    if comparison not in CONCLUSIVE_STATES and comparison != STATE_UNKNOWN:
        comparison = None
    collection = item.get("collection_result")
    if collection not in COLLECTION_RESULTS:
        collection = None
    return {
        "id": item["id"],
        "comparison_state": comparison,
        "comparison_confirmed_at": _timestamp_text(item.get("comparison_confirmed_at")),
        "comparison_reason": _reason_code(item.get("comparison_reason")) if item.get("comparison_reason") else None,
        "collection_result": collection,
        "collection_at": _timestamp_text(item.get("collection_at")),
        "collection_reason": _reason_code(item.get("collection_reason")) if item.get("collection_reason") else None,
    }


def load_observation_ledger(path: Path) -> list[dict]:
    raw = _read_json(path)
    observations = raw.get("observations") if isinstance(raw, dict) else None
    ledger = observations.get("ledger") if isinstance(observations, dict) else None
    if not isinstance(ledger, list):
        return []
    loaded = []
    for item in ledger:
        cleaned = _sanitize_ledger_item(item)
        if cleaned is not None:
            loaded.append(cleaned)
    return loaded


def apply_collection(previous: dict | None, attempt: dict, *, collected_at: str) -> dict:
    """Record one probe without letting a failure erase a confirmed drift.

    Only a conclusive `match` clears drift. `unknown` and a failed collection
    keep the last conclusive comparison and its confirmation time.
    """
    object_id = attempt.get("id")
    if object_id not in OBSERVATION_IDS:
        raise ValueError("observation id is not in the closed set")
    base = _sanitize_ledger_item(previous) if previous else None
    if base is None or base["id"] != object_id:
        base = blank_observation(object_id)
    when = _timestamp_text(collected_at)
    reason = _reason_code(attempt.get("reason_code"))
    if not attempt.get("ok"):
        base["collection_result"] = COLLECTION_FAILED
        base["collection_at"] = when
        base["collection_reason"] = reason
        return base
    base["collection_result"] = COLLECTION_SUCCEEDED
    base["collection_at"] = when
    base["collection_reason"] = reason
    state = attempt.get("state")
    if state in CONCLUSIVE_STATES:
        base["comparison_state"] = state
        base["comparison_confirmed_at"] = when
        base["comparison_reason"] = reason
    elif base.get("comparison_state") not in CONCLUSIVE_STATES:
        base["comparison_state"] = STATE_UNKNOWN
        base["comparison_confirmed_at"] = when
        base["comparison_reason"] = reason
    return base


def merge_ledger(previous: list[dict], attempts: list[dict], *, collected_at: str) -> list[dict]:
    by_id = {}
    for item in previous:
        cleaned = _sanitize_ledger_item(item)
        if cleaned is not None:
            by_id[cleaned["id"]] = cleaned
    for attempt in attempts:
        object_id = attempt.get("id")
        if object_id not in OBSERVATION_IDS:
            continue
        by_id[object_id] = apply_collection(by_id.get(object_id), attempt, collected_at=collected_at)
    return [by_id[key] for key in sorted(by_id)]


def project_observation(item: dict, *, now: datetime, max_age_hours: float = SNAPSHOT_FRESH_HOURS) -> dict:
    """Reader-side view. Expiry never replaces an unresolved drift."""
    cleaned = _sanitize_ledger_item(item) or blank_observation("webhook")
    age_state = assess_freshness(cleaned.get("collection_at"), now, max_age_hours=max_age_hours)
    comparison = cleaned.get("comparison_state")
    if comparison == STATE_DRIFT:
        display_state = STATE_DRIFT
    elif cleaned.get("collection_result") == COLLECTION_FAILED:
        display_state = STATE_UNKNOWN
    elif age_state == FRESHNESS_STALE and comparison == STATE_MATCH:
        display_state = STATE_STALE
    elif comparison == STATE_MATCH and cleaned.get("collection_result") == COLLECTION_SUCCEEDED and age_state == FRESHNESS_FRESH:
        display_state = STATE_MATCH
    else:
        display_state = STATE_UNKNOWN
    return {
        "id": cleaned["id"],
        "display_state": display_state,
        "comparison_state": comparison,
        "comparison_confirmed_at": cleaned.get("comparison_confirmed_at"),
        "collection_result": cleaned.get("collection_result"),
        "collection_at": cleaned.get("collection_at"),
        "collection_reason": cleaned.get("collection_reason"),
        "comparison_reason": cleaned.get("comparison_reason"),
        "freshness": age_state,
        "unresolved_drift": comparison == STATE_DRIFT,
    }


def overall_observation_state(items: list[dict], uncovered: list[str]) -> str:
    if any(item.get("comparison_state") == STATE_DRIFT for item in items):
        return STATE_DRIFT
    if uncovered or any(item.get("display_state") == STATE_UNKNOWN for item in items):
        return STATE_UNKNOWN
    if any(item.get("display_state") == STATE_STALE or item.get("freshness") == FRESHNESS_STALE for item in items):
        return STATE_STALE
    if items and all(item.get("display_state") == STATE_MATCH for item in items):
        return STATE_MATCH
    return STATE_UNKNOWN


def _view_freshness(items: list[dict]) -> str:
    values = [item.get("freshness") for item in items]
    if any(value == FRESHNESS_STALE for value in values):
        return FRESHNESS_STALE
    if not values or any(value == FRESHNESS_UNKNOWN for value in values):
        return FRESHNESS_UNKNOWN
    return FRESHNESS_FRESH


def sanitize_developments(items: object) -> list[dict]:
    if not isinstance(items, list):
        return []
    cleaned = []
    for item in items:
        if not isinstance(item, dict) or item.get("id") not in OBSERVATION_IDS:
            continue
        state = item.get("state")
        if state not in {"dirty", "clean"}:
            continue
        cleaned.append({
            "id": item["id"],
            "state": state,
            "reason_code": _reason_code(item.get("reason_code")),
        })
    return cleaned


def build_observation_view(
    ledger: list[dict],
    *,
    now: datetime,
    uncovered: list[str] | tuple[str, ...] | None = None,
    developments: list[dict] | None = None,
    max_age_hours: float = SNAPSHOT_FRESH_HOURS,
) -> dict:
    projected = [
        project_observation(item, now=now, max_age_hours=max_age_hours)
        for item in ledger
        if _sanitize_ledger_item(item) is not None
    ]
    uncovered_codes = [code for code in (uncovered if uncovered is not None else DEFAULT_UNCOVERED) if code in UNCOVERED_CODES]
    unresolved = [
        {
            "id": item["id"],
            "confirmed_at": item.get("comparison_confirmed_at"),
            "reason_code": item.get("comparison_reason"),
        }
        for item in projected
        if item.get("comparison_state") == STATE_DRIFT
    ]
    safe_ledger = [cleaned for item in ledger if (cleaned := _sanitize_ledger_item(item)) is not None]
    return {
        "ledger": safe_ledger,
        "items": projected,
        "uncovered": uncovered_codes,
        "overall_state": overall_observation_state(projected, uncovered_codes),
        "freshness": _view_freshness(projected),
        "unresolved_drift": unresolved,
        "development": sanitize_developments(developments),
    }


def reproject_stored_observations(document: object, now: datetime) -> dict:
    """Re-apply expiry on read. The uncovered catalog cannot be edited out."""
    raw = document if isinstance(document, dict) else {}
    observations = raw.get("observations") if isinstance(raw.get("observations"), dict) else {}
    ledger = observations.get("ledger") if isinstance(observations.get("ledger"), list) else []
    return build_observation_view(
        ledger,
        now=now,
        uncovered=DEFAULT_UNCOVERED,
        developments=observations.get("development") if isinstance(observations.get("development"), list) else [],
    )


def classify_worktree(*, dirty: bool | None, mounted_production: bool | None) -> tuple[dict, list[dict]]:
    """Unmounted dirty work is development state, not a production drift.

    Unknown mount is `unknown`. It is not upgraded to drift and not recorded
    as a development checkout.
    """
    developments: list[dict] = []
    if dirty is None:
        return {"ok": True, "state": STATE_UNKNOWN, "reason_code": "worktree_unreadable"}, developments
    if mounted_production is False:
        state = "dirty" if dirty else "clean"
        reason = "unmounted_worktree_dirty" if dirty else "unmounted_worktree_clean"
        developments.append({"id": "worktree", "state": state, "reason_code": reason})
        return {"ok": True, "state": STATE_UNKNOWN, "reason_code": reason}, developments
    if mounted_production is True:
        if dirty:
            return {"ok": True, "state": STATE_DRIFT, "reason_code": "mounted_worktree_dirty"}, developments
        return {"ok": True, "state": STATE_MATCH, "reason_code": "worktree_clean"}, developments
    reason = "mount_unconfirmed_dirty" if dirty else "mount_unconfirmed"
    return {"ok": True, "state": STATE_UNKNOWN, "reason_code": reason}, developments


def porcelain_dirty(text: str | None) -> bool | None:
    """Return dirty/clean, or None when the output is not porcelain.

    The path half of a valid line is discarded and never returned.
    """
    if text is None:
        return None
    dirty = False
    for line in text.splitlines():
        if not line.strip():
            continue
        if len(line) < 4 or line[2] != " ":
            return None
        if any(flag not in PORCELAIN_FLAGS for flag in line[:2]):
            return None
        if line[:2] != "  ":
            dirty = True
    return dirty


def probe_worktree(root: Path) -> dict:
    try:
        result = subprocess.run(
            ["git", "-C", str(root), "status", "--porcelain"],
            capture_output=True, text=True, timeout=2,
        )
    except (OSError, subprocess.SubprocessError):
        return {"ok": False, "reason_code": "collection_failed"}
    if result.returncode != 0:
        return {"ok": False, "reason_code": "collection_failed"}
    dirty = porcelain_dirty(result.stdout)
    if dirty is None:
        return {"ok": True, "state": STATE_UNKNOWN, "reason_code": "worktree_unreadable", "dirty": None}
    return {"ok": True, "dirty": dirty, "reason_code": "worktree_clean" if not dirty else "mounted_worktree_dirty"}


def _mounted_from_env() -> bool | None:
    raw = os.environ.get("AI_HUB_WORKTREE_MOUNTED", "").strip()
    if raw == "1":
        return True
    if raw == "0":
        return False
    return None


def attempts_from_probes(ops: dict, worktree: dict, mounted_production: bool | None) -> tuple[list[dict], list[dict]]:
    services = {}
    raw_services = ops.get("services") if isinstance(ops, dict) else None
    if isinstance(raw_services, list):
        for item in raw_services:
            if isinstance(item, dict) and isinstance(item.get("endpoint"), str):
                services[item["endpoint"]] = item
    attempts = []
    for endpoint, object_id in (("webhook", "webhook"), ("caddy", "caddy"), ("cron", "cron")):
        item = services.get(endpoint, {})
        attempts.append({
            "id": object_id,
            "ok": True,
            "state": STATE_UNKNOWN,
            "reason_code": _reason_code(item.get("reason_code")),
        })
    security = ops.get("security_clean") if isinstance(ops, dict) else None
    if security is True:
        attempts.append({"id": "tracked_files", "ok": True, "state": STATE_MATCH, "reason_code": "tracked_types_clean"})
    elif security is False:
        attempts.append({"id": "tracked_files", "ok": True, "state": STATE_DRIFT, "reason_code": "tracked_types_flagged"})
    else:
        attempts.append({"id": "tracked_files", "ok": False, "reason_code": "tracked_types_unreadable"})
    if not worktree.get("ok"):
        attempts.append({"id": "worktree", "ok": False, "reason_code": _reason_code(worktree.get("reason_code"))})
        return attempts, []
    if "dirty" in worktree and worktree.get("dirty") is not None:
        attempt, developments = classify_worktree(dirty=bool(worktree.get("dirty")), mounted_production=mounted_production)
    else:
        attempt = {
            "ok": True,
            "state": worktree.get("state") if worktree.get("state") in OBSERVATION_STATES else STATE_UNKNOWN,
            "reason_code": _reason_code(worktree.get("reason_code")),
        }
        developments = []
    attempts.append({"id": "worktree", **attempt})
    return attempts, developments


def failed_attempts() -> list[dict]:
    return [{"id": object_id, "ok": False, "reason_code": "collection_failed"} for object_id in sorted(OBSERVATION_IDS)]


def failed_ops() -> dict:
    return {
        "security_clean": None,
        "leaked_file_count": None,
        "services": [
            _service("GitHub Webhook 自动部署总线", "webhook", "collection_failed"),
            _service("Caddy HTTPS 反向代理网关", "caddy", "collection_failed"),
            _service("Cron 后台定时调度守护", "cron", "collection_failed"),
            _service("仓库跟踪文件检查", "git-tree", "collection_failed"),
        ],
        "scripts": [],
        "templates": [],
    }


def failed_host() -> dict:
    return {
        "status": "unknown",
        "disk_free_gb": None,
        "disk_used_pct": None,
        "mem_avail_mb": None,
        "mem_total_mb": None,
    }


def reconcile_release(
    *,
    target_sha: object,
    landed_sha: object,
    landed_at: object,
    startup_version_id: object,
    started_at: object,
    acceptance: object = None,
) -> dict:
    """Separate merged, landed, running, and accepted. Time alone cannot accept.

    Acceptance counts only when the version that actually responded is the
    landed target. A previous acceptance of A is not an acceptance of B.
    """
    target = _is_sha(target_sha)
    landed = _is_sha(landed_sha)
    landed_time = parse_timestamp(landed_at)
    startup = _is_sha(startup_version_id)
    start_time = parse_timestamp(started_at)
    merged = target is not None
    workspace_updated = bool(merged and landed is not None and landed == target and landed_time is not None)
    if startup is None or start_time is None:
        running_state = RUNNING_UNKNOWN
        running_matches = False
    elif workspace_updated and startup == landed and start_time >= landed_time:
        running_state = RUNNING_MATCH
        running_matches = True
    else:
        running_state = RUNNING_NOT_RUNNING
        running_matches = False
    accepted = False
    accepted_version = None
    accepted_at = None
    record = acceptance if isinstance(acceptance, dict) else {}
    if record.get("ok") is True:
        claimed = _is_sha(record.get("version_id"))
        responded = _is_sha(record.get("responded_version_id"))
        if (
            claimed is not None
            and responded is not None
            and claimed == responded == startup == landed == target
            and running_matches
        ):
            accepted = True
            accepted_version = claimed
            accepted_at = _timestamp_text(record.get("accepted_at"))
    if accepted:
        step = 4
    elif running_matches:
        step = 3
    elif workspace_updated:
        step = 2
    elif merged:
        step = 1
    else:
        step = 0
    return {
        "merged": merged,
        "target_sha": target,
        "workspace_updated": workspace_updated,
        "landed_sha": landed,
        "landed_at": landed_time.isoformat(timespec="seconds") if landed_time else None,
        "running_state": running_state,
        "running_version_id": startup,
        "started_at": start_time.isoformat(timespec="seconds") if start_time else None,
        "accepted": accepted,
        "accepted_version_id": accepted_version,
        "accepted_at": accepted_at,
        "release_step": step,
        "acceptance_state": ACCEPTANCE_ACCEPTED if accepted else ACCEPTANCE_NOT_ACCEPTED,
    }


def resolve_release_view(stored: object, identity: object) -> dict:
    """Recompute release facts. A stored `accepted` flag is not trusted."""
    document = stored if isinstance(stored, dict) else {}
    current = sanitize_identity(identity)
    view = reconcile_release(
        target_sha=document.get("target_sha"),
        landed_sha=document.get("landed_sha"),
        landed_at=document.get("landed_at"),
        startup_version_id=current.get("version_id"),
        started_at=current.get("started_at"),
        acceptance=document.get("acceptance"),
    )
    pending = (
        document.get("running_state") == RUNNING_PENDING
        or document.get("acceptance_state") == ACCEPTANCE_PENDING
    )
    if pending:
        if view["running_state"] == RUNNING_MATCH:
            view["running_state"] = RUNNING_PENDING
        view["accepted"] = False
        view["accepted_version_id"] = None
        view["accepted_at"] = None
        view["acceptance_state"] = ACCEPTANCE_PENDING
        if view["release_step"] > 2:
            view["release_step"] = 2
    elif view["running_state"] == RUNNING_UNKNOWN and not current.get("version_id"):
        view["acceptance_state"] = ACCEPTANCE_UNKNOWN if not view["workspace_updated"] else ACCEPTANCE_NOT_ACCEPTED
    # Historical rollback anchor. It neither grants nor cancels the current acceptance.
    view["last_accepted_sha"] = _is_sha(document.get("last_accepted_sha"))
    view["last_accepted_at"] = _timestamp_text(document.get("last_accepted_at"))
    return view


def read_deploy_facts(path: Path | None) -> dict:
    if path is None or not path.is_file():
        return {}
    raw = _read_json(path)
    repos = raw.get("repos") if isinstance(raw, dict) else None
    repo = repos.get("ai-hub") if isinstance(repos, dict) else None
    if not isinstance(repo, dict):
        return {}
    running = repo.get("running_state")
    acceptance_state = repo.get("acceptance_state")
    acceptance = repo.get("acceptance") if isinstance(repo.get("acceptance"), dict) else None
    safe_acceptance = None
    if isinstance(acceptance, dict):
        safe_acceptance = {
            "ok": acceptance.get("ok") is True,
            "version_id": _is_sha(acceptance.get("version_id")),
            "responded_version_id": _is_sha(acceptance.get("responded_version_id")),
            "accepted_at": _timestamp_text(acceptance.get("accepted_at")),
        }
    return {
        "target_sha": _is_sha(repo.get("target_sha")),
        "landed_sha": _is_sha(repo.get("landed_sha")),
        "landed_at": _timestamp_text(repo.get("landed_at")),
        "running_state": running if running in RUNNING_STATES else RUNNING_UNKNOWN,
        "acceptance_state": acceptance_state if acceptance_state in ACCEPTANCE_STATES else ACCEPTANCE_UNKNOWN,
        "acceptance": safe_acceptance,
        "last_accepted_sha": _is_sha(repo.get("last_accepted_sha")),
        "last_accepted_at": _timestamp_text(repo.get("last_accepted_at")),
    }


def project_stored_release(facts: dict) -> dict:
    """Project deploy facts without treating the collector as the running service.

    The collector never emits `accepted`. Pending stays pending. The dashboard
    recomputes acceptance from `acceptance` plus the process startup identity.
    """
    view = resolve_release_view(facts, {"version_id": None, "started_at": None})
    view["accepted"] = False
    view["accepted_version_id"] = None
    view["accepted_at"] = None
    if view["release_step"] > 2:
        view["release_step"] = 2
    running = facts.get("running_state")
    acceptance_state = facts.get("acceptance_state")
    if running == RUNNING_PENDING or acceptance_state == ACCEPTANCE_PENDING:
        view["running_state"] = RUNNING_PENDING
        view["acceptance_state"] = ACCEPTANCE_PENDING
    else:
        view["running_state"] = RUNNING_UNKNOWN
        view["acceptance_state"] = ACCEPTANCE_UNKNOWN if not view["workspace_updated"] else ACCEPTANCE_NOT_ACCEPTED
    acceptance = facts.get("acceptance")
    view["acceptance"] = acceptance if isinstance(acceptance, dict) else None
    return view


def _read_json(path: Path):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def build_status_document(
    hub_dir: Path,
    *,
    now: datetime,
    cron_observed: bool | None,
    ops: dict,
    host: dict,
    observations: dict | None = None,
    collector_identity: dict | None = None,
    release: dict | None = None,
) -> dict:
    moment = _aware(now)
    artifacts = {
        "raw_candidates": file_meta("archives/latest_candidates.json", 192, root=hub_dir),
        "curated_candidates": file_meta("outputs/curated_candidates.json", 192, root=hub_dir),
        "quant_signals": file_meta("outputs/quant_signals.json", 192, root=hub_dir),
        "roadmap_tasks": file_meta("outputs/roadmap_tasks.json", 720, root=hub_dir),
        "wechat_digest": file_meta("outputs/wechat_digest.txt", 192, root=hub_dir),
        "latest_report": file_meta("outputs/latest_report.md", 192, root=hub_dir),
        "architecture_doc": file_meta("context/my_architecture.md", 720, root=hub_dir),
    }
    curated_stats = {"raw_count": None, "dedup_skipped": None, "curated_count": None, "model": None}
    curated = _read_json(hub_dir / "outputs" / "curated_candidates.json")
    if isinstance(curated, dict):
        curated_stats = {
            "raw_count": curated.get("raw_count"),
            "dedup_skipped": curated.get("dedup_skipped"),
            "curated_count": curated.get("count"),
            "model": curated.get("model"),
        }
    history_count = None
    history = _read_json(hub_dir / "archives" / "seen_history.json")
    if isinstance(history, dict):
        history_count = len(history)
    pipeline_ok = artifacts["curated_candidates"]["status"] == "ok" and artifacts["wechat_digest"]["status"] == "ok"
    freshness = assess_freshness(moment.isoformat(timespec="seconds"), moment)
    payload = {
        "generated_at": moment.isoformat(timespec="seconds"),
        "freshness": freshness,
        "consistency": CONSISTENCY_UNKNOWN,
        "reason_code": summary_reason(freshness),
        "pipeline_status": "ok" if pipeline_ok else "stale",
        "cron": {"active": None, "reason_code": cron_reason_code(cron_observed)},
        "host": host,
        "ops": ops,
        "metrics": {**curated_stats, "history_pool_count": history_count},
        "artifacts": artifacts,
        "observations": observations if isinstance(observations, dict) else build_observation_view([], now=moment),
        "collector_identity": sanitize_identity(collector_identity),
        "release": release if isinstance(release, dict) else project_stored_release({}),
    }
    return strip_log_fields(payload)


def _atomic_json(path: Path, payload: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    staging = None
    try:
        with NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False) as temporary:
            staging = Path(temporary.name)
            temporary.write(json.dumps(payload, ensure_ascii=False, indent=2) + "\n")
        staging.replace(path)
    finally:
        if staging is not None:
            staging.unlink(missing_ok=True)


def publish_status(
    hub_dir: Path,
    *,
    now: datetime | None = None,
    collector_identity: dict | None = None,
    worktree_mounted: bool | None = None,
    deploy_state_path: Path | None = None,
) -> tuple[dict, dict]:
    moment = _aware(now or datetime.now(timezone.utc))
    # One read for this process. Callers that already captured startup identity
    # pass it in so a later HEAD move cannot change this publication.
    identity = (
        sanitize_identity(collector_identity)
        if collector_identity is not None
        else capture_startup_identity(hub_dir, now=moment)
    )
    previous = load_observation_ledger(hub_dir / OUT_STATUS_NAME)
    mounted = _mounted_from_env() if worktree_mounted is None else worktree_mounted
    try:
        observed = read_cron_state()
        ops = ops_status(observed, root=hub_dir)
        host = host_metrics()
        worktree = probe_worktree(hub_dir)
        attempts, developments = attempts_from_probes(ops, worktree, mounted)
    except Exception:
        observed = None
        ops = failed_ops()
        host = failed_host()
        attempts = failed_attempts()
        developments = []
    collected_at = moment.isoformat(timespec="seconds")
    ledger = merge_ledger(previous, attempts, collected_at=collected_at)
    observations = build_observation_view(
        ledger,
        now=moment,
        uncovered=list(DEFAULT_UNCOVERED),
        developments=developments,
    )
    release = project_stored_release(read_deploy_facts(deploy_state_path))
    document = build_status_document(
        hub_dir,
        now=moment,
        cron_observed=observed,
        ops=ops,
        host=host,
        observations=observations,
        collector_identity=identity,
        release=release,
    )
    summary = build_safety_summary(document, now=moment)
    _atomic_json(hub_dir / OUT_STATUS_NAME, document)
    _atomic_json(hub_dir / OUT_SUMMARY_NAME, summary)
    return document, summary


def maybe_record_collection(started_at: datetime, *, result: str = "success", finished_at: datetime | None = None) -> bool:
    """Opt-in ledger point for one collection. Off unless both env flags are set.

    Collection runs often. Leaving this off keeps cron noise out of the ledger.
    A ledger failure does not change the collector's result.
    """
    if os.environ.get("AI_HUB_WORK_LEDGER_RECORD_LOCAL", "").strip() != "1":
        return False
    try:
        import work_ledger
        return work_ledger.record_status_collection(
            started_at,
            finished_at or datetime.now(timezone.utc),
            result,
        )
    except Exception:
        return False


def main() -> int:
    moment = datetime.now(timezone.utc)
    identity = capture_startup_identity(BASE_DIR, now=moment)
    configured = os.environ.get("AI_HUB_DEPLOY_STATE", "").strip()
    deploy_state = Path(configured) if configured else configured_vault() / "logs/webhook_delivery_state.json"
    result = "failure"
    try:
        sync_vault()
        publish_status(BASE_DIR, now=moment, collector_identity=identity, deploy_state_path=deploy_state)
        sync_vault()
        result = "success"
        print("collect_status ok")
        return 0
    finally:
        maybe_record_collection(moment, result=result)


if __name__ == "__main__":
    raise SystemExit(main())
