#!/usr/bin/env python3
"""Pull a public handoff directory into the Vault inbox.

The script uses the Python standard library only. It does not call a model,
read secrets, or write production output files. Accepted items land in
``pending/`` under the inbox root; failures land in ``rejected/``.
"""

import argparse
from contextlib import contextmanager
from datetime import datetime, timezone
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys
from urllib.parse import urlsplit

MAX_FILE_BYTES = 64 * 1024
MAX_SCAN_BYTES = 64 * 1024 * 1024
SCHEMA = "muse_inbox_v1"
REJECTION_SCHEMA = "muse_inbox_rejection_v1"
RESULT_SCHEMA = "muse_inbox_pull_result_v1"
REPO_ROOT = Path(__file__).resolve().parents[2]
TASK_ID_RE = re.compile(r"^[A-Za-z0-9._-]{1,64}$")
VERSION_RE = re.compile(r"^[A-Za-z0-9._-]{1,32}$")
NAME_RE = re.compile(r"[A-Za-z0-9_.-]+")
ALLOWED_FIELDS = frozenset({"schema", "task_id", "version", "result_text", "sources"})
REQUIRED_FIELDS = ("schema", "task_id", "version", "result_text")
ENV_MARKERS = ("TOKEN", "SECRET", "PASSWORD", "CREDENTIAL", "KEY")
DROPPED_ENV = {"SSH_AUTH_SOCK", "GIT_ASKPASS"}


class InboxError(Exception):
    def __init__(self, code):
        super().__init__(code)
        self.code = code


def valid_repo_url(value):
    if not isinstance(value, str) or not value or any(char.isspace() for char in value):
        return False
    parts = urlsplit(value)
    if (parts.scheme != "https" or parts.username or parts.password
            or parts.query or parts.fragment or "@" in parts.netloc):
        return False
    if parts.hostname != "github.com" or parts.port not in (None, 443):
        return False
    segments = [segment for segment in parts.path.split("/") if segment]
    if len(segments) != 2:
        return False
    owner, repo = segments
    if repo.endswith(".git"):
        repo = repo[:-4]
    if not repo or owner in {".", ".."} or repo in {".", ".."}:
        return False
    return NAME_RE.fullmatch(owner) is not None and NAME_RE.fullmatch(repo) is not None


def normalize_repo_url(value):
    text = value.strip().rstrip("/")
    if text.endswith(".git"):
        text = text[:-4]
    return text


def public_git_env():
    """Environment for a public fetch. Credential-bearing variables are omitted."""
    env = {}
    for key, value in os.environ.items():
        upper = key.upper()
        if key in DROPPED_ENV or any(marker in upper for marker in ENV_MARKERS):
            continue
        env[key] = value
    env["GIT_TERMINAL_PROMPT"] = "0"
    env["GIT_CONFIG_NOSYSTEM"] = "1"
    env["GIT_CONFIG_GLOBAL"] = "/dev/null"
    env["GIT_CONFIG_SYSTEM"] = "/dev/null"
    env["GCM_INTERACTIVE"] = "Never"
    return env


def path_is_forbidden(path):
    try:
        if path.is_symlink():
            return True
        resolved = path.expanduser().resolve()
    except OSError:
        return True
    if resolved == REPO_ROOT or REPO_ROOT in resolved.parents:
        return True
    if "outputs" in resolved.parts:
        return True
    return resolved.name in {"AGENTS.md", "sector_cards.json"}


def paths_overlap(left, right):
    try:
        resolved_left = left.expanduser().resolve()
        resolved_right = right.expanduser().resolve()
    except OSError:
        return True
    return (resolved_left == resolved_right or resolved_left in resolved_right.parents
            or resolved_right in resolved_left.parents)


def sha256_text(data):
    return hashlib.sha256(data).hexdigest()


def canonicalize(payload):
    return json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8") + b"\n"


def valid_https_url(value):
    if not isinstance(value, str) or not 12 <= len(value) <= 300:
        return False
    if any(ord(char) < 32 or char.isspace() for char in value):
        return False
    parts = urlsplit(value)
    if parts.scheme != "https" or parts.username or parts.password or "@" in parts.netloc:
        return False
    hostname = parts.hostname or ""
    if not hostname or ".." in hostname or hostname.startswith(".") or hostname.endswith("."):
        return False
    return all(NAME_RE.fullmatch(label) for label in hostname.split("."))


def normalize_sources(value):
    if not isinstance(value, list) or len(value) > 16:
        return None
    sources = []
    for item in value:
        if not isinstance(item, dict) or set(item) != {"title", "url"}:
            return None
        title = item["title"]
        url = item["url"]
        if not isinstance(title, str) or not 1 <= len(title) <= 120 or title.strip() != title:
            return None
        if any(ord(char) < 32 for char in title) or not valid_https_url(url):
            return None
        sources.append({"title": title, "url": url})
    return sources


def validate_payload(payload):
    if not isinstance(payload, dict):
        return "invalid_json", None
    if set(payload) - ALLOWED_FIELDS:
        return "unknown_field", None
    for name in REQUIRED_FIELDS:
        if name not in payload:
            return "missing_field", None
    if payload["schema"] != SCHEMA:
        return "invalid_schema", None
    task_id = payload["task_id"]
    if not isinstance(task_id, str) or TASK_ID_RE.fullmatch(task_id) is None:
        return "invalid_task_id", None
    version = payload["version"]
    version_ok = (
        (isinstance(version, int) and not isinstance(version, bool) and 0 <= version <= 9999)
        or (isinstance(version, str) and VERSION_RE.fullmatch(version) is not None)
    )
    if not version_ok:
        return "invalid_version", None
    text = payload["result_text"]
    if not isinstance(text, str) or text.strip() == "" or "\x00" in text:
        return "invalid_result_text", None
    if len(text.encode("utf-8")) > MAX_FILE_BYTES:
        return "invalid_result_text", None
    normalized = {
        "schema": SCHEMA,
        "task_id": task_id,
        "version": version,
        "result_text": text,
    }
    if "sources" in payload:
        sources = normalize_sources(payload["sources"])
        if sources is None:
            return "invalid_sources", None
        normalized["sources"] = sources
    return "", normalized


def optional_task_id(payload):
    if not isinstance(payload, dict):
        return ""
    task_id = payload.get("task_id")
    if isinstance(task_id, str) and TASK_ID_RE.fullmatch(task_id):
        return task_id
    return ""


def read_file(path):
    """Read at most one byte past the per-file cap so oversized input is not stored."""
    with path.open("rb") as stream:
        return stream.read(MAX_FILE_BYTES + 1)


def sample_sha256(path, size):
    hasher = hashlib.sha256()
    hasher.update(str(size).encode("ascii"))
    hasher.update(b"\0")
    remaining = min(size, MAX_FILE_BYTES)
    with path.open("rb") as stream:
        while remaining > 0:
            chunk = stream.read(min(remaining, 8192))
            if not chunk:
                break
            hasher.update(chunk)
            remaining -= len(chunk)
    return hasher.hexdigest()


def rejection_record(reason, task_id, digest, size, safe_copy=None):
    record = {
        "schema": REJECTION_SCHEMA,
        "reason": reason,
        "task_id": task_id or None,
        "sha256": digest,
        "byte_length": size,
    }
    if safe_copy is not None:
        record["safe_copy"] = safe_copy
    return json.dumps(record, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8") + b"\n"


def load_json_file(path):
    try:
        if path.is_symlink() or not path.is_file() or path.stat().st_size > MAX_FILE_BYTES * 8:
            return None
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError):
        return None


def rejection_key(record):
    task_id = record.get("task_id") if isinstance(record.get("task_id"), str) else ""
    digest = record.get("sha256") if isinstance(record.get("sha256"), str) else ""
    length = record.get("byte_length") if isinstance(record.get("byte_length"), int) else -1
    reason = record.get("reason") if isinstance(record.get("reason"), str) else ""
    return (reason, task_id, digest, length)


def load_indexes(inbox):
    pending = {}
    rejected = set()
    pending_dir = inbox / "pending"
    rejected_dir = inbox / "rejected"
    if pending_dir.is_dir() and not pending_dir.is_symlink():
        for path in pending_dir.iterdir():
            payload = load_json_file(path)
            if not isinstance(payload, dict) or payload.get("schema") != SCHEMA:
                continue
            task_id = payload.get("task_id")
            if isinstance(task_id, str):
                pending.setdefault(task_id, set()).add(sha256_text(canonicalize(payload)))
    if rejected_dir.is_dir() and not rejected_dir.is_symlink():
        for path in rejected_dir.iterdir():
            payload = load_json_file(path)
            if isinstance(payload, dict) and payload.get("schema") == REJECTION_SCHEMA:
                rejected.add(rejection_key(payload))
    return pending, rejected


def candidates(handoff):
    root = handoff.resolve()
    found = []
    for entry in sorted(root.iterdir(), key=lambda item: item.name):
        if entry.name.startswith("."):
            continue
        try:
            if entry.is_symlink() or not entry.is_file():
                if entry.is_symlink():
                    found.append((None, "path_rejected", 0))
                continue
            resolved = entry.resolve()
            size = entry.stat().st_size
        except OSError:
            found.append((None, "path_rejected", 0))
            continue
        if not resolved.is_relative_to(root):
            found.append((None, "path_rejected", 0))
            continue
        found.append((entry, "", size))
    return found


def decide(entry, declared_size, pending, rejected, read_total):
    """Return action, reason, payload bytes, identity key, and bytes charged to the budget."""
    if entry is None:
        key = ("path_rejected", "", "", 0)
        if key in rejected:
            return "ignore", "", b"", key, 0
        body = rejection_record("path_rejected", "", "", 0)
        return "reject", "path_rejected", body, key, 0

    sample_charge = min(declared_size, MAX_FILE_BYTES)
    charge = declared_size if declared_size <= MAX_FILE_BYTES else sample_charge
    if read_total + charge > MAX_SCAN_BYTES:
        digest = ""
        key = ("scan_budget_exceeded", "", digest, declared_size)
        if key in rejected:
            return "ignore", "", b"", key, 0
        body = rejection_record("scan_budget_exceeded", "", digest, declared_size)
        return "reject", "scan_budget_exceeded", body, key, 0

    if declared_size > MAX_FILE_BYTES:
        digest = sample_sha256(entry, declared_size)
        key = ("file_too_large", "", digest, declared_size)
        if key in rejected:
            return "ignore", "", b"", key, sample_charge
        body = rejection_record("file_too_large", "", digest, declared_size)
        return "reject", "file_too_large", body, key, sample_charge

    raw = read_file(entry)
    charged = len(raw)
    if len(raw) > MAX_FILE_BYTES:
        digest = sha256_text(raw[:MAX_FILE_BYTES])
        key = ("file_too_large", "", digest, len(raw))
        if key in rejected:
            return "ignore", "", b"", key, charged
        body = rejection_record("file_too_large", "", digest, len(raw))
        return "reject", "file_too_large", body, key, charged

    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        digest = sha256_text(raw)
        key = ("invalid_encoding", "", digest, len(raw))
        if key in rejected:
            return "ignore", "", b"", key, charged
        body = rejection_record("invalid_encoding", "", digest, len(raw))
        return "reject", "invalid_encoding", body, key, charged
    if "\x00" in text:
        digest = sha256_text(raw)
        key = ("invalid_encoding", "", digest, len(raw))
        if key in rejected:
            return "ignore", "", b"", key, charged
        body = rejection_record("invalid_encoding", "", digest, len(raw))
        return "reject", "invalid_encoding", body, key, charged

    try:
        payload = json.loads(text)
    except json.JSONDecodeError:
        payload = None
    if payload is None:
        digest = sha256_text(raw)
        key = ("invalid_json", optional_task_id(None), digest, len(raw))
        if key in rejected:
            return "ignore", "", b"", key, charged
        body = rejection_record("invalid_json", "", digest, len(raw), safe_copy=text)
        return "reject", "invalid_json", body, key, charged

    reason, normalized = validate_payload(payload)
    if reason:
        digest = sha256_text(raw)
        task_id = optional_task_id(payload)
        key = (reason, task_id, digest, len(raw))
        if key in rejected:
            return "ignore", "", b"", key, charged
        body = rejection_record(reason, task_id, digest, len(raw), safe_copy=text)
        return "reject", reason, body, key, charged

    canonical = canonicalize(normalized)
    digest = sha256_text(canonical)
    task_id = normalized["task_id"]
    known = pending.get(task_id, set())
    if digest in known:
        return "ignore", "", b"", ("accept", task_id, digest, len(canonical)), charged
    if task_id in pending:
        key = ("task_id_conflict", task_id, digest, len(canonical))
        if key in rejected:
            return "ignore", "", b"", key, charged
        body = rejection_record("task_id_conflict", task_id, digest, len(canonical), safe_copy=text)
        return "reject", "task_id_conflict", body, key, charged
    return "accept", task_id, canonical, ("accept", task_id, digest, len(canonical)), charged


def allocate_name(inbox, moment, data):
    stamp = moment.strftime("%Y%m%dT%H%M%SZ")
    prefix = f"{stamp}_{sha256_text(data)[:12]}"
    roots = [inbox / name for name in ("staging", "pending", "rejected")]
    for number in range(1, 100):
        suffix = "" if number == 1 else f"-{number}"
        candidate = f"{prefix}{suffix}.json"
        if not any((root / candidate).exists() for root in roots):
            return candidate
    raise InboxError("name_exhausted")


def stage_then_move(inbox, folder, name, data):
    staging = inbox / "staging"
    dest_dir = inbox / folder
    for directory in (staging, dest_dir):
        directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        os.chmod(directory, 0o700)
    temporary = staging / f".{name}.part"
    try:
        os.unlink(temporary)
    except FileNotFoundError:
        pass
    fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    try:
        os.write(fd, data)
        os.fsync(fd)
    finally:
        os.close(fd)
    os.chmod(temporary, 0o600)
    destination = dest_dir / name
    os.replace(temporary, destination)
    os.chmod(destination, 0o600)
    return destination


@contextmanager
def exclusive_lock(root, create):
    if not create and (root.is_symlink() or not root.is_dir()):
        yield
        return
    if create:
        if root.is_symlink():
            raise InboxError("destination_rejected")
        root.mkdir(mode=0o700, parents=True, exist_ok=True)
        os.chmod(root, 0o700)
    fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        os.close(fd)
        raise InboxError("lock_busy") from None
    try:
        yield
    finally:
        fcntl.flock(fd, fcntl.LOCK_UN)
        os.close(fd)


def git_command(*args):
    return [
        "git", "-c", "core.hooksPath=/dev/null", "-c", "credential.helper=",
        "-c", "advice.detachedHead=false", *args,
    ]


def run_git(args, env):
    try:
        completed = subprocess.run(
            args, env=env, stdin=subprocess.DEVNULL, capture_output=True, timeout=60, check=False,
        )
    except (OSError, subprocess.SubprocessError):
        raise InboxError("git_failed") from None
    if completed.returncode != 0:
        raise InboxError("git_failed")
    return completed.stdout.decode("utf-8", "replace").strip()


def sync_handoff(repo_url, cache_dir):
    if not valid_repo_url(repo_url):
        raise InboxError("invalid_repo")
    if cache_dir.is_symlink():
        raise InboxError("destination_rejected")
    cache_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    os.chmod(cache_dir, 0o700)
    checkout = cache_dir / "checkout"
    if checkout.is_symlink():
        raise InboxError("cache_invalid")
    env = public_git_env()
    if not checkout.exists():
        run_git(git_command("clone", "--depth", "1", "--no-tags", "--", repo_url, os.fspath(checkout)), env)
    elif not (checkout / ".git").is_dir() or (checkout / ".git").is_symlink():
        raise InboxError("cache_invalid")
    else:
        current = run_git(git_command("-C", os.fspath(checkout), "remote", "get-url", "origin"), env)
        if normalize_repo_url(current) != normalize_repo_url(repo_url):
            raise InboxError("cache_remote_mismatch")
        run_git(git_command("-C", os.fspath(checkout), "fetch", "--depth", "1", "--no-tags", "origin"), env)
        run_git(git_command("-C", os.fspath(checkout), "checkout", "--detach", "--force", "FETCH_HEAD"), env)
    handoff = checkout / "handoff"
    if handoff.is_symlink() or not handoff.is_dir():
        raise InboxError("handoff_missing")
    resolved = handoff.resolve()
    if not resolved.is_relative_to(checkout.resolve()):
        raise InboxError("handoff_missing")
    return resolved


def resolve_source(source_dir):
    if source_dir.is_symlink() or not source_dir.is_dir():
        raise InboxError("source_missing")
    nested = source_dir / "handoff"
    if nested.is_dir() and not nested.is_symlink():
        resolved = nested.resolve()
        if resolved.is_relative_to(source_dir.resolve()):
            return resolved
    return source_dir.resolve()


def append_log(inbox, line):
    path = inbox / "pull.log"
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
    try:
        os.write(fd, (line + "\n").encode("utf-8"))
    finally:
        os.close(fd)
    os.chmod(path, 0o600)


def emit(dry_run, accepted, ignored, rejected, reasons, error=None):
    payload = {
        "schema": RESULT_SCHEMA,
        "dry_run": dry_run,
        "accepted": accepted,
        "ignored": ignored,
        "rejected": rejected,
        "reasons": reasons,
    }
    if error:
        payload["error"] = error
    print(json.dumps(payload, ensure_ascii=False, sort_keys=True))


def log_failure(inbox, dry_run, code):
    if dry_run or inbox is None or code in {"destination_rejected", "paths_overlap", "invalid_repo", "source_required"}:
        return
    try:
        if inbox.is_symlink() or not inbox.is_dir() or path_is_forbidden(inbox):
            return
        stamp = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        append_log(inbox, f"{stamp} error={code}")
    except OSError:
        return


def process(handoff, inbox, dry_run, now):
    pending, rejected = load_indexes(inbox) if inbox.exists() and not inbox.is_symlink() else ({}, set())
    accepted = ignored = rejected_count = 0
    reasons = {}
    read_total = 0
    for entry, forced_reason, declared_size in candidates(handoff):
        if forced_reason:
            action, reason, body, key, charged = decide(None, 0, pending, rejected, read_total)
        else:
            action, reason, body, key, charged = decide(entry, declared_size, pending, rejected, read_total)
        read_total += charged
        if action == "ignore":
            ignored += 1
            continue
        if action == "accept":
            task_id = reason
            digest = key[2]
            if not dry_run:
                name = allocate_name(inbox, now, body)
                stage_then_move(inbox, "pending", name, body)
            pending.setdefault(task_id, set()).add(digest)
            accepted += 1
            continue
        if not dry_run:
            name = allocate_name(inbox, now, body)
            stage_then_move(inbox, "rejected", name, body)
        rejected.add(key)
        rejected_count += 1
        reasons[reason] = reasons.get(reason, 0) + 1
    return accepted, ignored, rejected_count, reasons


def handoff_directory(args, inbox):
    if args.source_dir is not None:
        return resolve_source(args.source_dir.expanduser())
    cache_dir = (args.cache_dir or (inbox / ".cache")).expanduser()
    if path_is_forbidden(cache_dir):
        raise InboxError("destination_rejected")
    if args.dry_run:
        checkout = cache_dir / "checkout" / "handoff"
        if checkout.is_dir() and not checkout.is_symlink():
            return checkout.resolve()
        raise InboxError("dry_run_needs_local_source")
    return sync_handoff(args.repo, cache_dir)


def main(argv=None):
    parser = argparse.ArgumentParser(description="把公开交接目录校验后放入 Vault 收件箱，不调用模型。")
    parser.add_argument("--inbox-root", type=Path)
    parser.add_argument("--cache-dir", type=Path)
    parser.add_argument("--source-dir", type=Path, help="离线读取这个目录，有 handoff/ 子目录时只读该子目录")
    parser.add_argument("--repo", default="", help="公开 GitHub 仓库的 https 地址，不含凭据")
    parser.add_argument("--dry-run", action="store_true", help="只校验并打印计数，不写收件箱")
    args = parser.parse_args(argv)
    if args.inbox_root is None:
        vault = os.environ.get("JARVIS_VAULT_DIR", "").strip()
        if not vault:
            parser.error("JARVIS_VAULT_DIR 未配置或为空，请设置 export JARVIS_VAULT_DIR=<VAULT_DIR>")
        args.inbox_root = Path(vault) / "inbox/muse"
    dry_run = args.dry_run
    inbox = None
    try:
        if args.source_dir is None and not args.repo:
            raise InboxError("source_required")
        if args.source_dir is None and not valid_repo_url(args.repo):
            raise InboxError("invalid_repo")
        inbox = args.inbox_root.expanduser()
        if path_is_forbidden(inbox):
            raise InboxError("destination_rejected")
        if args.cache_dir is not None and path_is_forbidden(args.cache_dir.expanduser()):
            raise InboxError("destination_rejected")
        if args.source_dir is not None and paths_overlap(inbox, args.source_dir.expanduser()):
            raise InboxError("paths_overlap")
        now = datetime.now(timezone.utc)
        with exclusive_lock(inbox, create=not dry_run):
            handoff = handoff_directory(args, inbox)
            if paths_overlap(inbox, handoff):
                raise InboxError("paths_overlap")
            accepted, ignored, rejected_count, reasons = process(handoff, inbox, dry_run, now)
        emit(dry_run, accepted, ignored, rejected_count, reasons)
        if not dry_run:
            stamp = now.strftime("%Y-%m-%dT%H:%M:%SZ")
            reason_text = ",".join(f"{name}:{count}" for name, count in sorted(reasons.items()))
            append_log(
                inbox,
                f"{stamp} accepted={accepted} ignored={ignored} rejected={rejected_count} reasons={reason_text}",
            )
        return 0
    except InboxError as error:
        emit(dry_run, 0, 0, 0, {}, error.code)
        log_failure(inbox, dry_run, error.code)
        return 1
    except Exception:
        emit(dry_run, 0, 0, 0, {}, "failed")
        return 1


if __name__ == "__main__":
    sys.exit(main())
