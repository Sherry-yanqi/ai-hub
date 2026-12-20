#!/usr/bin/env python3
"""Cross-source review queue with a hard cap, timeout rejection, and a retry spool.

Items from collectors such as Muse and TrendRadar stay in the Vault inbox until
a person approves or rejects them. Timing out or filling the queue never copies
an item into the production dashboard. The script uses the Python standard
library only and does not read secrets or call a model.
"""

import argparse
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import sys
import threading
import unicodedata
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

MAX_PENDING = 50
MAX_SPOOL = 50
DEFAULT_TIMEOUT_HOURS = 24
ALERT_HOURS = 12
DEFAULT_MAX_ATTEMPTS = 5
MAX_TIMEOUT_HOURS = 24 * 366
MAX_ATTEMPTS_LIMIT = 20
MAX_RECORD_BYTES = 64 * 1024
MAX_BODY_BYTES = 8 * 1024
MAX_TITLE_CHARS = 300
MAX_URL_CHARS = 1000
ITEM_SCHEMA = "review_item_v1"
SPOOL_SCHEMA = "review_spool_v1"
ACTION_SCHEMA = "review_action_v1"
EXPIRE_SCHEMA = "review_expire_v1"
HEALTH_SCHEMA = "review_health_v1"
RETRY_SCHEMA = "review_retry_v1"
REPO_ROOT = Path(__file__).resolve().parents[2]
ITEM_ID_RE = re.compile(r"^rv_[0-9a-f]{16}$")
SPOOL_ID_RE = re.compile(r"^sp_[0-9a-f]{16}$")
NAME_RE = re.compile(r"^(?:rv|sp)_[0-9a-f]{16}\.json$")
SOURCE_RE = re.compile(r"^[a-z][a-z0-9_-]{0,31}$")
EXTERNAL_ID_RE = re.compile(r"^[A-Za-z0-9._-]{1,64}$")
REVIEWER_RE = re.compile(r"^[\w.-]{1,64}$")
LABEL_RE = re.compile(r"^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?$")
FOLDERS = ("pending", "approved", "rejected")
FOLDER_STATUS = {"pending": "pending", "approved": "approved", "rejected": "rejected"}
TRACKING_KEYS = frozenset({
    "fbclid", "gclid", "gclsrc", "dclid", "gbraid", "wbraid", "msclkid", "twclid",
    "ttclid", "igshid", "igsh", "mc_cid", "mc_eid", "mkt_tok", "yclid", "_ga", "_gl",
    "spm", "scm", "si", "feature", "fb_action_ids", "fb_action_types", "fb_source",
    "oly_anon_id", "oly_enc_id", "vero_id", "vero_conv", "ncid", "cmpid", "ref_src",
})
_LOCK_STATE = threading.local()


class ReviewError(Exception):
    def __init__(self, code):
        super().__init__(code)
        self.code = code


def parse_time(value):
    if isinstance(value, datetime):
        moment = value
    elif isinstance(value, str):
        text = value.strip()
        if text.endswith("Z"):
            text = text[:-1] + "+00:00"
        try:
            moment = datetime.fromisoformat(text)
        except ValueError:
            raise ReviewError("invalid_time") from None
    else:
        raise ReviewError("invalid_time")
    if moment.tzinfo is None:
        raise ReviewError("invalid_time")
    return moment.astimezone(timezone.utc).replace(microsecond=0)


def format_time(value):
    return parse_time(value).strftime("%Y-%m-%dT%H:%M:%SZ")


def check_limit(value, upper, code):
    if isinstance(value, bool) or not isinstance(value, int) or not 1 <= value <= upper:
        raise ReviewError(code)
    return value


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


def canonicalize(payload):
    return json.dumps(
        payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"),
    ).encode("utf-8") + b"\n"


def is_tracking(key):
    lowered = key.lower()
    return lowered.startswith("utm_") or lowered in TRACKING_KEYS


def normalize_url(value):
    """Canonical https/http URL without credentials, fragments, trackers, or a trailing slash."""
    if not isinstance(value, str):
        return None
    text = value.strip()
    if not 12 <= len(text) <= MAX_URL_CHARS:
        return None
    if any(ord(char) < 32 or char.isspace() for char in text):
        return None
    parts = urlsplit(text)
    if parts.scheme not in {"http", "https"}:
        return None
    if parts.username or parts.password or "@" in parts.netloc:
        return None
    host = parts.hostname
    if not host or ":" in host or ".." in host or host.startswith(".") or host.endswith("."):
        return None
    try:
        host_idna = host.encode("idna").decode("ascii")
        port = parts.port
    except (UnicodeError, ValueError):
        return None
    labels = host_idna.split(".")
    if not labels or any(LABEL_RE.fullmatch(label) is None for label in labels):
        return None
    default_port = 443 if parts.scheme == "https" else 80
    netloc = host_idna if port in (None, default_port) else f"{host_idna}:{port}"
    path = parts.path or ""
    if path == "/":
        path = ""
    elif path.endswith("/"):
        path = path.rstrip("/")
    try:
        pairs = parse_qsl(parts.query, keep_blank_values=True)
    except ValueError:
        return None
    kept = [(key, item) for key, item in pairs if key and not is_tracking(key)]
    kept.sort()
    query = urlencode(kept, doseq=True)
    return urlunsplit((parts.scheme, netloc, path, query, ""))


def fingerprint_title(title):
    text = unicodedata.normalize("NFKC", title).casefold()
    chars = []
    for char in text:
        if char.isalnum() or char.isspace():
            chars.append(char)
        else:
            chars.append(" ")
    return " ".join("".join(chars).split())


def digest_id(prefix, url_key, title_key):
    material = f"{url_key}\n{title_key}".encode("utf-8")
    return prefix + hashlib.sha256(material).hexdigest()[:16]


def prepare_item(payload, now):
    if not isinstance(payload, dict):
        return None, "invalid_item"
    if set(payload) - {"source", "title", "url", "body", "external_id"}:
        return None, "unknown_field"
    for name in ("source", "title", "url"):
        if name not in payload:
            return None, "missing_field"
    source = payload["source"]
    if not isinstance(source, str) or SOURCE_RE.fullmatch(source) is None:
        return None, "invalid_source"
    title = payload["title"]
    if not isinstance(title, str):
        return None, "invalid_title"
    title = title.strip()
    if not 1 <= len(title) <= MAX_TITLE_CHARS or any(ord(char) < 32 for char in title):
        return None, "invalid_title"
    title_key = fingerprint_title(title)
    if not title_key:
        return None, "invalid_title"
    url_key = normalize_url(payload["url"])
    if url_key is None:
        return None, "invalid_url"
    body = payload.get("body", "")
    if not isinstance(body, str) or any(ord(char) < 32 and char not in "\t\n\r" for char in body):
        return None, "invalid_body"
    if len(body.encode("utf-8")) > MAX_BODY_BYTES:
        return None, "invalid_body"
    external_id = payload.get("external_id", "")
    if not isinstance(external_id, str) or (external_id and EXTERNAL_ID_RE.fullmatch(external_id) is None):
        return None, "invalid_external_id"
    record = {
        "schema": ITEM_SCHEMA,
        "item_id": digest_id("rv_", url_key, title_key),
        "source": source,
        "title": title,
        "url": payload["url"].strip(),
        "url_key": url_key,
        "title_key": title_key,
        "body": body,
        "external_id": external_id,
        "enqueued_at": format_time(now),
        "status": "pending",
        "dashboard_released": False,
    }
    if len(canonicalize(record)) > MAX_RECORD_BYTES:
        return None, "invalid_body"
    return record, ""


def check_reviewer(reviewer):
    if not isinstance(reviewer, str) or REVIEWER_RE.fullmatch(reviewer) is None:
        return "invalid_reviewer"
    return ""


def action(status, reason, item_id=None, matched=None, spool_id=None, attempts=None):
    return {
        "schema": ACTION_SCHEMA,
        "status": status,
        "reason": reason,
        "item_id": item_id,
        "matched_item_id": None if matched is None else matched["item_id"],
        "matched_status": None if matched is None else matched["status"],
        "dashboard_released": False,
        "spool_id": spool_id,
        "attempts": attempts,
    }


def empty_health():
    return {
        "schema": HEALTH_SCHEMA,
        "pending_count": 0,
        "max_dwell_hours": None,
        "alert_over_12h": False,
        "digested_24h": 0,
        "timeout_rejected_24h": 0,
    }


def atomic_write(root, folder, name, data):
    if folder not in {"staging", "pending", "approved", "rejected", "spool"}:
        raise ReviewError("destination_rejected")
    if NAME_RE.fullmatch(name) is None:
        raise ReviewError("invalid_item")
    if len(data) > MAX_RECORD_BYTES:
        raise ReviewError("invalid_body")
    staging = root / "staging"
    dest_dir = root / folder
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
        view = memoryview(data)
        while view:
            written = os.write(fd, view)
            if written <= 0:
                raise OSError("short write")
            view = view[written:]
        os.fsync(fd)
    except Exception:
        os.close(fd)
        try:
            os.unlink(temporary)
        except FileNotFoundError:
            pass
        raise
    os.close(fd)
    os.chmod(temporary, 0o600)
    destination = dest_dir / name
    try:
        os.replace(temporary, destination)
    except Exception:
        try:
            os.unlink(temporary)
        except FileNotFoundError:
            pass
        raise
    os.chmod(destination, 0o600)
    return destination


def write_item(root, folder, record):
    """Store one already-built record. Intake rules live in ``enqueue``."""
    if folder not in FOLDERS:
        raise ReviewError("destination_rejected")
    item_id = record.get("item_id") if isinstance(record, dict) else None
    if not isinstance(item_id, str) or ITEM_ID_RE.fullmatch(item_id) is None:
        raise ReviewError("invalid_item")
    data = canonicalize(record)
    with exclusive_lock(root, create=True):
        atomic_write(root, folder, f"{item_id}.json", data)


@contextmanager
def exclusive_lock(root, create):
    root = Path(root).expanduser()
    if path_is_forbidden(root) or root.is_symlink():
        raise ReviewError("destination_rejected")
    if create:
        root.mkdir(mode=0o700, parents=True, exist_ok=True)
        os.chmod(root, 0o700)
    elif not root.is_dir():
        raise ReviewError("destination_rejected")
    key = os.fspath(root.resolve())
    depth = getattr(_LOCK_STATE, "depth", None)
    fds = getattr(_LOCK_STATE, "fds", None)
    if depth is None:
        depth = {}
        fds = {}
        _LOCK_STATE.depth = depth
        _LOCK_STATE.fds = fds
    current = depth.get(key, 0)
    if current:
        depth[key] = current + 1
        try:
            yield
        finally:
            depth[key] = current
        return
    fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        os.close(fd)
        raise ReviewError("lock_busy") from None
    depth[key] = 1
    fds[key] = fd
    try:
        yield
    finally:
        depth.pop(key, None)
        fds.pop(key, None)
        fcntl.flock(fd, fcntl.LOCK_UN)
        os.close(fd)


def append_log(root, line):
    try:
        path = root / "review.log"
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
        try:
            os.write(fd, (line + "\n").encode("utf-8"))
        finally:
            os.close(fd)
        os.chmod(path, 0o600)
    except OSError:
        return


def log_result(root, now, status, reason, item_id):
    stamp = format_time(now)
    append_log(root, f"{stamp} status={status} reason={reason or '-'} item={item_id or '-'}")


def load_json(path):
    try:
        if path.is_symlink() or not path.is_file() or path.stat().st_size > MAX_RECORD_BYTES:
            return None
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError):
        return None


def interpret_item(record, folder, name):
    if not isinstance(record, dict) or record.get("schema") != ITEM_SCHEMA:
        return None
    item_id = record.get("item_id")
    if not isinstance(item_id, str) or ITEM_ID_RE.fullmatch(item_id) is None or name != f"{item_id}.json":
        return None
    title = record.get("title")
    url = record.get("url")
    source = record.get("source")
    enqueued_at = record.get("enqueued_at")
    if not isinstance(title, str) or not isinstance(url, str) or not isinstance(source, str):
        return None
    if not isinstance(enqueued_at, str) or SOURCE_RE.fullmatch(source) is None:
        return None
    try:
        parse_time(enqueued_at)
    except ReviewError:
        return None
    url_key = normalize_url(url)
    title_key = fingerprint_title(title.strip())
    if not url_key or not title_key:
        return None
    status = FOLDER_STATUS[folder]
    if record.get("status") != status:
        return None
    interpreted = dict(record)
    interpreted["url_key"] = url_key
    interpreted["title_key"] = title_key
    interpreted["status"] = status
    interpreted["dashboard_released"] = False
    return interpreted


def list_items(root, folders=FOLDERS):
    found = []
    try:
        if root.is_symlink() or not root.is_dir():
            return found
        base = root.resolve()
    except OSError:
        return found
    for folder in folders:
        directory = root / folder
        try:
            if directory.is_symlink() or not directory.is_dir():
                continue
            if not directory.resolve().is_relative_to(base):
                continue
            names = sorted(entry.name for entry in directory.iterdir())
        except OSError:
            continue
        for name in names:
            if NAME_RE.fullmatch(name) is None or not name.startswith("rv_"):
                continue
            path = directory / name
            try:
                if path.is_symlink() or not path.is_file() or not path.resolve().is_relative_to(base):
                    continue
            except OSError:
                continue
            interpreted = interpret_item(load_json(path), folder, name)
            if interpreted is not None:
                found.append((folder, path, interpreted))
    return found


def decided_ids(records):
    return {record["item_id"] for folder, _path, record in records if folder != "pending"}


def pending_records(records):
    blocked = decided_ids(records)
    return [record for folder, _path, record in records if folder == "pending" and record["item_id"] not in blocked]


def find_duplicate(records, url_key, title_key):
    url_hits = [record for _folder, _path, record in records if record["url_key"] == url_key]
    if url_hits:
        chosen = min(url_hits, key=lambda record: (record["enqueued_at"], record["item_id"]))
        return chosen, "duplicate_url"
    title_hits = [record for _folder, _path, record in records if record["title_key"] == title_key]
    if title_hits:
        chosen = min(title_hits, key=lambda record: (record["enqueued_at"], record["item_id"]))
        return chosen, "duplicate_title"
    return None, ""


def transition(root, record, folder, reason, now, reviewer):
    updated = {
        "schema": ITEM_SCHEMA,
        "item_id": record["item_id"],
        "source": record["source"],
        "title": record["title"],
        "url": record["url"],
        "url_key": record["url_key"],
        "title_key": record["title_key"],
        "body": record.get("body") if isinstance(record.get("body"), str) else "",
        "external_id": record.get("external_id") if isinstance(record.get("external_id"), str) else "",
        "enqueued_at": record["enqueued_at"],
        "status": FOLDER_STATUS[folder],
        "dashboard_released": False,
        "decision_reason": reason,
        "decided_at": format_time(now),
    }
    if reviewer:
        updated["reviewer"] = reviewer
    atomic_write(root, folder, f"{updated['item_id']}.json", canonicalize(updated))
    if folder != "pending":
        source = root / "pending" / f"{updated['item_id']}.json"
        try:
            os.unlink(source)
        except FileNotFoundError:
            pass
    return updated


def reconcile(root):
    grouped = {}
    for folder, path, record in list_items(root):
        grouped.setdefault(record["item_id"], []).append((folder, path))
    priority = {"approved": 3, "rejected": 2, "pending": 1}
    for copies in grouped.values():
        if len(copies) < 2:
            continue
        copies.sort(key=lambda item: priority[item[0]], reverse=True)
        for _folder, path in copies[1:]:
            try:
                os.unlink(path)
            except FileNotFoundError:
                pass


def enforce_capacity(root, now, capacity):
    records = list_items(root, ("pending",))
    pending = [(path, record) for _folder, path, record in records]
    if len(pending) <= capacity:
        return []
    pending.sort(key=lambda item: (item[1]["enqueued_at"], item[1]["item_id"]))
    archived = []
    for _path, record in pending[:len(pending) - capacity]:
        moved = transition(root, record, "rejected", "capacity_archived", now, "")
        archived.append(moved["item_id"])
        log_result(root, now, "rejected", "capacity_archived", moved["item_id"])
    return archived


def locate(records, item_id):
    matches = [record for _folder, _path, record in records if record["item_id"] == item_id]
    if not matches:
        return None
    order = {"approved": 3, "rejected": 2, "pending": 1}
    return max(matches, key=lambda record: (order[record["status"]], record["enqueued_at"]))


def _enqueue(root, payload, now, capacity):
    record, reason = prepare_item(payload, now)
    if reason:
        log_result(root, now, "rejected", reason, None)
        return action("rejected", reason)
    reconcile(root)
    enforce_capacity(root, now, capacity)
    records = list_items(root)
    matched, why = find_duplicate(records, record["url_key"], record["title_key"])
    if matched is not None:
        log_result(root, now, "duplicate", why, matched["item_id"])
        return action("duplicate", why, item_id=matched["item_id"], matched=matched)
    if len(pending_records(records)) >= capacity:
        log_result(root, now, "rejected", "capacity_exceeded", record["item_id"])
        return action("rejected", "capacity_exceeded", item_id=record["item_id"])
    stored = dict(record)
    stored["dashboard_released"] = False
    atomic_write(root, "pending", f"{stored['item_id']}.json", canonicalize(stored))
    log_result(root, now, "accepted", "", stored["item_id"])
    return action("accepted", "", item_id=stored["item_id"])


def enqueue(root, payload, now, capacity=None):
    moment = parse_time(now)
    if capacity is None:
        capacity = MAX_PENDING
    limit = check_limit(capacity, MAX_PENDING, "invalid_capacity")
    with exclusive_lock(root, create=True):
        return _enqueue(root, payload, moment, limit)


def _decide(root, item_id, reviewer, now, folder, reason, status):
    reviewer_error = check_reviewer(reviewer)
    if not isinstance(item_id, str) or ITEM_ID_RE.fullmatch(item_id) is None:
        return action("rejected", "invalid_item")
    if reviewer_error:
        return action("rejected", reviewer_error, item_id=item_id)
    reconcile(root)
    current = locate(list_items(root), item_id)
    if current is None:
        log_result(root, now, "rejected", "not_found", item_id)
        return action("rejected", "not_found", item_id=item_id)
    if current["status"] != "pending":
        log_result(root, now, "already_decided", current["status"], item_id)
        return action("already_decided", current["status"], item_id=item_id, matched=current)
    transition(root, current, folder, reason, now, reviewer)
    log_result(root, now, status, reason, item_id)
    return action(status, reason, item_id=item_id)


def approve(root, item_id, reviewer, now):
    """Record an explicit human approval. This does not publish to the dashboard."""
    moment = parse_time(now)
    with exclusive_lock(root, create=True):
        return _decide(root, item_id, reviewer, moment, "approved", "human_approved", "approved")


def reject(root, item_id, reviewer, now):
    moment = parse_time(now)
    with exclusive_lock(root, create=True):
        return _decide(root, item_id, reviewer, moment, "rejected", "human_rejected", "rejected")


def _absent(root):
    root = Path(root).expanduser()
    return not root.exists() and not root.is_symlink()


def expire_overdue(root, now, timeout_hours=DEFAULT_TIMEOUT_HOURS):
    """Move overdue pending items to rejected. Never marks them approved."""
    moment = parse_time(now)
    limit = timedelta(hours=check_limit(timeout_hours, MAX_TIMEOUT_HOURS, "invalid_timeout"))
    if _absent(root):
        return {
            "schema": EXPIRE_SCHEMA,
            "status": "expired",
            "reason": "timeout_rejected",
            "expired_count": 0,
            "item_ids": [],
            "dashboard_released": False,
        }
    with exclusive_lock(root, create=False):
        reconcile(root)
        due = []
        for record in pending_records(list_items(root)):
            age = moment - parse_time(record["enqueued_at"])
            if age > limit:
                due.append(record)
        due.sort(key=lambda record: (record["enqueued_at"], record["item_id"]))
        item_ids = []
        for record in due:
            moved = transition(root, record, "rejected", "timeout_rejected", moment, "")
            item_ids.append(moved["item_id"])
            log_result(root, moment, "rejected", "timeout_rejected", moved["item_id"])
        return {
            "schema": EXPIRE_SCHEMA,
            "status": "expired",
            "reason": "timeout_rejected",
            "expired_count": len(item_ids),
            "item_ids": item_ids,
            "dashboard_released": False,
        }


def _within_day(moment, now):
    try:
        decided = parse_time(moment)
    except ReviewError:
        return False
    return now - timedelta(hours=24) <= decided <= now


def health_summary(root, now):
    """Counts and dwell only. Titles, URLs, bodies, and paths stay on disk."""
    try:
        moment = parse_time(now)
    except ReviewError:
        return empty_health()
    root = Path(root).expanduser()
    try:
        if root.is_symlink() or not root.is_dir() or path_is_forbidden(root):
            return empty_health()
    except OSError:
        return empty_health()
    records = list_items(root)
    digested = 0
    timed_out = 0
    for folder, _path, record in records:
        decided_at = record.get("decided_at")
        reason = record.get("decision_reason")
        if not isinstance(decided_at, str) or not isinstance(reason, str):
            continue
        if not _within_day(decided_at, moment):
            continue
        if folder == "approved" and reason == "human_approved":
            digested += 1
        elif folder == "rejected" and reason == "human_rejected":
            digested += 1
        elif folder == "rejected" and reason == "timeout_rejected":
            timed_out += 1
    dwells = []
    for record in pending_records(records):
        try:
            seconds = (moment - parse_time(record["enqueued_at"])).total_seconds()
        except ReviewError:
            continue
        dwells.append(0 if seconds < 0 else seconds)
    if not dwells:
        longest_hours = None
        alert = False
    else:
        longest = max(dwells)
        longest_hours = round(longest / 3600, 2)
        alert = longest > ALERT_HOURS * 3600
    return {
        "schema": HEALTH_SCHEMA,
        "pending_count": len(pending_records(records)),
        "max_dwell_hours": longest_hours,
        "alert_over_12h": alert,
        "digested_24h": digested,
        "timeout_rejected_24h": timed_out,
    }


def _spool_path(root, spool_id):
    return root / "spool" / f"{spool_id}.json"


def _valid_spool(record, name):
    if not isinstance(record, dict) or record.get("schema") != SPOOL_SCHEMA:
        return False
    spool_id = record.get("spool_id")
    if not isinstance(spool_id, str) or SPOOL_ID_RE.fullmatch(spool_id) is None or name != f"{spool_id}.json":
        return False
    attempts = record.get("attempts")
    if isinstance(attempts, bool) or not isinstance(attempts, int) or attempts < 0:
        return False
    item = record.get("item")
    if not isinstance(item, dict):
        return False
    try:
        prepared, reason = prepare_item(item, record.get("spooled_at") or "1970-01-01T00:00:00Z")
    except ReviewError:
        return False
    if reason:
        return False
    record["item"] = {
        "source": prepared["source"],
        "title": prepared["title"],
        "url": prepared["url"],
        "body": prepared["body"],
        "external_id": prepared["external_id"],
    }
    return True


def list_spool(root):
    directory = root / "spool"
    entries = []
    try:
        if directory.is_symlink() or not directory.is_dir():
            return entries
        if not directory.resolve().is_relative_to(root.resolve()):
            return entries
        names = sorted(entry.name for entry in directory.iterdir())
    except OSError:
        return entries
    for name in names:
        if not name.startswith("sp_") or not name.endswith(".json"):
            continue
        path = directory / name
        try:
            if path.is_symlink() or not path.is_file() or not path.resolve().is_relative_to(root.resolve()):
                continue
        except OSError:
            continue
        record = load_json(path)
        if record is None or not _valid_spool(record, name):
            entries.append((path, None))
        else:
            entries.append((path, record))
    return entries


def _count_spool(root):
    return sum(1 for _path, record in list_spool(root) if record is not None)


def remember_spool(root, payload, now, max_attempts, error_code):
    prepared, reason = prepare_item(payload, now)
    if reason:
        return action("rejected", reason)
    limit = check_limit(max_attempts, MAX_ATTEMPTS_LIMIT, "invalid_attempts")
    spool_id = digest_id("sp_", prepared["url_key"], prepared["title_key"])
    with exclusive_lock(root, create=True):
        current = None
        for path, record in list_spool(root):
            if record is not None and record["spool_id"] == spool_id:
                current = record
                break
            del path
        if current is None and _count_spool(root) >= MAX_SPOOL:
            log_result(root, now, "rejected", "spool_capacity_exceeded", prepared["item_id"])
            return action("rejected", "spool_capacity_exceeded", item_id=prepared["item_id"], spool_id=spool_id)
        attempts = 0 if current is None else current["attempts"]
        stored = {
            "schema": SPOOL_SCHEMA,
            "spool_id": spool_id,
            "attempts": attempts,
            "max_attempts": limit,
            "spooled_at": format_time(now),
            "last_error": error_code,
            "dashboard_released": False,
            "item": {
                "source": prepared["source"],
                "title": prepared["title"],
                "url": prepared["url"],
                "body": prepared["body"],
                "external_id": prepared["external_id"],
            },
        }
        atomic_write(root, "spool", f"{spool_id}.json", canonicalize(stored))
        log_result(root, now, "spooled", error_code, prepared["item_id"])
        return action(
            "spooled", error_code, item_id=prepared["item_id"], spool_id=spool_id, attempts=attempts,
        )


def forget_spool(root, payload, now):
    prepared, reason = prepare_item(payload, now)
    if reason:
        return
    spool_id = digest_id("sp_", prepared["url_key"], prepared["title_key"])
    try:
        with exclusive_lock(root, create=False):
            try:
                os.unlink(_spool_path(root, spool_id))
            except FileNotFoundError:
                return
    except ReviewError:
        return


def submit(root, payload, now, writer=None, max_attempts=DEFAULT_MAX_ATTEMPTS):
    """Enqueue, or atomically spool the item when the write fails temporarily."""
    moment = parse_time(now)
    check_limit(max_attempts, MAX_ATTEMPTS_LIMIT, "invalid_attempts")

    def default_writer(item_root, item_payload, item_now):
        return enqueue(item_root, item_payload, item_now)

    writer = writer or default_writer
    try:
        result = writer(root, payload, moment)
    except OSError:
        try:
            return remember_spool(root, payload, moment, max_attempts, "io_error")
        except OSError:
            return action("error", "spool_failed")
    if isinstance(result, dict) and result.get("status") in {"accepted", "duplicate"}:
        forget_spool(root, payload, moment)
    return result


def _exhaust_spool(root, spool_record, now, reason):
    try:
        prepared, prepare_reason = prepare_item(spool_record["item"], spool_record.get("spooled_at") or now)
    except ReviewError:
        prepared, prepare_reason = None, "invalid_spool"
    spool_id = spool_record["spool_id"]
    if prepare_reason or prepared is None:
        return {"spool_id": spool_id, "status": "corrupt", "reason": "invalid_spool", "item_id": None, "attempts": None}
    existing, _why = find_duplicate(list_items(root), prepared["url_key"], prepared["title_key"])
    item_id = prepared["item_id"] if existing is None else existing["item_id"]
    if existing is None:
        prepared["status"] = "rejected"
        prepared["dashboard_released"] = False
        prepared["decision_reason"] = reason
        prepared["decided_at"] = format_time(now)
        prepared["enqueued_at"] = format_time(spool_record.get("spooled_at") or now)
        atomic_write(root, "rejected", f"{prepared['item_id']}.json", canonicalize(prepared))
    try:
        os.unlink(_spool_path(root, spool_id))
    except FileNotFoundError:
        pass
    log_result(root, now, "exhausted", reason, item_id)
    attempts = spool_record.get("attempts")
    return {
        "spool_id": spool_id,
        "status": "exhausted",
        "reason": reason,
        "item_id": item_id,
        "attempts": attempts if isinstance(attempts, int) and not isinstance(attempts, bool) else None,
    }


def _retry_one(root, spool_record, now, writer, max_attempts):
    limit = spool_record.get("max_attempts", max_attempts)
    if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= MAX_ATTEMPTS_LIMIT:
        limit = max_attempts
    attempts = spool_record["attempts"]
    spool_id = spool_record["spool_id"]
    if attempts >= limit:
        return _exhaust_spool(root, spool_record, now, "retry_exhausted")
    try:
        result = writer(root, spool_record["item"], now)
    except OSError:
        attempts += 1
        spool_record["attempts"] = attempts
        spool_record["last_error"] = "io_error"
        spool_record["dashboard_released"] = False
        if attempts >= limit:
            return _exhaust_spool(root, spool_record, now, "retry_exhausted")
        atomic_write(root, "spool", f"{spool_id}.json", canonicalize(spool_record))
        return {
            "spool_id": spool_id, "status": "waiting", "reason": "io_error",
            "item_id": None, "attempts": attempts,
        }
    if not isinstance(result, dict):
        return {
            "spool_id": spool_id, "status": "waiting", "reason": "invalid_result",
            "item_id": None, "attempts": attempts,
        }
    status = result.get("status")
    reason = result.get("reason") if isinstance(result.get("reason"), str) else ""
    item_id = result.get("item_id") if isinstance(result.get("item_id"), str) else None
    if status in {"accepted", "duplicate"}:
        try:
            os.unlink(_spool_path(root, spool_id))
        except FileNotFoundError:
            pass
        return {"spool_id": spool_id, "status": status, "reason": reason, "item_id": item_id, "attempts": attempts}
    if reason == "capacity_exceeded":
        spool_record["last_error"] = "capacity_exceeded"
        spool_record["dashboard_released"] = False
        atomic_write(root, "spool", f"{spool_id}.json", canonicalize(spool_record))
        return {
            "spool_id": spool_id, "status": "waiting", "reason": "capacity_exceeded",
            "item_id": item_id, "attempts": attempts,
        }
    return _exhaust_spool(root, spool_record, now, reason or "retry_exhausted")


def retry_spool(root, now, writer=None, max_attempts=DEFAULT_MAX_ATTEMPTS):
    """Replay the spool idempotently. A second successful push does not insert again."""
    moment = parse_time(now)
    limit = check_limit(max_attempts, MAX_ATTEMPTS_LIMIT, "invalid_attempts")

    def default_writer(item_root, item_payload, item_now):
        return enqueue(item_root, item_payload, item_now)

    writer = writer or default_writer
    if _absent(root):
        return {
            "schema": RETRY_SCHEMA,
            "delivered": 0,
            "duplicate": 0,
            "waiting": 0,
            "exhausted": 0,
            "corrupt": 0,
            "dashboard_released": False,
            "results": [],
        }
    with exclusive_lock(root, create=False):
        counts = {"delivered": 0, "duplicate": 0, "waiting": 0, "exhausted": 0, "corrupt": 0}
        results = []
        mapping = {
            "accepted": "delivered", "duplicate": "duplicate", "waiting": "waiting",
            "exhausted": "exhausted", "corrupt": "corrupt",
        }
        for _path, record in list_spool(root):
            if record is None:
                outcome = {
                    "spool_id": None, "status": "corrupt", "reason": "invalid_spool",
                    "item_id": None, "attempts": None,
                }
            else:
                outcome = _retry_one(root, record, moment, writer, limit)
            bucket = mapping.get(outcome["status"])
            if bucket:
                counts[bucket] += 1
            results.append(outcome)
        results.sort(key=lambda item: (item["spool_id"] is None, item["spool_id"] or ""))
        return {
            "schema": RETRY_SCHEMA,
            "delivered": counts["delivered"],
            "duplicate": counts["duplicate"],
            "waiting": counts["waiting"],
            "exhausted": counts["exhausted"],
            "corrupt": counts["corrupt"],
            "dashboard_released": False,
            "results": results,
        }


def _emit(payload, code):
    print(json.dumps(payload, ensure_ascii=False, sort_keys=True))
    return code


def _clock(value):
    if value:
        return parse_time(value)
    return datetime.now(timezone.utc).replace(microsecond=0)


def main(argv=None):
    parser = argparse.ArgumentParser(description="管理跨来源待审队列。超时和满载都不会写入生产看板。")
    parser.add_argument("--root", type=Path)
    commands = parser.add_subparsers(dest="command", required=True)

    enqueue_cmd = commands.add_parser("enqueue", help="校验、去重后放入待审；满载则拒绝")
    enqueue_cmd.add_argument("--source", required=True)
    enqueue_cmd.add_argument("--title", required=True)
    enqueue_cmd.add_argument("--url", required=True)
    enqueue_cmd.add_argument("--body", default="")
    enqueue_cmd.add_argument("--external-id", default="")
    enqueue_cmd.add_argument("--now", default="")

    approve_cmd = commands.add_parser("approve", help="人工审核通过，只改队列状态")
    approve_cmd.add_argument("--item-id", required=True)
    approve_cmd.add_argument("--reviewer", required=True)
    approve_cmd.add_argument("--now", default="")

    reject_cmd = commands.add_parser("reject", help="人工拒收")
    reject_cmd.add_argument("--item-id", required=True)
    reject_cmd.add_argument("--reviewer", required=True)
    reject_cmd.add_argument("--now", default="")

    expire_cmd = commands.add_parser("expire", help="把超过时限的待审项转入拒收")
    expire_cmd.add_argument("--timeout-hours", type=int, default=DEFAULT_TIMEOUT_HOURS)
    expire_cmd.add_argument("--now", default="")

    health_cmd = commands.add_parser("health", help="打印不含正文的队列健康摘要")
    health_cmd.add_argument("--now", default="")

    retry_cmd = commands.add_parser("retry", help="幂等重推暂存队列")
    retry_cmd.add_argument("--max-attempts", type=int, default=DEFAULT_MAX_ATTEMPTS)
    retry_cmd.add_argument("--now", default="")

    args = parser.parse_args(argv)
    if args.root is None:
        vault = os.environ.get("JARVIS_VAULT_DIR", "").strip()
        if not vault:
            parser.error("JARVIS_VAULT_DIR 未配置或为空，请设置 export JARVIS_VAULT_DIR=<VAULT_DIR>")
        args.root = Path(vault) / "inbox/review"
    try:
        moment = _clock(args.now)
        if args.command == "enqueue":
            payload = {
                "source": args.source,
                "title": args.title,
                "url": args.url,
                "body": args.body,
                "external_id": args.external_id,
            }
            return _emit(enqueue(args.root, payload, moment), 0)
        if args.command == "approve":
            return _emit(approve(args.root, args.item_id, args.reviewer, moment), 0)
        if args.command == "reject":
            return _emit(reject(args.root, args.item_id, args.reviewer, moment), 0)
        if args.command == "expire":
            return _emit(expire_overdue(args.root, moment, args.timeout_hours), 0)
        if args.command == "health":
            return _emit(health_summary(args.root, moment), 0)
        return _emit(retry_spool(args.root, moment, max_attempts=args.max_attempts), 0)
    except ReviewError as error:
        return _emit(action("error", error.code), 1)
    except Exception:
        return _emit(action("error", "failed"), 1)


if __name__ == "__main__":
    sys.exit(main())
