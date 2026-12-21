#!/usr/bin/env python3
"""Loopback GitHub webhook: verify, persist, acknowledge, then deploy serially.

The delivery ledger stores ids, SHAs, and closed result codes. It does not
store request bodies, signatures, command output, or exception text.
A repeated delivery returns the stored record and does not deploy again.
An older target cannot move a newer checkout backwards.
"""
from __future__ import annotations

import fcntl
import hashlib
import hmac
import json
import os
import re
import subprocess
import sys
import threading
import time
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from tempfile import NamedTemporaryFile

import work_ledger
from collect_status import (
    ACCEPTANCE_NOT_ACCEPTED,
    ACCEPTANCE_PENDING,
    ACCEPTANCE_STATES,
    ACCEPTANCE_UNKNOWN,
    RUNNING_PENDING,
    RUNNING_STATES,
    RUNNING_UNKNOWN,
    _is_sha,
    _timestamp_text,
    porcelain_dirty,
)

if __package__:
    from .vault_paths import vault_dir as configured_vault
else:
    from vault_paths import vault_dir as configured_vault

REPO_FULL_NAMES = {
    "ai-hub": "Sherry-yanqi/ai-hub",
    "investment-research-system": "Sherry-yanqi/investment-research-system",
}
TARGET_REF = "refs/heads/main"
BIND_ADDRESS = "127.0.0.1"
BIND_PORT = 8765
MAX_BODY_BYTES = 1024 * 1024
ZERO_SHA = "0" * 40
DELIVERY_ID_RE = re.compile(r"[A-Za-z0-9._-]{8,128}")
EVENT_RE = re.compile(r"[A-Za-z_]{1,32}")


class DeliveryStateError(Exception):
    """State file exists but is unreadable, corrupt, or schema-invalid."""

DISPOSITIONS = frozenset({"queued", "ignored", "closed", "already_landed"})
IGNORE_REASONS = frozenset({"repository_identity", "target_branch", "target_sha"})
DEPLOY_RESULTS = frozenset({
    "landed", "mismatch", "failed", "rejected_rollback", "held", "already_landed",
})
DEPLOY_REASONS = frozenset({
    "fetch_failed",
    "remote_sha_mismatch",
    "pull_failed",
    "landed_sha_mismatch",
    "older_than_landed",
    "ancestry_unknown",
    "invalid_target",
    "status_collection_failed",
    "landed_unverified",
    "dirty_worktree",
    "worktree_unreadable",
    "target_missing",
    "reset_failed",
    "repo_not_ready",
    "deploy_failed",
    "already_landed",
    "deploy_locked",
    "state_corrupt",
    "rollback_unauthorized",
    "no_auth_configured",
    "auth_unreadable",
    "auth_invalid",
    "auth_not_pending",
    "auth_target_mismatch",
    "auth_expired",
    "auth_consume_failed",
})
ACTIONS = frozenset({"deploy", "rollback", "compensate"})
DEFAULT_DEPLOY_LOCK_TIMEOUT = 120.0


def load_secret() -> str:
    secret = os.environ.get("GITHUB_WEBHOOK_SECRET", "").strip()
    if secret:
        return secret
    env_file = configured_vault() / ".env"
    if env_file.exists():
        for raw in env_file.read_text(encoding="utf-8").splitlines():
            if raw.strip().startswith("GITHUB_WEBHOOK_SECRET="):
                return raw.split("=", 1)[1].strip().strip('"').strip("'")
    return ""


def log_msg(msg: str) -> None:
    ts = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")
    log_file = configured_vault() / "logs/webhook_deploy.log"
    log_file.parent.mkdir(parents=True, exist_ok=True)
    with log_file.open("a", encoding="utf-8") as handle:
        handle.write(f"[{ts}] {msg}\n")


def signature_ok(secret: str, body: bytes, header: str | None) -> bool:
    if not secret or not header or not isinstance(header, str):
        return False
    expected = "sha256=" + hmac.new(secret.encode("utf-8"), body, hashlib.sha256).hexdigest()
    return hmac.compare_digest(header, expected)


def limited_body(headers, reader, max_bytes: int = MAX_BODY_BYTES) -> tuple[int | None, dict | None, bytes]:
    raw = headers.get("Content-Length")
    if raw is None:
        data = reader.read(max_bytes + 1)
        if len(data) > max_bytes:
            return 413, {"ok": False, "error": "body_too_large"}, b""
        if not data:
            return 400, {"ok": False, "error": "invalid_body_size"}, b""
        return None, None, data
    if not isinstance(raw, str) or not re.fullmatch(r"[0-9]{1,10}", raw):
        return 400, {"ok": False, "error": "invalid_content_length"}, b""
    length = int(raw)
    if length > max_bytes:
        return 413, {"ok": False, "error": "body_too_large"}, b""
    if length <= 0:
        return 400, {"ok": False, "error": "invalid_body_size"}, b""
    data = reader.read(length)
    if len(data) != length:
        return 400, {"ok": False, "error": "incomplete_body"}, b""
    return None, None, data


def _closed(value: object, allowed: frozenset[str]) -> str | None:
    if isinstance(value, str) and value in allowed:
        return value
    return None


def public_delivery(record: object) -> dict:
    document = record if isinstance(record, dict) else {}
    delivery_id = document.get("delivery_id")
    if not isinstance(delivery_id, str) or not DELIVERY_ID_RE.fullmatch(delivery_id):
        delivery_id = None
    repo = document.get("repo") if document.get("repo") in REPO_FULL_NAMES else None
    acceptance_state = _closed(document.get("acceptance_state"), ACCEPTANCE_STATES)
    # Guard closed projection fields first; attach delivery_id after scan so
    # UUID substrings cannot false-positive cn_mobile and crash store reads.
    projected = {
        "ok": True,
        "delivery_id": None,
        "repo": repo,
        "ref": TARGET_REF if document.get("ref") == TARGET_REF else None,
        "target_sha": _is_sha(document.get("target_sha")),
        "received_at": _timestamp_text(document.get("received_at")),
        "disposition": _closed(document.get("disposition"), DISPOSITIONS),
        "ignore_reason": _closed(document.get("ignore_reason"), IGNORE_REASONS),
        "deploy_result": _closed(document.get("deploy_result"), DEPLOY_RESULTS),
        "deploy_reason": _closed(document.get("deploy_reason"), DEPLOY_REASONS),
        "deployed_sha": _is_sha(document.get("deployed_sha")),
        "deployed_at": _timestamp_text(document.get("deployed_at")),
        "running_state": _closed(document.get("running_state"), RUNNING_STATES),
        "acceptance_state": acceptance_state,
        "release_accepted": acceptance_state == "accepted",
    }
    try:
        from guards.outbound_guard import guard_outbound
    except ImportError:  # repo-root import of scripts.webhook_deploy
        from scripts.guards.outbound_guard import guard_outbound
    guard_outbound(projected, channel="webhook_public")
    projected["delivery_id"] = delivery_id
    return projected


def empty_state() -> dict:
    return {"schema": 1, "deliveries": {}, "repos": {}}


class DeliveryStore:
    def __init__(self, path: Path):
        self.path = Path(path)
        self._lock = threading.Lock()

    def load(self) -> dict:
        with self._lock:
            return self._read()

    def _read(self) -> dict:
        if not self.path.exists():
            return empty_state()
        try:
            raw_text = self.path.read_text(encoding="utf-8")
            raw = json.loads(raw_text)
        except (OSError, ValueError, TypeError) as exc:
            raise DeliveryStateError(f"state unreadable or corrupt: {exc}") from exc
        if not isinstance(raw, dict):
            raise DeliveryStateError("state root is not an object")
        schema = raw.get("schema")
        if schema is not None and schema != 1:
            raise DeliveryStateError(f"unsupported schema: {schema}")
        if "deliveries" in raw and not isinstance(raw.get("deliveries"), dict):
            raise DeliveryStateError("deliveries is not an object")
        if "repos" in raw and not isinstance(raw.get("repos"), dict):
            raise DeliveryStateError("repos is not an object")
        deliveries = raw.get("deliveries") if isinstance(raw.get("deliveries"), dict) else {}
        repos = raw.get("repos") if isinstance(raw.get("repos"), dict) else {}
        try:
            from guards.outbound_guard import OutboundBlocked
        except ImportError:  # repo-root import of scripts.webhook_deploy
            from scripts.guards.outbound_guard import OutboundBlocked
        clean_deliveries = {}
        for key, value in deliveries.items():
            if isinstance(key, str) and DELIVERY_ID_RE.fullmatch(key) and isinstance(value, dict):
                try:
                    projected = public_delivery(value)
                except OutboundBlocked:
                    # Skip a single poisoned historical record; do not fail the whole store.
                    continue
                except (TypeError, ValueError, KeyError):
                    continue
                projected["delivery_id"] = key
                clean_deliveries[key] = projected
        clean_repos = {}
        for name, value in repos.items():
            if name in REPO_FULL_NAMES and isinstance(value, dict):
                clean_repos[name] = _public_repo(value)
        return {"schema": 1, "deliveries": clean_deliveries, "repos": clean_repos}

    def _write(self, state: dict) -> bool:
        payload = json.dumps(state, ensure_ascii=False, indent=2) + "\n"
        staging = None
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            with NamedTemporaryFile("w", encoding="utf-8", dir=self.path.parent, delete=False) as handle:
                staging = Path(handle.name)
                handle.write(payload)
            staging.replace(self.path)
            return True
        except OSError:
            return False
        finally:
            if staging is not None:
                staging.unlink(missing_ok=True)

    def get_or_put(self, delivery_id: str, record: dict) -> tuple[str, dict]:
        with self._lock:
            state = self._read()
            existing = state["deliveries"].get(delivery_id)
            if isinstance(existing, dict):
                return "existing", existing
            target_sha = _is_sha(record.get("target_sha"))
            repo_name = record.get("repo")
            if target_sha and isinstance(repo_name, str):
                repo_state = state.get("repos", {}).get(repo_name) or {}
                landed = _is_sha(repo_state.get("landed_sha"))
                if landed == target_sha:
                    projected = public_delivery({**record, "disposition": "already_landed"})
                    projected["delivery_id"] = delivery_id
                    state["deliveries"][delivery_id] = projected
                    if not self._write(state):
                        return "persist_failed", {}
                    return "created", state["deliveries"][delivery_id]
            state["deliveries"][delivery_id] = public_delivery(record)
            if not self._write(state):
                return "persist_failed", {}
            return "created", state["deliveries"][delivery_id]

    def update(self, mutator) -> bool:
        with self._lock:
            state = self._read()
            mutator(state)
            return self._write(state)


def _public_repo(record: dict) -> dict:
    acceptance = record.get("acceptance") if isinstance(record.get("acceptance"), dict) else None
    safe_acceptance = None
    if isinstance(acceptance, dict):
        safe_acceptance = {
            "ok": acceptance.get("ok") is True,
            "version_id": _is_sha(acceptance.get("version_id")),
            "responded_version_id": _is_sha(acceptance.get("responded_version_id")),
            "accepted_at": _timestamp_text(acceptance.get("accepted_at")),
        }
    return {
        "target_sha": _is_sha(record.get("target_sha")),
        "landed_sha": _is_sha(record.get("landed_sha")),
        "landed_at": _timestamp_text(record.get("landed_at")),
        "running_state": _closed(record.get("running_state"), RUNNING_STATES) or RUNNING_UNKNOWN,
        "acceptance_state": _closed(record.get("acceptance_state"), ACCEPTANCE_STATES) or ACCEPTANCE_UNKNOWN,
        "acceptance": safe_acceptance,
        "last_accepted_sha": _is_sha(record.get("last_accepted_sha")),
        "last_accepted_at": _timestamp_text(record.get("last_accepted_at")),
        "last_delivery_id": record.get("last_delivery_id") if isinstance(record.get("last_delivery_id"), str) and DELIVERY_ID_RE.fullmatch(record.get("last_delivery_id")) else None,
        "last_action": _closed(record.get("last_action"), ACTIONS),
        "last_result": _closed(record.get("last_result"), DEPLOY_RESULTS),
    }


class RepoLocks:
    def __init__(self) -> None:
        self._guard = threading.Lock()
        self._locks: dict[str, threading.Lock] = {}

    def lock_for(self, repo: str) -> threading.Lock:
        with self._guard:
            lock = self._locks.get(repo)
            if lock is None:
                lock = threading.Lock()
                self._locks[repo] = lock
            return lock


class NullDeployLock:
    """进程内空锁，便于测试或未注入跨进程锁的库调用。"""

    def acquire(self) -> bool:
        return True

    def release(self) -> None:
        return None


class DeployFileLock:
    """基于 fcntl.flock 的跨进程部署互斥锁。"""

    def __init__(self, path=None, timeout=None, *, sleep_interval: float = 0.05, clock=None, sleep=None):
        raw_path = path if path is not None else os.environ.get("AI_HUB_DEPLOY_LOCK", "").strip()
        self.path = Path(raw_path) if raw_path else configured_vault() / "logs/webhook_deploy.lock"
        raw_timeout = timeout if timeout is not None else os.environ.get("AI_HUB_DEPLOY_LOCK_TIMEOUT", "").strip()
        try:
            self.timeout = float(raw_timeout) if raw_timeout not in (None, "") else DEFAULT_DEPLOY_LOCK_TIMEOUT
        except ValueError:
            self.timeout = DEFAULT_DEPLOY_LOCK_TIMEOUT
        if self.timeout < 0:
            self.timeout = 0.0
        self._handle = None
        self._clock = clock or time.monotonic
        self._sleep = sleep or time.sleep
        self._sleep_interval = sleep_interval if sleep_interval > 0 else 0.05

    def acquire(self) -> bool:
        if self._handle is not None:
            return True
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            handle = self.path.open("a", encoding="utf-8")
        except OSError:
            return False
        deadline = self._clock() + self.timeout
        while True:
            try:
                fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                self._handle = handle
                return True
            except OSError:
                remaining = deadline - self._clock()
                if remaining <= 0:
                    try:
                        handle.close()
                    except OSError:
                        pass
                    return False
                self._sleep(min(self._sleep_interval, remaining))

    def release(self) -> None:
        if self._handle is None:
            return
        try:
            fcntl.flock(self._handle.fileno(), fcntl.LOCK_UN)
        except OSError:
            pass
        try:
            self._handle.close()
        except OSError:
            pass
        self._handle = None


def default_run_git(repo_dir: Path, args: list[str]):
    return subprocess.run(
        ["git", "-C", str(repo_dir), *args],
        capture_output=True, text=True, timeout=30, check=False,
    )


def default_is_ancestor(repo_dir: Path, ancestor: str, descendant: str) -> bool | None:
    if not _is_sha(ancestor) or not _is_sha(descendant):
        return None
    try:
        result = default_run_git(repo_dir, ["merge-base", "--is-ancestor", ancestor, descendant])
    except (OSError, subprocess.SubprocessError):
        return None
    if result.returncode == 0:
        return True
    if result.returncode == 1:
        return False
    return None


def default_run_status(repo_dir: Path) -> int:
    script = repo_dir / "scripts" / "collect_status.py"
    if not script.is_file() or script.is_symlink():
        return 1
    try:
        completed = subprocess.run([sys.executable, str(script)], timeout=15, check=False)
    except (OSError, subprocess.SubprocessError):
        return 1
    return 0 if completed.returncode == 0 else 1


def _git_sha(completed) -> str | None:
    if completed is None or getattr(completed, "returncode", 1) != 0:
        return None
    return _is_sha(getattr(completed, "stdout", "") or "")


def _failure(reason: str, *, result: str = "failed", observed: str | None = None) -> dict:
    return {
        "commit_landed": False,
        "deploy_result": result if result in DEPLOY_RESULTS else "failed",
        "deploy_reason": reason if reason in DEPLOY_REASONS else "deploy_failed",
        "deployed_sha": _is_sha(observed),
        "deployed_at": None,
        "running_state": RUNNING_UNKNOWN,
        "acceptance_state": ACCEPTANCE_NOT_ACCEPTED,
    }


def execute_deploy(
    repo_name: str,
    repo_dir: Path,
    target_sha: str,
    *,
    mode: str,
    run_git,
    is_ancestor,
    now: datetime,
) -> dict:
    """Move the worktree to `target_sha` without judging the running service.

    Forward moves use fetch + pull --ff-only and refuse an older target.
    Rollback reuses the same SHA check, but only resets to the caller-supplied
    SHA. Status collection is the caller's next step, after the landed SHA is saved.
    """
    target = _is_sha(target_sha)
    if target is None or mode not in {"forward", "rollback"}:
        return _failure("invalid_target")
    if not repo_dir.joinpath(".git").exists() or repo_dir.joinpath(".git").is_symlink():
        return _failure("repo_not_ready")
    try:
        fetched = run_git(repo_dir, ["fetch", "origin"])
    except (OSError, subprocess.SubprocessError):
        return _failure("fetch_failed")
    if getattr(fetched, "returncode", 1) != 0:
        return _failure("fetch_failed")
    if mode == "rollback":
        return _execute_rollback(repo_dir, target, run_git=run_git, now=now)
    return _execute_forward(repo_dir, target, run_git=run_git, is_ancestor=is_ancestor, now=now)


def _execute_forward(repo_dir, target, *, run_git, is_ancestor, now: datetime) -> dict:
    try:
        remote = _git_sha(run_git(repo_dir, ["rev-parse", "origin/main"]))
        local = _git_sha(run_git(repo_dir, ["rev-parse", "HEAD"]))
    except (OSError, subprocess.SubprocessError):
        return _failure("fetch_failed")
    if remote != target:
        return _failure("remote_sha_mismatch", result="mismatch", observed=local)
    if local == target:
        return _finish_landing(target, now=now, deploy_result="already_landed", deploy_reason="already_landed")
    relation = None
    if local is not None:
        try:
            relation = is_ancestor(repo_dir, target, local)
        except (OSError, subprocess.SubprocessError):
            relation = None
        if relation is True:
            return _failure("older_than_landed", result="rejected_rollback", observed=local)
        if relation is None:
            return _failure("ancestry_unknown", result="held", observed=local)
    try:
        pulled = run_git(repo_dir, ["pull", "--ff-only"])
    except (OSError, subprocess.SubprocessError):
        return _failure("pull_failed", observed=local)
    if getattr(pulled, "returncode", 1) != 0:
        return _failure("pull_failed", observed=local)
    try:
        landed = _git_sha(run_git(repo_dir, ["rev-parse", "HEAD"]))
    except (OSError, subprocess.SubprocessError):
        return _failure("landed_sha_mismatch", result="mismatch", observed=local)
    if landed != target:
        return _failure("landed_sha_mismatch", result="mismatch", observed=landed)
    return _finish_landing(target, now=now, deploy_result="landed", deploy_reason="landed_unverified")


def _execute_rollback(repo_dir, target, *, run_git, now: datetime) -> dict:
    try:
        verified = run_git(repo_dir, ["rev-parse", "--verify", f"{target}^{{commit}}"])
    except (OSError, subprocess.SubprocessError):
        return _failure("target_missing")
    if _git_sha(verified) != target:
        return _failure("target_missing")
    try:
        status = run_git(repo_dir, ["status", "--porcelain"])
    except (OSError, subprocess.SubprocessError):
        return _failure("worktree_unreadable")
    if getattr(status, "returncode", 1) != 0:
        return _failure("worktree_unreadable")
    dirty = porcelain_dirty(getattr(status, "stdout", "") or "")
    if dirty is None:
        return _failure("worktree_unreadable")
    if dirty:
        return _failure("dirty_worktree")
    try:
        local = _git_sha(run_git(repo_dir, ["rev-parse", "HEAD"]))
    except (OSError, subprocess.SubprocessError):
        return _failure("reset_failed")
    if local != target:
        try:
            reset = run_git(repo_dir, ["reset", "--hard", target])
        except (OSError, subprocess.SubprocessError):
            return _failure("reset_failed", observed=local)
        if getattr(reset, "returncode", 1) != 0:
            return _failure("reset_failed", observed=local)
        try:
            local = _git_sha(run_git(repo_dir, ["rev-parse", "HEAD"]))
        except (OSError, subprocess.SubprocessError):
            return _failure("landed_sha_mismatch", result="mismatch")
        if local != target:
            return _failure("landed_sha_mismatch", result="mismatch", observed=local)
    return _finish_landing(target, now=now, deploy_result="landed", deploy_reason="landed_unverified")


def _finish_landing(target, *, now: datetime, deploy_result: str, deploy_reason: str) -> dict:
    when = _timestamp_text(now.astimezone(timezone.utc).isoformat(timespec="seconds"))
    return {
        "commit_landed": True,
        "deploy_result": deploy_result,
        "deploy_reason": deploy_reason,
        "deployed_sha": target,
        "deployed_at": when,
        "running_state": RUNNING_UNKNOWN,
        "acceptance_state": ACCEPTANCE_NOT_ACCEPTED,
    }


def parse_push(payload: object, full_names: dict[str, str]) -> dict:
    document = payload if isinstance(payload, dict) else {}
    repository = document.get("repository") if isinstance(document.get("repository"), dict) else {}
    name = repository.get("name") if isinstance(repository.get("name"), str) else ""
    full_name = repository.get("full_name") if isinstance(repository.get("full_name"), str) else ""
    ref = document.get("ref") if isinstance(document.get("ref"), str) else ""
    target = _is_sha(document.get("after"))
    if name not in full_names or full_name != full_names.get(name):
        return {"disposition": "ignored", "ignore_reason": "repository_identity"}
    if ref != TARGET_REF:
        return {"disposition": "ignored", "ignore_reason": "target_branch"}
    if target is None or target == ZERO_SHA:
        return {"disposition": "ignored", "ignore_reason": "target_sha", "repo": name, "ref": ref}
    return {"disposition": "queued", "repo": name, "ref": ref, "target_sha": target}


def assess_pending(repo_state: object, remote_sha: object) -> dict:
    """A missed notification is a target that is not the landed SHA."""
    document = repo_state if isinstance(repo_state, dict) else {}
    remote = _is_sha(remote_sha)
    landed = _is_sha(document.get("landed_sha"))
    if remote is None:
        return {"pending_deploy": False, "reason": "remote_unknown", "landed_sha": landed, "target_sha": None}
    if landed == remote:
        return {"pending_deploy": False, "reason": "in_sync", "landed_sha": landed, "target_sha": remote}
    return {"pending_deploy": True, "reason": "target_not_landed", "landed_sha": landed, "target_sha": remote}


def _load_rollback_auth(target_sha: str) -> tuple[bool, str, dict | None, Path | None]:
    """Validate a one-shot off-repo rollback authorization without consuming it."""
    path_str = os.environ.get("AI_HUB_ROLLBACK_AUTH_PATH", "").strip()
    if not path_str:
        return False, "no_auth_configured", None, None
    auth_path = Path(path_str)
    try:
        raw = json.loads(auth_path.read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError):
        return False, "auth_unreadable", None, None
    if not isinstance(raw, dict):
        return False, "auth_invalid", None, None
    if raw.get("status") != "pending":
        return False, "auth_not_pending", None, None
    if _is_sha(raw.get("target_sha")) != target_sha:
        return False, "auth_target_mismatch", None, None
    expires_at = raw.get("expires_at")
    now_ts = time.time()
    if isinstance(expires_at, str):
        try:
            expires_at = datetime.fromisoformat(expires_at.replace("Z", "+00:00")).timestamp()
        except ValueError:
            return False, "auth_invalid", None, None
    if isinstance(expires_at, (int, float)) and now_ts > float(expires_at):
        return False, "auth_expired", None, None
    for required in ("source_sha", "reason", "task_id", "operator"):
        if not raw.get(required):
            return False, "auth_invalid", None, None
    return True, "", raw, auth_path


def _mark_rollback_auth_consumed(auth_path: Path, raw: dict) -> tuple[bool, str]:
    payload = dict(raw)
    payload["status"] = "consumed"
    payload["consumed_at"] = datetime.now(timezone.utc).isoformat(timespec="seconds")
    try:
        auth_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    except OSError:
        return False, "auth_consume_failed"
    return True, ""



class DeployService:
    def __init__(
        self,
        store: DeliveryStore,
        *,
        repos: dict[str, Path] | None = None,
        full_names: dict[str, str] | None = None,
        secret_loader=None,
        run_git=None,
        run_status=None,
        is_ancestor=None,
        locks: RepoLocks | None = None,
        log=None,
        clock=None,
        max_body: int = MAX_BODY_BYTES,
        work_ledger=None,
        deploy_lock_factory=None,
    ) -> None:
        self.store = store
        self.repos = dict(repos) if repos is not None else {
            name: configured_vault().parent / name for name in REPO_FULL_NAMES
        }
        self.full_names = dict(full_names or REPO_FULL_NAMES)
        self.secret_loader = secret_loader or load_secret
        self.run_git = run_git or default_run_git
        self.run_status = run_status or default_run_status
        self.is_ancestor = is_ancestor or default_is_ancestor
        self.locks = locks or RepoLocks()
        self.log = log or log_msg
        self.clock = clock or (lambda: datetime.now(timezone.utc))
        self.max_body = max_body
        self.work_ledger = work_ledger
        self.deploy_lock_factory = deploy_lock_factory or NullDeployLock
        self._ledger_seq = 0

    def _now(self) -> datetime:
        moment = self.clock()
        if moment.tzinfo is None:
            return moment.replace(tzinfo=timezone.utc)
        return moment.astimezone(timezone.utc)

    def accept(self, headers, body: bytes) -> tuple[int, dict, dict | None]:
        secret = self.secret_loader() or ""
        if not signature_ok(secret, body, headers.get("X-Hub-Signature-256")):
            self.log("WARN invalid_signature")
            return 401, {"ok": False, "error": "invalid_signature"}, None
        event = headers.get("X-GitHub-Event", "")
        if event == "ping":
            self.log("INFO ping")
            return 200, {"ok": True, "msg": "pong"}, None
        if event != "push":
            safe_event = event if isinstance(event, str) and EVENT_RE.fullmatch(event) else "other"
            return 200, {"ok": True, "ignored_event": safe_event}, None
        try:
            payload = json.loads(body.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            return 400, {"ok": False, "error": "invalid_json"}, None
        delivery_id = headers.get("X-GitHub-Delivery", "")
        if not isinstance(delivery_id, str) or not DELIVERY_ID_RE.fullmatch(delivery_id):
            return 400, {"ok": False, "error": "invalid_delivery"}, None
        parsed = parse_push(payload, self.full_names)
        record = {
            "ok": True,
            "delivery_id": delivery_id,
            "repo": parsed.get("repo"),
            "ref": parsed.get("ref"),
            "target_sha": parsed.get("target_sha"),
            "received_at": self._now().isoformat(timespec="seconds"),
            "disposition": parsed.get("disposition"),
            "ignore_reason": parsed.get("ignore_reason"),
            "release_accepted": False,
        }
        try:
            outcome, stored = self.store.get_or_put(delivery_id, record)
        except DeliveryStateError as exc:
            self.log(f"ERROR delivery {delivery_id} state_corrupt: {exc}")
            self._quarantine(record.get("repo") if isinstance(record.get("repo"), str) else None)
            return 500, {"ok": False, "error": "state_corrupt", "deploy_result": "held"}, None
        if outcome == "persist_failed":
            self.log(f"ERROR delivery {delivery_id} persist_failed")
            return 500, {"ok": False, "error": "persist_failed"}, None
        if outcome == "existing":
            self.log(f"INFO delivery {delivery_id} duplicate")
            self._ledger_duplicate(delivery_id)
            return 200, stored, None
        self.log(f"INFO delivery {delivery_id} {stored.get('disposition') or 'queued'}")
        if stored.get("disposition") == "already_landed":
            return 200, stored, None
        if stored.get("disposition") != "queued" or stored.get("repo") not in self.repos:
            return 200, stored, None
        job = {"repo": stored["repo"], "delivery_id": delivery_id, "target_sha": stored.get("target_sha"), "mode": "forward", "action": "deploy"}
        return 202, stored, job

    def _quarantine(self, repo: str | None) -> None:
        qpath = os.environ.get("AI_HUB_WEBHOOK_QUARANTINE", "").strip()
        if not qpath:
            return
        try:
            marker_path = Path(qpath)
            marker_path.parent.mkdir(parents=True, exist_ok=True)
            marker = {
                "repo": repo,
                "reason": "state_corrupt",
                "at": self._now().isoformat(timespec="seconds"),
            }
            marker_path.write_text(json.dumps(marker, ensure_ascii=False) + "\n", encoding="utf-8")
        except OSError:
            pass

    def run_job(self, job: dict) -> dict:
        repo = job.get("repo")
        if repo not in self.repos:
            return _failure("repo_not_ready")
        return self._run_locked(
            repo,
            job.get("target_sha"),
            mode=job.get("mode") or "forward",
            delivery_id=job.get("delivery_id"),
            action=job.get("action") or "deploy",
        )

    def compensate(self, repo: str, target_sha: str) -> dict:
        """Manual recovery through the same forward deploy path."""
        if repo not in self.repos or not _is_sha(target_sha):
            return {"ok": False, "reason": "invalid_target", "release_accepted": False}
        result = self._run_locked(repo, target_sha, mode="forward", delivery_id=None, action="compensate")
        return {**result, "ok": result.get("commit_landed") is True, "release_accepted": False}

    def rollback(self, repo: str) -> dict:
        """Roll back to the last accepted SHA through the shared deploy checks."""
        if repo not in self.repos:
            return {"ok": False, "reason": "invalid_target", "release_accepted": False}
        with self.locks.lock_for(repo):
            try:
                state = self.store.load()
            except DeliveryStateError as exc:
                self.log(f"ERROR rollback state_corrupt: {exc}")
                self._quarantine(repo)
                return {**_failure("state_corrupt", result="held"), "ok": False, "release_accepted": False}
            current = state["repos"].get(repo) or {}
            target = _is_sha(current.get("last_accepted_sha"))
            if target is None:
                return {"ok": False, "reason": "no_accepted_version", "release_accepted": False}
            ok_auth, auth_reason, auth_raw, auth_path = _load_rollback_auth(target)
            if not ok_auth:
                self.log(f"WARN repo {repo} rollback_unauthorized {auth_reason}")
                return {"ok": False, "reason": auth_reason or "rollback_unauthorized", "release_accepted": False}
            lock = self.deploy_lock_factory()
            if not lock.acquire():
                self.log(f"WARN repo {repo} deploy_locked")
                result = _failure("deploy_locked", result="held")
                return {**result, "ok": False, "release_accepted": False}
            try:
                result = self._deploy_and_record(repo, target, mode="rollback", delivery_id=None, action="rollback")
            except DeliveryStateError as exc:
                self.log(f"ERROR rollback state_corrupt: {exc}")
                self._quarantine(repo)
                return {**_failure("state_corrupt", result="held"), "ok": False, "release_accepted": False}
            finally:
                lock.release()
            if result.get("commit_landed") is True:
                marked, mark_reason = _mark_rollback_auth_consumed(auth_path, auth_raw or {})
                if not marked:
                    self.log(f"WARN repo {repo} rollback_auth_consume_failed {mark_reason}")
                    return {**result, "ok": False, "reason": mark_reason, "release_accepted": False}
            return {**result, "ok": result.get("commit_landed") is True, "release_accepted": False}

    def _run_locked(self, repo: str, target_sha: str, *, mode: str, delivery_id: str | None, action: str) -> dict:
        with self.locks.lock_for(repo):
            lock = self.deploy_lock_factory()
            if not lock.acquire():
                self.log(f"WARN repo {repo} deploy_locked")
                return _failure("deploy_locked", result="held")
            try:
                return self._deploy_and_record(repo, target_sha, mode=mode, delivery_id=delivery_id, action=action)
            except DeliveryStateError as exc:
                self.log(f"ERROR deploy state_corrupt: {exc}")
                self._quarantine(repo)
                return _failure("state_corrupt", result="held")
            finally:
                lock.release()

    def _deploy_and_record(self, repo: str, target_sha: str, *, mode: str, delivery_id: str | None, action: str) -> dict:
        started = self._now()
        try:
            result = execute_deploy(
                repo,
                Path(self.repos[repo]),
                target_sha,
                mode=mode,
                run_git=self.run_git,
                is_ancestor=self.is_ancestor,
                now=self._now(),
            )
        except Exception:
            result = _failure("deploy_failed")
        if result.get("commit_landed") and repo == "ai-hub":
            result = dict(result)
            result["running_state"] = RUNNING_PENDING
            result["acceptance_state"] = ACCEPTANCE_PENDING
            result["deploy_reason"] = "status_collection_failed"
            self._record(repo, delivery_id, result, action=action)
            try:
                code = self.run_status(Path(self.repos[repo]))
            except (OSError, subprocess.SubprocessError):
                code = 1
            if not isinstance(code, int) or isinstance(code, bool) or code != 0:
                code = 1
            if code == 0:
                result["running_state"] = RUNNING_UNKNOWN
                result["acceptance_state"] = ACCEPTANCE_NOT_ACCEPTED
                result["deploy_reason"] = result.get("deploy_result") if result.get("deploy_result") == "already_landed" else "landed_unverified"
                if result["deploy_reason"] not in DEPLOY_REASONS:
                    result["deploy_reason"] = "landed_unverified"
            self._record(repo, delivery_id, result, action=action)
        else:
            self._record(repo, delivery_id, result, action=action)
        self._ledger_deploy(repo, delivery_id, action, target_sha, result, started, self._now())
        self.log(
            f"INFO repo {repo} delivery {delivery_id or '-'} "
            f"result {result.get('deploy_result')} reason {result.get('deploy_reason')}"
        )
        return result

    def _ledger_run_id(self, action: str, delivery_id: str | None) -> str:
        if isinstance(delivery_id, str) and delivery_id:
            return "dlv-" + delivery_id
        self._ledger_seq += 1
        safe_action = action if action in {"deploy", "rollback", "compensate"} else "deploy"
        return f"{safe_action}-{self._ledger_seq}"

    def _ledger_duplicate(self, delivery_id: str) -> None:
        if self.work_ledger is None:
            return
        try:
            self.work_ledger.note_delivery(delivery_id)
        except Exception:
            self.log("WARN ledger_duplicate_skipped")

    def _ledger_deploy(
        self,
        repo: str,
        delivery_id: str | None,
        action: str,
        target_sha: str,
        result: dict,
        started,
        finished,
    ) -> None:
        if self.work_ledger is None:
            return
        try:
            work_ledger.record_deploy_attempt(
                self.work_ledger,
                repo=repo,
                target_sha=target_sha if isinstance(target_sha, str) else None,
                delivery_id=delivery_id,
                run_id=self._ledger_run_id(action, delivery_id),
                action=action,
                deploy_result=result.get("deploy_result") if isinstance(result.get("deploy_result"), str) else None,
                started_at=started,
                finished_at=finished,
            )
        except Exception:
            self.log("WARN ledger_deploy_skipped")

    def record_acceptance(self, repo: str, *, version_id: str, responded_version_id: str, accepted_at: str, ok: bool) -> dict:
        """Bind a live check to the version that responded and to the landed SHA."""
        claimed = _is_sha(version_id)
        responded = _is_sha(responded_version_id)
        when = _timestamp_text(accepted_at)
        saved: dict = {}

        def mutate(state):
            current = dict(state["repos"].get(repo) or {})
            landed = _is_sha(current.get("landed_sha"))
            matches = bool(ok and claimed and responded and claimed == responded == landed and when)
            if not matches:
                current["acceptance_state"] = ACCEPTANCE_NOT_ACCEPTED
                current["acceptance"] = {
                    "ok": False,
                    "version_id": claimed,
                    "responded_version_id": responded,
                    "accepted_at": when,
                }
            else:
                current["acceptance_state"] = "accepted"
                current["acceptance"] = {
                    "ok": True,
                    "version_id": claimed,
                    "responded_version_id": responded,
                    "accepted_at": when,
                }
                current["last_accepted_sha"] = claimed
                current["last_accepted_at"] = when
                current["running_state"] = "match"
            state["repos"][repo] = _public_repo(current)
            saved.update(state["repos"][repo])

        if repo not in self.repos or not self.store.update(mutate):
            return {"ok": False, "reason": "persist_failed", "release_accepted": False}
        accepted = saved.get("acceptance_state") == "accepted" and saved.get("last_accepted_sha") == claimed
        return {"ok": True, "release_accepted": accepted, "repo": saved}

    def _record(self, repo: str, delivery_id: str | None, result: dict, *, action: str) -> None:
        def mutate(state):
            current = dict(state["repos"].get(repo) or {})
            if result.get("commit_landed") and _is_sha(result.get("deployed_sha")):
                landed = _is_sha(result.get("deployed_sha"))
                if current.get("landed_sha") != landed:
                    current["acceptance"] = None
                current["landed_sha"] = landed
                current["landed_at"] = _timestamp_text(result.get("deployed_at"))
                current["target_sha"] = landed
                current["running_state"] = _closed(result.get("running_state"), RUNNING_STATES) or RUNNING_UNKNOWN
                current["acceptance_state"] = _closed(result.get("acceptance_state"), ACCEPTANCE_STATES) or ACCEPTANCE_NOT_ACCEPTED
            current["last_action"] = action if action in ACTIONS else "deploy"
            current["last_result"] = _closed(result.get("deploy_result"), DEPLOY_RESULTS)
            if isinstance(delivery_id, str) and DELIVERY_ID_RE.fullmatch(delivery_id):
                current["last_delivery_id"] = delivery_id
                existing = dict(state["deliveries"].get(delivery_id) or {})
                existing.update({
                    "delivery_id": delivery_id,
                    "disposition": "closed",
                    "deploy_result": result.get("deploy_result"),
                    "deploy_reason": result.get("deploy_reason"),
                    "deployed_sha": result.get("deployed_sha") if result.get("commit_landed") else existing.get("deployed_sha"),
                    "deployed_at": result.get("deployed_at") if result.get("commit_landed") else existing.get("deployed_at"),
                    "running_state": result.get("running_state"),
                    "acceptance_state": result.get("acceptance_state"),
                })
                state["deliveries"][delivery_id] = public_delivery(existing)
            state["repos"][repo] = _public_repo(current)

        self.store.update(mutate)


class Handler(BaseHTTPRequestHandler):
    def _reply(self, code: int, body: dict) -> None:
        raw = json.dumps(body, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def do_POST(self) -> None:
        if self.path.rstrip("/") not in ("/ai-hub/webhook", "/webhook"):
            self._reply(404, {"ok": False, "error": "not_found"})
            return
        status, error, body = limited_body(self.headers, self.rfile, getattr(self.server, "max_body", MAX_BODY_BYTES))
        if status is not None:
            self._reply(status, error or {"ok": False, "error": "invalid_body_size"})
            return
        service = self.server.service
        code, payload, job = service.accept(self.headers, body)
        self._reply(code, payload)
        try:
            self.wfile.flush()
        except OSError:
            return
        if job:
            service.run_job(job)

    def log_message(self, *args) -> None:
        return


PUBLIC_RESULT_KEYS = (
    "ok", "reason", "commit_landed", "deploy_result", "deploy_reason",
    "deployed_sha", "deployed_at", "running_state", "acceptance_state", "release_accepted",
)


def build_service() -> DeployService:
    configured = os.environ.get("AI_HUB_DEPLOY_STATE", "").strip()
    ledger = None
    try:
        ledger = work_ledger.open_configured()
    except (work_ledger.LedgerError, OSError):
        ledger = None
    return DeployService(
        DeliveryStore(Path(configured) if configured else configured_vault() / "logs/webhook_delivery_state.json"),
        work_ledger=ledger,
        deploy_lock_factory=DeployFileLock,
    )


def run_maintenance(argv: list[str], service: DeployService) -> int | None:
    """`rollback <repo>` and `compensate <repo> <sha>` reuse the deploy path.

    Returns None when argv asks for the listener instead of a one-shot action.
    """
    action = argv[1] if len(argv) > 1 else ""
    if action not in {"rollback", "compensate"}:
        return None
    repo = argv[2] if len(argv) > 2 else ""
    if repo not in REPO_FULL_NAMES:
        print(json.dumps({"ok": False, "reason": "invalid_target", "release_accepted": False}, ensure_ascii=False))
        return 2
    if action == "rollback":
        if len(argv) != 3:
            print(json.dumps({"ok": False, "reason": "invalid_target", "release_accepted": False}, ensure_ascii=False))
            return 2
        result = service.rollback(repo)
    else:
        target = argv[3] if len(argv) > 3 else ""
        if len(argv) != 4 or not _is_sha(target):
            print(json.dumps({"ok": False, "reason": "invalid_target", "release_accepted": False}, ensure_ascii=False))
            return 2
        result = service.compensate(repo, target)
    public = {key: result.get(key) for key in PUBLIC_RESULT_KEYS if key in result or key in {"ok", "release_accepted"}}
    print(json.dumps(public, ensure_ascii=False))
    return 0 if result.get("commit_landed") else 1


def main(argv: list[str] | None = None) -> int:
    args = list(sys.argv if argv is None else argv)
    service = build_service()
    code = run_maintenance(args, service)
    if code is not None:
        return code
    try:
        server = HTTPServer((BIND_ADDRESS, BIND_PORT), Handler)
    except OSError as exc:
        log_msg(f"ERROR webhook_deploy bind_failed address=127.0.0.1:8765 error={exc.strerror or exc}")
        return 3
    server.service = service
    server.max_body = MAX_BODY_BYTES
    log_msg("INFO webhook_deploy listening on 127.0.0.1:8765")
    server.serve_forever()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
