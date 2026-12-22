#!/usr/bin/env python3
"""Read-only dashboard data API. Run behind the existing private dashboard route."""

import argparse
import hmac
from importlib.util import module_from_spec, spec_from_file_location
from types import SimpleNamespace
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from http.client import HTTPException
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer as _ThreadingHTTPServer
import hashlib
import json
import os
from pathlib import Path
import re
import sys
from threading import BoundedSemaphore, Lock
from time import monotonic
from urllib.parse import parse_qs, urlsplit
from urllib.error import HTTPError
from urllib.request import Request, build_opener, HTTPRedirectHandler

if __package__:
    from .vault_paths import vault_dir as configured_vault
else:
    from vault_paths import vault_dir as configured_vault

if __package__:
    from .collect_status import (
        assess_freshness, capture_startup_identity, cron_reason_code, host_metrics, ops_status,
        present_public_summary, read_cron_state, reproject_stored_observations, resolve_release_view,
        sanitize_identity, strip_log_fields, summary_reason,
    )
else:
    from collect_status import (
        assess_freshness, capture_startup_identity, cron_reason_code, host_metrics, ops_status,
        present_public_summary, read_cron_state, reproject_stored_observations, resolve_release_view,
        sanitize_identity, strip_log_fields, summary_reason,
    )

if __package__:
    from . import muse_outbox
    from . import muse_inbox
    from . import cockpit_v2, incoming_sector_reports
else:
    import muse_outbox
    import muse_inbox
    import cockpit_v2
    import incoming_sector_reports

ROOT = Path(__file__).resolve().parents[1]
CACHE_CONTROL = "no-store, max-age=0"
BIND_ADDRESS = "127.0.0.1"
JSON_FILES = {
    "config/dashboard_modules.json", "evals/baseline.json", "archives/latest_candidates.json",
    *(f"outputs/{name}.json" for name in (
        "system_status", "system_status.summary", "curated_candidates", "roadmap_tasks", "quant_signals",
        "quant_sync_health", "research_reports", "pr_review_status", "repo_deep_dives",
    )),
}
SUMMARY_SOURCE = "outputs/system_status.summary.json"
TEXT_FILES = {
    "outputs/latest_report.md", "context/my_architecture.md", "docs/build-log.md",
    *(f"ops/docs/{name}.md" for name in ("OPERATIONS", "BACKUP_RESTORE", "SECURITY_AUDIT")),
}
RUNTIME_ROOTS = {"outputs", "archives", "context", "logs"}
SECTOR_CARDS_SOURCE = "outputs/sector_cards.json"
SECTOR_CARDS_SEED = "config/sector_cards.seed.json"
INBOX_SUMMARY_SOURCE = "inbox_pending_summary"
REVIEW_HEALTH_SOURCE = "review_queue_health"
PREVIEW_SOURCE = "review_queue_preview"
NATIVE_PATH = re.compile(r"(?:outputs|archives)/(?:[\w-]+/)*[\w.-]+\.json", re.ASCII)
COCKPIT_SECTIONS = ("overview", "decision", "tasks", "architecture", "ops", "panorama", "commander")
WORKFLOWS = ("validate.yml", "auto-pr.yml", "eval-pr-review.yml")
ARTIFACTS = {
    "raw_candidates": ("archives/latest_candidates.json", 192),
    "curated_candidates": ("outputs/curated_candidates.json", 192),
    "quant_signals": ("outputs/quant_signals.json", 192),
    "roadmap_tasks": ("outputs/roadmap_tasks.json", 720),
    "wechat_digest": ("outputs/wechat_digest.txt", 192),
    "latest_report": ("outputs/latest_report.md", 192),
    "architecture_doc": ("context/my_architecture.md", 720),
}


def relative_path(value):
    """Reject ambiguous input before pathlib can normalise it."""
    return (isinstance(value, str) and not re.match(r"^[A-Za-z]:", value)
            and "\\" not in value and "\x00" not in value
            and all(part not in ("", ".", "..") for part in value.split("/")))


def vault_argument(value):
    if not relative_path(value):
        raise argparse.ArgumentTypeError("--vault must be a relative directory without dot segments")
    base = Path.cwd().resolve()
    try:
        path = (base / value).resolve()
    except (OSError, RuntimeError):
        raise argparse.ArgumentTypeError("--vault could not be resolved") from None
    if path == base or not path.is_relative_to(base) or not path.is_dir():
        raise argparse.ArgumentTypeError("--vault must name a directory strictly inside the working directory")
    return path


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class GithubRequestError(OSError):
    def __init__(self, retry_delay=0):
        super().__init__("GitHub request unavailable")
        self.retry_delay = retry_delay


class GithubStatus:
    def __init__(self, repository, token="", ttl=None):
        self.repository = repository
        self._authorization = "Bearer " + token if token else ""
        self.ttl = ttl if ttl is not None else 30 if token else 300
        self.lock = Lock()
        self.expires = 0
        self.data = {}
        self.opener = build_opener(NoRedirect())

    def request(self, endpoint):
        headers = {"Accept": "application/vnd.github+json", "User-Agent": "ai-hub-dashboard"}
        request = Request(f"https://api.github.com/repos/{self.repository}/{endpoint}", headers=headers)
        if self._authorization:
            request.add_unredirected_header("Authorization", self._authorization)
        try:
            with self.opener.open(request, timeout=5) as response:
                return json.load(response)
        except HTTPError as error:
            retry = error.headers.get("Retry-After", "") if error.headers else ""
            reset = error.headers.get("X-RateLimit-Reset", "") if error.headers else ""
            exhausted = error.headers and error.headers.get("X-RateLimit-Remaining") == "0"
            delay = int(retry) if re.fullmatch(r"[0-9]{1,10}", retry or "") else 0
            if exhausted and re.fullmatch(r"[0-9]{1,12}", reset or ""):
                delay = max(delay, int(reset) - datetime.now(timezone.utc).timestamp())
            raise GithubRequestError(delay) from None
        except (OSError, ValueError, HTTPException):
            raise GithubRequestError() from None

    def fields(self, item, names):
        credential = self._authorization.removeprefix("Bearer ")
        result = {}
        for name in names:
            value = item.get(name)
            if isinstance(value, str) and credential and credential in value:
                value = "[redacted]"
            result[name] = value if isinstance(value, (str, int, bool)) else None
        return result

    def _read(self, key):
        if key == "pulls":
            pulls = self.request("pulls?state=open&sort=updated&direction=desc&per_page=5")
            return [self.fields(item, ("number", "title", "html_url", "draft", "updated_at"))
                    for item in pulls]
        runs = self.request(f"actions/workflows/{key}/runs?per_page=1")["workflow_runs"]
        return self.fields(runs[0], ("status", "conclusion", "html_url", "updated_at", "head_sha")) if runs else None

    def latest(self):
        if not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", self.repository or ""):
            raise FileNotFoundError("未配置 GitHub 仓库")
        now = monotonic()
        if now < self.expires:
            return self.data
        with self.lock:
            if monotonic() < self.expires:
                return self.data
            keys = ("pulls", *WORKFLOWS)
            errors = []
            payload = {}
            ttl = self.ttl
            with ThreadPoolExecutor(max_workers=len(keys)) as pool:
                pending = {key: pool.submit(self._read, key) for key in keys}
                for key, future in pending.items():
                    try:
                        payload[key] = future.result()
                    except (OSError, ValueError, KeyError, TypeError, IndexError, AttributeError) as error:
                        errors.append(key)
                        if key in self.data:
                            payload[key] = self.data[key]
                        if isinstance(error, GithubRequestError):
                            ttl = max(ttl, error.retry_delay)
            payload["errors"] = errors
            self.data = payload
            self.expires = monotonic() + ttl
            return payload


def startup_identity_of(server):
    """Return the identity fixed at process start. Never reads HEAD here."""
    dashboard = getattr(server, "dashboard", None)
    for candidate in (getattr(dashboard, "startup_identity", None), getattr(server, "startup_identity", None)):
        if isinstance(candidate, dict):
            return sanitize_identity(candidate)
    return {"version_id": None, "started_at": None}


class DashboardData:
    def __init__(self, root, vault, github, startup_identity=None, ledger_path=None):
        self.root = Path(root).resolve()
        self.vault = Path(vault).resolve()
        self.github = github
        self.startup_identity = sanitize_identity(startup_identity)
        self.ledger_path = ledger_path
        self.probe_lock = Lock()
        self.probe_expires = 0
        self.probe = {}
        self.pull_lock = Lock()
        self.pull_expires = 0
        self.pull_cache = None
        cache_path = None
        for parent in (self.vault / "outputs", self.root / "outputs"):
            if parent.is_dir() and not parent.is_symlink():
                cache_path = parent / ".repo-profile-cache.json"
                break
        if __package__:
            from .repo_profile import RepoProfiles
        else:
            from repo_profile import RepoProfiles
        self.profiles = RepoProfiles(
            cache_path=cache_path,
            token=os.environ.get("DASHBOARD_GITHUB_TOKEN", "").strip(),
        )
        if __package__:
            from .quota_observer import RefreshGate
        else:
            from quota_observer import RefreshGate
        self.quota_gate = RefreshGate()
        self.quota_memory = None
        self.deepseek_query = None
        self.qwen_query = None

    def runtime_status(self):
        with self.probe_lock:
            if monotonic() >= self.probe_expires:
                observed = read_cron_state()
                self.probe = {
                    "cron": {"active": None, "reason_code": cron_reason_code(observed)},
                    "ops": ops_status(observed),
                    "runtime_sampled_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                }
                self.probe_expires = monotonic() + 30
            return self.probe

    def _published_file(self, source):
        if not relative_path(source):
            raise FileNotFoundError("source_missing")
        runtime = source.split("/", 1)[0] in RUNTIME_ROOTS
        roots = (self.vault, self.root) if runtime else (self.root,)
        choices = []
        for root in roots:
            path = (root / source).resolve()
            if not any(path != allowed and path.is_relative_to(allowed) and path == allowed / source for allowed in roots):
                continue
            try:
                modified = path.stat().st_mtime_ns
            except FileNotFoundError:
                continue
            if path.is_file():
                if source == SECTOR_CARDS_SOURCE and path == self.vault / source:
                    return path
                choices.append((modified, path))
        if not choices:
            raise FileNotFoundError(source)
        return max(choices, key=lambda pair: pair[0])[1]

    def _is_native(self, source):
        if not relative_path(source) or ".." in source or not NATIVE_PATH.fullmatch(source):
            return False
        config = self._read_file("config/dashboard_modules.json", False)
        return isinstance(config, list) and any(
            isinstance(item, dict) and not item.get("template") and
            item.get("entry_type") == "native_data" and item.get("source") == source
            for item in config
        )

    def _read_file(self, source, as_text):
        path = self._published_file(source)
        with path.open(encoding="utf-8") as stream:
            return stream.read() if as_text else json.load(stream)

    def _artifact(self, source, threshold, now):
        try:
            metadata = self._published_file(source).stat()
        except FileNotFoundError:
            return {"path":source, "status":"missing"}
        except OSError:
            return {"path":source, "status":"error"}
        modified = datetime.fromtimestamp(metadata.st_mtime, timezone.utc)
        age = round((now - modified).total_seconds() / 3600, 1)
        return {"path":source, "status":"ok" if age <= threshold else "stale",
                "updated_at":modified.isoformat(timespec="seconds"), "age_hours":age,
                "size_bytes":metadata.st_size}

    def _raw_summary(self):
        try:
            value = self._read_file(SUMMARY_SOURCE, False)
        except (OSError, ValueError):
            return None
        return value if isinstance(value, dict) else None

    def _cached_pulls(self):
        if __package__:
            from .architecture_briefing import fetch_merged_pulls
        else:
            from architecture_briefing import fetch_merged_pulls
        now = monotonic()
        with self.pull_lock:
            if self.pull_cache is not None and now < self.pull_expires:
                return self.pull_cache
            payload = fetch_merged_pulls()
            self.pull_cache = payload
            self.pull_expires = now + (300 if payload.get("status") == "ok" else 30)
            return payload

    def architecture_view(self):
        if __package__:
            from .architecture_briefing import build_briefing
        else:
            from architecture_briefing import build_briefing
        return build_briefing(
            self.root,
            now=datetime.now(timezone.utc),
            summary=self._raw_summary(),
            pulls=self._cached_pulls(),
        )

    def deep_dive_directory(self):
        vault_out = self.vault / "outputs"
        if vault_out.is_dir() and not vault_out.is_symlink():
            return vault_out
        root_out = self.root / "outputs"
        root_out.mkdir(parents=True, exist_ok=True)
        return root_out

    def _quota_module(self):
        if __package__:
            from . import quota_observer
        else:
            import quota_observer
        return quota_observer

    def _quota_ledger_module(self):
        if __package__:
            from . import quota_ledger
        else:
            import quota_ledger
        return quota_ledger

    def _quota_ledger_dir(self):
        observer = self._quota_module()
        return observer._snapshot_dir(self.root, self.vault, os.environ, None)

    def read_quota_ledger(self):
        """Read-only projection of the subscription ledger. No network."""
        ledger = self._quota_ledger_module()
        try:
            directory = self._quota_ledger_dir()
        except (OSError, ImportError, ValueError, KeyError, TypeError) as exc:
            print(f"quota ledger directory: {type(exc).__name__}", file=sys.stderr)
            directory = None
        if directory is None:
            return ledger.project_ledger(Path(self.vault) / "outputs" / "quota" / "_absent")
        return ledger.project_ledger(directory)

    def _attach_quota_ledger(self, board):
        try:
            board["ledger"] = self.read_quota_ledger()
        except (OSError, ImportError, ValueError, KeyError, TypeError) as exc:
            print(f"quota ledger read: {type(exc).__name__}", file=sys.stderr)

    def read_quota(self):
        observer = self._quota_module()
        try:
            board = observer.read_quota_status(
                root=self.root,
                vault=self.vault,
                env=os.environ,
                memory=self.quota_memory,
            )
        except (OSError, ImportError, ValueError, KeyError, TypeError) as exc:
            print(f"quota status read: {type(exc).__name__}", file=sys.stderr)
            board = observer.empty_board()
        self._attach_quota_ledger(board)
        return board

    def refresh_quota(self, trigger):
        observer = self._quota_module()
        if trigger != observer.OPERATOR_CLICK:
            raise observer.InteractiveOnly("interactive_only")
        if not self.quota_gate.allow():
            raise observer.RateLimited("rate_limited")
        board = observer.refresh_quota_status(
            trigger,
            root=self.root,
            vault=self.vault,
            env=os.environ,
            deepseek_query=self.deepseek_query,
            qwen_query=self.qwen_query,
        )
        self.quota_memory = board
        self._sync_deepseek_ledger(board)
        self._attach_quota_ledger(board)
        return board

    def _sync_deepseek_ledger(self, board):
        """After an operator-click refresh, copy a successful DeepSeek balance into the ledger."""
        try:
            row = next((item for item in board["providers"] if item.get("provider") == "deepseek"), None)
            if row is None:
                return
            display = row.get("remaining_display")
            if row.get("status") != "ok" or not isinstance(display, str):
                return
            amount, unit = display.split(" ", 1)
            directory = self._quota_ledger_dir()
            if directory is None:
                return
            self._quota_ledger_module().record_observation(
                directory,
                "deepseek",
                plan="API 余额",
                balance=float(amount),
                unit=unit,
                source="official_api",
                observed_at=row.get("collected_at"),
            )
        except (OSError, ImportError, ValueError, KeyError, TypeError, AttributeError) as exc:
            print(f"quota ledger sync: {type(exc).__name__}", file=sys.stderr)

    def inbox_pending_summary(self):
        """Counts and timestamps only. Never returns message text or absolute paths."""
        empty = {"count": 0, "newest_at": None, "oldest_at": None}
        try:
            from guards.outbound_guard import guard_outbound
        except ImportError:  # repo-root import of scripts.dashboard_api
            from scripts.guards.outbound_guard import guard_outbound
        guard_outbound(empty, channel="readonly_summary")
        pending = self.vault / "inbox" / "muse" / "pending"
        try:
            if pending.is_symlink() or not pending.is_dir():
                return empty
            vault_root = self.vault.resolve()
            if not pending.resolve().is_relative_to(vault_root):
                return empty
            times = []
            for entry in pending.iterdir():
                try:
                    if entry.is_symlink() or not entry.is_file():
                        continue
                    if not entry.resolve().is_relative_to(vault_root):
                        continue
                    times.append(datetime.fromtimestamp(entry.stat().st_mtime, timezone.utc))
                except (OSError, ValueError, OverflowError):
                    continue
        except OSError:
            return empty
        if not times:
            return empty
        summary = {
            "count": len(times),
            "newest_at": max(times).isoformat(timespec="seconds"),
            "oldest_at": min(times).isoformat(timespec="seconds"),
        }
        guard_outbound(summary, channel="readonly_summary")
        return summary

    def _review_queue_module(self):
        module = getattr(self, "_review_queue_mod", None)
        if module is None:
            module = load_review_queue()
            self._review_queue_mod = module
        return module

    def review_queue_health(self):
        """Queue counts only. Never returns titles, URLs, bodies, or absolute paths."""
        empty = {
            "schema": "review_health_v1",
            "pending_count": 0,
            "max_dwell_hours": None,
            "alert_over_12h": False,
            "digested_24h": 0,
            "timeout_rejected_24h": 0,
        }
        root = self.vault / "inbox" / "review"
        try:
            if not root.exists():
                return empty
            if root.is_symlink() or not root.is_dir():
                return empty
            if not root.resolve().is_relative_to(self.vault.resolve()):
                return empty
            summary = self._review_queue_module().health_summary(root, datetime.now(timezone.utc))
        except Exception:
            return empty
        if not isinstance(summary, dict):
            return empty
        projected = {}
        for key, fallback in empty.items():
            got = summary.get(key, fallback)
            if key == "schema":
                if got != empty["schema"]:
                    return empty
            elif key in {"pending_count", "digested_24h", "timeout_rejected_24h"}:
                if isinstance(got, bool) or not isinstance(got, int) or got < 0:
                    return empty
            elif key == "max_dwell_hours":
                if got is not None and (isinstance(got, bool) or not isinstance(got, (int, float))):
                    return empty
            elif key == "alert_over_12h":
                if not isinstance(got, bool):
                    return empty
            projected[key] = got
        return projected

    def _parse_preview_timestamp(self, value):
        if isinstance(value, datetime):
            return value.astimezone(timezone.utc) if value.tzinfo else value.replace(tzinfo=timezone.utc)
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            try:
                return datetime.fromtimestamp(value, timezone.utc)
            except (ValueError, OverflowError, OSError):
                return None
        if isinstance(value, str):
            text = value.strip()
            if not text:
                return None
            if text.endswith("Z"):
                text = text[:-1] + "+00:00"
            parsed = None
            try:
                parsed = datetime.fromisoformat(text)
            except ValueError:
                for fmt in (
                    "%Y-%m-%dT%H:%M:%S",
                    "%Y-%m-%d %H:%M:%S",
                    "%Y-%m-%dT%H:%M:%S.%f",
                    "%Y-%m-%d %H:%M:%S.%f",
                ):
                    try:
                        parsed = datetime.strptime(text, fmt)
                        break
                    except ValueError:
                        continue
            if parsed is None:
                return None
            if parsed.tzinfo is None:
                parsed = parsed.replace(tzinfo=timezone.utc)
            return parsed.astimezone(timezone.utc)
        return None

    def _review_preview_sensitive_text(self, value):
        if not isinstance(value, str):
            return False
        lowered = value.lower()
        markers = (
            "/home/",
            "begin private key",
            "private key",
            "traceback (most recent call last)",
            "/vault/",
            "file://",
        )
        return any(marker in lowered for marker in markers)

    def review_queue_preview(self):
        """Read-only preview of pending review items. Never enables approve/reject writes."""
        empty = {"schema": "review_preview_v1", "items": [], "skipped_count": 0}
        try:
            try:
                from guards import outbound_guard
            except ImportError:
                try:
                    from scripts.guards import outbound_guard
                except ImportError:
                    return empty

            guard_outbound = outbound_guard.guard_outbound
            blocked_exc = getattr(outbound_guard, "OutboundBlocked", Exception)
            if not (isinstance(blocked_exc, type) or (isinstance(blocked_exc, tuple) and blocked_exc)):
                blocked_exc = Exception

            root = self.vault / "inbox" / "review"
            if not root.exists():
                return empty
            if root.is_symlink() or not root.is_dir():
                return empty
            vault_root = self.vault.resolve()
            if not root.resolve().is_relative_to(vault_root):
                return empty

            queue = self._review_queue_module()
            try:
                entries = queue.list_items(root)
                if not isinstance(entries, (list, tuple)):
                    entries = list(entries)
                pending = queue.pending_records(entries)
            except Exception:
                return empty

            if not isinstance(pending, (list, tuple)):
                pending = list(pending)

            now = datetime.now(timezone.utc)
            items = []
            skipped = 0

            for record in pending:
                try:
                    if isinstance(record, (tuple, list)) and len(record) == 3 and isinstance(record[2], dict):
                        record = record[2]
                    if not isinstance(record, dict):
                        skipped += 1
                        continue

                    status = record.get("status")
                    if status is not None:
                        if not isinstance(status, str) or status.strip().lower() != "pending":
                            skipped += 1
                            continue
                    if record.get("decided_at") or record.get("approved_at") or record.get("rejected_at"):
                        skipped += 1
                        continue

                    raw_url = record.get("url")
                    if not isinstance(raw_url, str) or not raw_url.strip():
                        skipped += 1
                        continue
                    if self._review_preview_sensitive_text(raw_url):
                        skipped += 1
                        continue

                    try:
                        normalized = queue.normalize_url(raw_url)
                    except Exception:
                        normalized = None
                    if not isinstance(normalized, str) or not normalized.strip():
                        skipped += 1
                        continue
                    if self._review_preview_sensitive_text(normalized):
                        skipped += 1
                        continue

                    parts = urlsplit(normalized)
                    if (
                        parts.scheme != "https"
                        or not parts.netloc
                        or "@" in parts.netloc
                        or parts.username
                        or parts.password
                    ):
                        skipped += 1
                        continue

                    parsed_at = self._parse_preview_timestamp(record.get("enqueued_at"))
                    if parsed_at is None:
                        skipped += 1
                        continue

                    item_id = record.get("item_id")
                    if item_id is None or str(item_id).strip() == "":
                        item_id = record.get("id")
                    if item_id is None or str(item_id).strip() == "":
                        item_id = record.get("external_id")
                    if item_id is None or str(item_id).strip() == "":
                        skipped += 1
                        continue

                    title = record.get("title")
                    if not isinstance(title, str) or not title.strip():
                        skipped += 1
                        continue

                    source = record.get("source")
                    if source is None:
                        source = ""
                    if not isinstance(source, str):
                        skipped += 1
                        continue

                    if any(
                        self._review_preview_sensitive_text(value)
                        for value in (str(item_id), title, source, normalized)
                    ):
                        skipped += 1
                        continue

                    enqueued_out = record.get("enqueued_at")
                    if not isinstance(enqueued_out, str) or not enqueued_out.strip():
                        enqueued_out = parsed_at.isoformat(timespec="seconds")

                    projected = {
                        "item_id": str(item_id),
                        "source": source,
                        "title": title,
                        "url": normalized,
                        "enqueued_at": enqueued_out,
                        "dwell_hours": round(max(0.0, (now - parsed_at).total_seconds() / 3600.0), 2),
                        "status": "pending",
                    }
                    original_text = {
                        key: projected[key]
                        for key in ("item_id", "source", "title", "url", "enqueued_at")
                    }

                    payload_for_guard = dict(projected)
                    try:
                        sanitized = guard_outbound(payload_for_guard, channel="generic")
                    except blocked_exc:
                        skipped += 1
                        continue
                    except (OSError, ValueError, TypeError, KeyError, re.error) as exc:
                        print(f"review preview guard: {type(exc).__name__}", file=sys.stderr)
                        skipped += 1
                        continue

                    if sanitized is None:
                        sanitized = payload_for_guard
                    if not isinstance(sanitized, dict):
                        skipped += 1
                        continue

                    guard_changed = False
                    for key, original in original_text.items():
                        if key not in sanitized or sanitized[key] != original:
                            guard_changed = True
                            break
                    if guard_changed:
                        skipped += 1
                        continue

                    projected = {key: sanitized.get(key, projected[key]) for key in projected}

                    if not all(
                        isinstance(projected.get(key), str)
                        for key in ("item_id", "source", "title", "url", "enqueued_at")
                    ):
                        skipped += 1
                        continue
                    if not projected["item_id"].strip() or not projected["title"].strip():
                        skipped += 1
                        continue
                    if any(
                        self._review_preview_sensitive_text(projected.get(key))
                        for key in ("item_id", "source", "title", "url", "enqueued_at")
                    ):
                        skipped += 1
                        continue

                    safe_parts = urlsplit(projected["url"])
                    if (
                        safe_parts.scheme != "https"
                        or not safe_parts.netloc
                        or "@" in safe_parts.netloc
                        or safe_parts.username
                        or safe_parts.password
                    ):
                        skipped += 1
                        continue

                    dwell_value = projected.get("dwell_hours")
                    if isinstance(dwell_value, bool) or not isinstance(dwell_value, (int, float)):
                        skipped += 1
                        continue
                    projected["dwell_hours"] = round(max(0.0, float(dwell_value)), 2)
                    projected["status"] = "pending"

                    items.append(projected)
                except Exception:
                    skipped += 1
                    continue

            return {"schema": "review_preview_v1", "items": items, "skipped_count": skipped}
        except Exception:
            return empty

    def read(self, source):
        if source == "cockpit:sector_reports":
            return incoming_sector_reports.scan_reports()
        if isinstance(source, str) and source.startswith("cockpit:"):
            section = source.split(":", 1)[1]
            if section not in COCKPIT_SECTIONS:
                raise FileNotFoundError(source)
            return cockpit_v2.build(section, self, datetime.now(timezone.utc))
        if source == "quota_status":
            return self.read_quota()
        if source == INBOX_SUMMARY_SOURCE:
            return self.inbox_pending_summary()
        if source == REVIEW_HEALTH_SOURCE:
            return self.review_queue_health()
        if source == PREVIEW_SOURCE:
            return self.review_queue_preview()
        if source == "work_ledger":
            return self._work_ledger_aggregate()
        if source == "github":
            return self.github.latest()
        if source == "architecture_briefing":
            return self.architecture_view()
        profile = re.fullmatch(r"repo_profile:([A-Za-z0-9_.-]+)/([A-Za-z0-9_.-]+)", source or "")
        if profile:
            owner, repo = profile.group(1), profile.group(2)
            if owner in {".", ".."} or repo in {".", ".."}:
                raise FileNotFoundError(source)
            try:
                return self.profiles.one(owner, repo, datetime.now(timezone.utc))
            except ValueError:
                raise FileNotFoundError(source) from None
        if source in TEXT_FILES:
            return self._read_file(source, True)
        if source not in JSON_FILES and not self._is_native(source):
            raise FileNotFoundError(source)
        try:
            value = self._read_file(source, False)
        except FileNotFoundError:
            if source != SECTOR_CARDS_SOURCE:
                raise
            value = self._read_file(SECTOR_CARDS_SEED, False)
        if source == SUMMARY_SOURCE:
            if not isinstance(value, dict):
                raise ValueError("summary_unavailable")
            return present_public_summary(value, datetime.now(timezone.utc))
        if source == "outputs/system_status.json" and isinstance(value, dict):
            now = datetime.now(timezone.utc)
            value = strip_log_fields(value)
            value.update(self.runtime_status())
            try:
                curated = self._read_file("outputs/curated_candidates.json", False)
                if isinstance(curated, dict):
                    value["metrics"] = {
                        **(value["metrics"] if isinstance(value.get("metrics"), dict) else {}),
                        "raw_count": curated.get("raw_count"), "dedup_skipped": curated.get("dedup_skipped"),
                        "curated_count": curated.get("count"), "model": curated.get("model"),
                    }
            except (OSError, ValueError):
                pass
            artifacts = value.get("artifacts")
            value["artifacts"] = dict(artifacts) if isinstance(artifacts, dict) else {}
            value["artifacts"].update({key: self._artifact(path, limit, now)
                                       for key, (path, limit) in ARTIFACTS.items()})
            stages = [value["artifacts"][key]["status"] for key in ("curated_candidates", "wechat_digest")]
            value["pipeline_status"] = "ok" if all(status == "ok" for status in stages) else "stale"
            try:
                value["host"] = host_metrics()
                value["host_sampled_at"] = now.isoformat(timespec="seconds")
            except OSError:
                value["host_stale"] = True
            value["freshness"] = assess_freshness(value.get("generated_at"), now)
            value["consistency"] = "unknown"
            value["reason_code"] = summary_reason(value["freshness"])
            identity = sanitize_identity(self.startup_identity)
            value["observations"] = reproject_stored_observations(value, now)
            value["service_identity"] = identity
            value["release"] = resolve_release_view(value.get("release"), identity)
            value["collector_identity"] = sanitize_identity(value.get("collector_identity"))
            value = strip_log_fields(value)
        return value

    def _work_ledger_aggregate(self):
        """Closed counts only. Never returns ledger text, paths, or raw rows."""
        try:
            if __package__:
                from . import work_ledger
            else:
                import work_ledger
            path = self.ledger_path if self.ledger_path is not None else work_ledger.configured_path()
            if path is None:
                return work_ledger.empty_aggregate(available=False)
            return work_ledger.read_aggregate(Path(path), now=datetime.now(timezone.utc))
        except Exception:
            return {
                "schema": "work_ledger_aggregate_v1",
                "available": False,
                "evaluation_coverage_denominator": "optimize_tasks_past_observation_due",
                "evaluation_due_count": 0,
                "evaluation_covered_count": 0,
                "evaluation_coverage": None,
                "evaluated_task_count": 0,
                "groups": [],
                "totals": {
                    "task_count": 0,
                    "run_count": 0,
                    "success_count": 0,
                    "failure_count": 0,
                    "canceled_count": 0,
                    "unknown_count": 0,
                    "terminal_run_count": 0,
                    "failure_rate": None,
                    "machine_duration_seconds": None,
                },
            }


MAX_REPORT_BODY = 65536


def load_review_queue():
    spec = spec_from_file_location("review_queue", ROOT / "ops/scripts/review_queue.py")
    module = module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def load_sector_updater():
    spec = spec_from_file_location("update_sector_card", ROOT / "ops/scripts/update_sector_card.py")
    module = module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def sector_llm_authorized():
    """Automatic sector-report model calls stay off until this is exactly '1'."""
    return os.environ.get("AI_HUB_ALLOW_SECTOR_LLM", "").strip() == "1"


class LlmUnauthorized(RuntimeError):
    """Raised when a sector report would have called a model without authorization."""


def ingest_sector_report(payload, data_path, dashscope_key, updater=None):
    if not sector_llm_authorized():
        raise LlmUnauthorized("llm_unauthorized")
    updater = updater or load_sector_updater()
    if not isinstance(payload, dict):
        raise ValueError("请求体必须是 JSON 对象")
    raw_date = payload.get("date")
    if not isinstance(raw_date, str) or not raw_date.strip() or raw_date.strip() in ("未知", "unknown", "null"):
        report_date = datetime.now(updater.BEIJING).date().isoformat()
    else:
        report_date = raw_date.strip()
    args = SimpleNamespace(
        report_file=None,
        text=payload.get("text") if payload.get("text") is not None else payload.get("summary"),
        title=payload.get("title"),
        source=payload.get("source") or "Muse 投研简报",
        date=report_date,
        url=payload.get("url"),
        score=payload.get("score"),
    )
    cards = updater.read_cards(data_path)
    report = updater.load_report(args)
    if updater.duplicate(cards, report):
        return {"status": "skipped", "reason": "duplicate"}
    decision = updater.request_decision(cards, report, dashscope_key)
    now = datetime.now(updater.BEIJING)
    if not updater.apply_decision(cards, report, decision, now):
        return {"status": "skipped", "reason": "no_marginal_change"}
    with updater.write_lock(data_path):
        current = updater.read_cards(data_path)
        if not updater.apply_decision(current, report, decision, now):
            return {"status": "skipped", "reason": "duplicate"}
        updater.save_cards(data_path, current)
    return {"status": "updated", "sector_id": decision.get("sector_id"), "kind": decision.get("kind")}


MUSE_LOG_PREFIX = "/api/muse/"
_SHANGHAI = timezone(timedelta(hours=8))
_LOG_PATH_UNSAFE = re.compile(r"[^A-Za-z0-9/_.\-]")


def muse_access_log_line(method, raw_path, status, client_address, forwarded_for="", now=None):
    """One redacted log line for /api/muse/* requests, or None for other paths.

    Records only: UTC+8 timestamp, HTTP method, path (no query string), status code and a
    short one-way hash of the client address. No headers (including Authorization), tokens,
    query values or request bodies ever enter the line. The forwarded address is used solely
    as hash input and is never written out.
    """
    path = urlsplit(str(raw_path)).path
    if not path.startswith(MUSE_LOG_PREFIX):
        return None
    peer = forwarded_for.split(",")[0].strip() if forwarded_for else ""
    if not peer:
        peer = str(client_address[0]) if client_address else "unknown"
    src = hashlib.sha256(peer.encode("utf-8", "replace")).hexdigest()[:8]
    stamp = (now or datetime.now(_SHANGHAI)).astimezone(_SHANGHAI).strftime("%Y-%m-%dT%H:%M:%S+08:00")
    method = _LOG_PATH_UNSAFE.sub("_", str(method))[:10]
    safe_path = _LOG_PATH_UNSAFE.sub("_", path)[:120]
    return f"muse-access {stamp} {method} {safe_path} {int(status)} src={src}"


class ThreadingHTTPServer(_ThreadingHTTPServer):
    """Limit worker creation, including clients still sending request headers."""

    daemon_threads = True

    def __init__(self, *args, **kwargs):
        self._slots = BoundedSemaphore(8)
        super().__init__(*args, **kwargs)

    def process_request(self, request, client_address):
        if not self._slots.acquire(blocking=False):
            try:
                request.sendall(b"HTTP/1.1 503 Service Unavailable\r\n"
                                b"Connection: close\r\nContent-Length: 0\r\n\r\n")
            except OSError as exc:
                print(f"dashboard overload reply: {type(exc).__name__}", file=sys.stderr)
            finally:
                self.shutdown_request(request)
            return
        try:
            super().process_request(request, client_address)
        except (OSError, RuntimeError, MemoryError):
            # No worker was started to return the slot.
            self._slots.release()
            raise

    def process_request_thread(self, request, client_address):
        try:
            super().process_request_thread(request, client_address)
        finally:
            self._slots.release()


class Handler(BaseHTTPRequestHandler):
    def reply(self, status, payload):
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Cache-Control", CACHE_CONTROL)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        url = urlsplit(self.path)
        if url.path == "/api/muse/outbox":
            muse_outbox.handle_get(self)
            return
        if url.path == "/api/muse/inbox":
            muse_inbox.handle_method_not_allowed(self)
            return
        if url.path == "/api/dashboard/health":
            identity = startup_identity_of(self.server)
            self.reply(200, {
                "ok": True,
                "startup_version_id": identity.get("version_id"),
                "started_at": identity.get("started_at"),
            })
            return
        if url.path != "/api/dashboard":
            self.reply(404, {"error": "not_found"})
            return
        sources = parse_qs(url.query).get("source", [])
        if len(sources) != 1:
            self.reply(400, {"error": "invalid_source"})
            return
        try:
            data = self.server.dashboard.read(sources[0])
        except FileNotFoundError:
            self.reply(404, {"error": "source_missing"})
        except (OSError, ValueError, RuntimeError):
            self.reply(503, {"error": "source_unavailable"})
        else:
            self.reply(200, {"data": data})

    def do_POST(self):
        muse_path = urlsplit(self.path).path
        if muse_path in ("/api/muse/outbox", "/api/muse/ack"):
            muse_outbox.handle_post(self, muse_path)
            return
        if muse_path == "/api/muse/inbox":
            muse_inbox.handle_post(self)
            return
        if urlsplit(self.path).path == "/api/quota-refresh":
            self.reply_quota_refresh()
            return
        if urlsplit(self.path).path == "/api/repo-deep-dive":
            self.reply_repo_deep_dive()
            return
        if urlsplit(self.path).path != "/api/sector-report":
            self.reply(404, {"error": "not_found"})
            return
        expected_token = os.environ.get("SECTOR_WEBHOOK_TOKEN", "").strip()
        if not expected_token:
            self.reply(503, {"error": "webhook_unconfigured"})
            return
        auth = self.headers.get("Authorization", "")
        if not auth.startswith("Bearer ") or not hmac.compare_digest(auth[7:].strip(), expected_token):
            self.reply(401, {"error": "unauthorized"})
            return
        try:
            length = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            self.reply(400, {"error": "invalid_content_length"})
            return
        if length <= 0 or length > MAX_REPORT_BODY:
            self.reply(413 if length > MAX_REPORT_BODY else 400, {"error": "invalid_body_size"})
            return
        try:
            payload = json.loads(self.rfile.read(length).decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            self.reply(400, {"error": "invalid_json"})
            return
        if not sector_llm_authorized():
            self.reply(503, {"error": "llm_unauthorized", "status": "pending_review"})
            return
        dashscope_key = os.environ.get("DASHSCOPE_API_KEY", "").strip()
        if not dashscope_key:
            self.reply(503, {"error": "llm_unconfigured"})
            return
        data_path = getattr(self.server, "sector_data_path", None) or (self.server.vault / "outputs/sector_cards.json")
        try:
            result = ingest_sector_report(payload, data_path, dashscope_key, updater=getattr(self.server, "sector_updater", None))
        except LlmUnauthorized:
            self.reply(503, {"error": "llm_unauthorized", "status": "pending_review"})
        except ValueError as err:
            self.reply(400, {"error": "invalid_report", "detail": str(err)})
        except (OSError, KeyError, TypeError, IndexError):
            self.reply(502, {"error": "ingest_failed"})
        else:
            self.reply(200, result)

    def do_PUT(self):
        if urlsplit(self.path).path == "/api/muse/inbox":
            muse_inbox.handle_method_not_allowed(self)
            return
        self.send_error(501, "Unsupported method ('PUT')")

    def do_DELETE(self):
        if urlsplit(self.path).path == "/api/muse/inbox":
            muse_inbox.handle_method_not_allowed(self)
            return
        self.send_error(501, "Unsupported method ('DELETE')")

    def do_PATCH(self):
        if urlsplit(self.path).path == "/api/muse/inbox":
            muse_inbox.handle_method_not_allowed(self)
            return
        self.send_error(501, "Unsupported method ('PATCH')")

    def reply_quota_refresh(self):
        observer = self.server.dashboard._quota_module()
        try:
            length = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            self.reply(400, {"error": "invalid_content_length"})
            return
        if length <= 0 or length > 4096:
            self.reply(413 if length > 4096 else 400, {"error": "invalid_body_size"})
            return
        try:
            payload = json.loads(self.rfile.read(length).decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            self.reply(400, {"error": "invalid_json"})
            return
        trigger = payload.get("trigger") if isinstance(payload, dict) else None
        try:
            board = self.server.dashboard.refresh_quota(trigger)
        except observer.InteractiveOnly:
            self.reply(403, {"error": "interactive_only"})
        except observer.RateLimited:
            self.reply(429, {"error": "rate_limited"})
        except Exception:
            self.reply(503, {"error": "quota_unavailable"})
        else:
            self.reply(200, {"data": board})

    def reply_repo_deep_dive(self):
        if __package__:
            from .qwen_deep_dive import (
                InteractiveOnly, LlmUnconfigured, configured_api_key, interactive_deep_dive, save_deep_dive,
            )
            from .repo_profile import parse_github_url
        else:
            from qwen_deep_dive import (
                InteractiveOnly, LlmUnconfigured, configured_api_key, interactive_deep_dive, save_deep_dive,
            )
            from repo_profile import parse_github_url
        try:
            length = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            self.reply(400, {"error": "invalid_content_length"})
            return
        if length <= 0 or length > 8192:
            self.reply(413 if length > 8192 else 400, {"error": "invalid_body_size"})
            return
        try:
            payload = json.loads(self.rfile.read(length).decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            self.reply(400, {"error": "invalid_json"})
            return
        if not isinstance(payload, dict) or payload.get("trigger") != "operator_click":
            self.reply(403, {"error": "interactive_only"})
            return
        parsed = parse_github_url(payload.get("url"))
        if parsed is None:
            self.reply(400, {"error": "invalid_github_url"})
            return
        api_key = configured_api_key()
        if not api_key:
            self.reply(503, {"error": "llm_unconfigured"})
            return
        owner, repo = parsed
        url = f"https://github.com/{owner}/{repo}"
        try:
            profile = self.server.dashboard.profiles.one(owner, repo, datetime.now(timezone.utc))
        except (OSError, ValueError, TypeError):
            profile = None
        try:
            record = interactive_deep_dive(
                trigger="operator_click",
                url=url,
                hub=self.server.dashboard.root,
                api_key=api_key,
                profile=profile,
            )
            save_deep_dive(self.server.dashboard.deep_dive_directory(), record)
        except LlmUnconfigured:
            self.reply(503, {"error": "llm_unconfigured"})
        except InteractiveOnly:
            self.reply(403, {"error": "interactive_only"})
        except (OSError, ValueError, KeyError, TypeError, IndexError):
            self.reply(502, {"error": "deep_dive_failed"})
        else:
            self.reply(200, record)

    def log_message(self, _format, *_args):
        pass

    def log_request(self, code="-", size="-"):
        """Redacted access log, only for /api/muse/*. Never reads credentials or bodies."""
        try:
            line = muse_access_log_line(self.command, self.path, code, self.client_address, self.headers.get("X-Forwarded-For", ""))
        except Exception:
            return
        if line:
            sys.stderr.write(line + "\n")
            sys.stderr.flush()
            try:
                cockpit_v2.record_muse_access(int(code), datetime.now(timezone.utc))
            except Exception:
                pass


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", type=int, default=8766)
    parser.add_argument("--vault", type=vault_argument, help="relative override under the working directory")
    args = parser.parse_args()
    args.vault = args.vault or configured_vault()
    github = GithubStatus(os.environ.get("DASHBOARD_GITHUB_REPO", "Sherry-yanqi/ai-hub"),
                          os.environ.get("DASHBOARD_GITHUB_TOKEN", ""))
    started = datetime.now(timezone.utc)
    identity = capture_startup_identity(ROOT, now=started)
    with ThreadingHTTPServer((BIND_ADDRESS, args.port), Handler) as server:
        server.startup_identity = identity
        server.dashboard = DashboardData(ROOT, args.vault, github, startup_identity=identity)
        server.vault = args.vault
        print(f"Dashboard API listening on 127.0.0.1:{args.port}", flush=True)
        server.serve_forever()


if __name__ == "__main__":
    main()
