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
import shutil
import subprocess
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from tempfile import NamedTemporaryFile

BASE_DIR = Path(__file__).resolve().parent.parent
DEFAULT_VAULT = Path("/home/lixianrui/vault")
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
}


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
    unresolved_count = _unresolved_service_count(document)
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
    return summary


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
    vault_root = Path(vault_dir) if vault_dir is not None else DEFAULT_VAULT
    hub_root = Path(hub_dir) if hub_dir is not None else BASE_DIR
    selected = _sync_mode(mode)
    if selected == SYNC_MODE_OFF or not vault_root.is_dir() or not hub_root.is_dir():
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
    except Exception:
        pass

    leaked_count = None
    security_clean = None
    try:
        result = subprocess.run(["git", "-C", str(base), "ls-files"], capture_output=True, text=True, timeout=2)
        if result.returncode == 0:
            leaked_count = 0
            for name in result.stdout.splitlines():
                if name.endswith((".env", ".pem", ".key", ".db", ".sqlite")) and not name.endswith(".example.env"):
                    leaked_count += 1
            security_clean = leaked_count == 0
    except Exception:
        pass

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


def _read_json(path: Path):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def build_status_document(hub_dir: Path, *, now: datetime, cron_observed: bool | None, ops: dict, host: dict) -> dict:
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
    return strip_log_fields({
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
    })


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


def publish_status(hub_dir: Path, *, now: datetime | None = None) -> tuple[dict, dict]:
    moment = _aware(now or datetime.now(timezone.utc))
    observed = read_cron_state()
    document = build_status_document(
        hub_dir,
        now=moment,
        cron_observed=observed,
        ops=ops_status(observed, root=hub_dir),
        host=host_metrics(),
    )
    summary = build_safety_summary(document, now=moment)
    _atomic_json(hub_dir / OUT_STATUS_NAME, document)
    _atomic_json(hub_dir / OUT_SUMMARY_NAME, summary)
    return document, summary


def main() -> int:
    sync_vault()
    publish_status(BASE_DIR)
    sync_vault()
    print("collect_status ok")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
