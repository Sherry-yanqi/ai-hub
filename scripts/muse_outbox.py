#!/usr/bin/env python3
"""Muse 反向收件箱（outbox）API 业务逻辑。

只提供标准库实现，供 dashboard_api.Handler 在 do_GET / do_POST 开头分派：

- GET  /api/muse/outbox
- POST /api/muse/outbox
- POST /api/muse/ack

鉴权令牌每次请求都从环境变量读取，便于测试：

- 读令牌：MUSE_OUTBOX_TOKEN，未设置时回退 SECTOR_WEBHOOK_TOKEN
- 写令牌：MUSE_OUTBOX_WRITE_TOKEN
"""

import fcntl
import hmac
import json
import os
import re
import secrets
import stat
import tempfile
import unicodedata
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

try:
    from guards.outbound_guard import OutboundBlocked, guard_outbound
except ImportError:
    from scripts.guards.outbound_guard import OutboundBlocked, guard_outbound


SCHEMA = "muse_outbox_v1"

MAX_OUTBOX_BODY = 16384
MAX_ACK_BODY = 8192
_DRAIN_LIMIT = 1048576

MAX_PENDING_ITEMS = 200
MAX_TOTAL_ITEMS = 1000
ACKED_RETENTION_DAYS = 30
EXPIRED_RETENTION_DAYS = 30
MAX_EXPIRES_DAYS = 90

DEFAULT_LIMIT = 20
MAX_LIMIT = 100

TASK_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,63}$")
INT_RE = re.compile(r"^-?\d+$")

OUTBOX_FIELDS = {"task_id", "topic", "instruction", "priority", "expires_at"}
ACK_FIELDS = {"task_id", "status", "note"}

PRIORITY_RANK = {"high": 0, "normal": 1, "low": 2}
ACK_STATES = {"done", "failed"}

_NOFOLLOW = getattr(os, "O_NOFOLLOW", 0)
_NONBLOCK = getattr(os, "O_NONBLOCK", 0)
_DIRECTORY = getattr(os, "O_DIRECTORY", 0)


class OutboxError(Exception):
    """模块内业务异常基类。"""


class BodyError(OutboxError):
    def __init__(self, status, payload):
        self.status = status
        self.payload = payload
        super().__init__(payload.get("error", "body_error"))


class ValidationError(OutboxError):
    def __init__(self, field, detail):
        self.payload = {"error": "invalid_field", "field": field, "detail": detail}
        super().__init__(detail)


class QueryInvalid(OutboxError):
    pass


class SensitiveContent(OutboxError):
    def __init__(self, detail):
        self.detail = detail
        super().__init__(detail)


class OutboxUnavailable(OutboxError):
    pass


class OutboxFull(OutboxError):
    pass


class DuplicateTaskId(OutboxError):
    pass


class TaskNotFound(OutboxError):
    pass


class AlreadyAcked(OutboxError):
    def __init__(self, status):
        self.status = status
        super().__init__(str(status))


def _utcnow():
    return datetime.now(timezone.utc)


def _format_datetime(value):
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc).replace(microsecond=0).strftime("%Y-%m-%dT%H:%M:%SZ")


def _parse_datetime(value):
    if not isinstance(value, str):
        return None
    text = value.strip()
    if not text:
        return None
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return None
    return parsed.astimezone(timezone.utc)


def _has_control(text, allow_newline=False):
    for ch in text:
        if allow_newline and ch in ("\n", "\r"):
            continue
        if unicodedata.category(ch) == "Cc":
            return True
    return False


def _is_expired(item, now):
    expires = _parse_datetime(item.get("expires_at"))
    return expires is not None and expires <= now


def _sort_key(item):
    return (PRIORITY_RANK.get(item.get("priority"), 1), str(item.get("created_at", "")))


def _clean_items(items, now):
    ack_cutoff = now - timedelta(days=ACKED_RETENTION_DAYS)
    expired_cutoff = now - timedelta(days=EXPIRED_RETENTION_DAYS)
    cleaned = []
    for item in items:
        status = item.get("status")
        if status in ("done", "failed"):
            acked_at = _parse_datetime(item.get("acked_at"))
            if acked_at is not None and acked_at <= ack_cutoff:
                continue
        elif status == "pending":
            expires_at = _parse_datetime(item.get("expires_at"))
            if expires_at is not None and expires_at <= expired_cutoff:
                continue
        cleaned.append(item)
    return cleaned


def _safe_message(error):
    message = getattr(error, "safe_message", None)
    if callable(message):
        return message()
    if message:
        return str(message)
    return str(error)


def prepare_outbox_item(payload, now=None):
    """校验 POST /api/muse/outbox 的业务字段，返回待写入条目。"""
    if now is None:
        now = _utcnow()
    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)

    if not isinstance(payload, dict):
        raise ValidationError("body", "请求体需为 JSON 对象")

    unknown = sorted(set(payload.keys()) - OUTBOX_FIELDS)
    if unknown:
        raise ValidationError(unknown[0], "不允许的字段")

    if "task_id" in payload:
        task_id = payload["task_id"]
        if not isinstance(task_id, str) or not TASK_ID_RE.fullmatch(task_id):
            raise ValidationError("task_id", "格式无效")
    else:
        task_id = "muse-{}-{}".format(now.strftime("%Y%m%dT%H%M%SZ"), secrets.token_hex(4))

    if "topic" not in payload:
        raise ValidationError("topic", "缺少必填字段")
    topic = payload["topic"]
    if not isinstance(topic, str):
        raise ValidationError("topic", "需为文本")
    topic = topic.strip()
    if not topic or len(topic) > 200 or _has_control(topic, allow_newline=False):
        raise ValidationError("topic", "长度需为 1 到 200 且不含换行或控制字符")

    if "instruction" not in payload:
        raise ValidationError("instruction", "缺少必填字段")
    instruction = payload["instruction"]
    if (
        not isinstance(instruction, str)
        or not instruction
        or len(instruction) > 4000
        or _has_control(instruction, allow_newline=True)
    ):
        raise ValidationError("instruction", "长度需为 1 到 4000 且不含非法控制字符")

    priority = payload.get("priority", "normal")
    if not isinstance(priority, str) or priority not in PRIORITY_RANK:
        raise ValidationError("priority", "只能是 low、normal、high")

    item = {
        "task_id": task_id,
        "topic": topic,
        "instruction": instruction,
        "priority": priority,
        "created_at": _format_datetime(now),
        "status": "pending",
    }

    if "expires_at" in payload:
        raw_expires = payload["expires_at"]
        expires = _parse_datetime(raw_expires)
        if expires is None:
            raise ValidationError("expires_at", "需为带时区的 ISO 8601 时间")
        if expires <= now or expires > now + timedelta(days=MAX_EXPIRES_DAYS):
            raise ValidationError("expires_at", "需晚于当前时间且不晚于 90 天")
        item["expires_at"] = _format_datetime(expires)

    return item


def validate_ack_payload(payload):
    """校验 POST /api/muse/ack 的业务字段。"""
    if not isinstance(payload, dict):
        raise ValidationError("body", "请求体需为 JSON 对象")

    unknown = sorted(set(payload.keys()) - ACK_FIELDS)
    if unknown:
        raise ValidationError(unknown[0], "不允许的字段")

    if "task_id" not in payload:
        raise ValidationError("task_id", "缺少必填字段")
    task_id = payload["task_id"]
    if not isinstance(task_id, str) or not TASK_ID_RE.fullmatch(task_id):
        raise ValidationError("task_id", "格式无效")

    if "status" not in payload:
        raise ValidationError("status", "缺少必填字段")
    status = payload["status"]
    if not isinstance(status, str) or status not in ACK_STATES:
        raise ValidationError("status", "只能是 done 或 failed")

    note = None
    if "note" in payload:
        raw_note = payload["note"]
        if raw_note is not None:
            if not isinstance(raw_note, str):
                raise ValidationError("note", "需为文本或 null")
            if len(raw_note) > 1000 or _has_control(raw_note, allow_newline=True):
                raise ValidationError("note", "长度不超过 1000 且不含非法控制字符")
            note = raw_note

    return task_id, status, note


def _open_nofollow_regular(path, flags, mode=0o600):
    try:
        fd = os.open(str(path), flags | _NOFOLLOW | _NONBLOCK, mode)
    except OSError:
        raise OutboxUnavailable()

    try:
        st = os.fstat(fd)
    except OSError:
        try:
            os.close(fd)
        except OSError:
            pass
        raise OutboxUnavailable()

    if not stat.S_ISREG(st.st_mode):
        try:
            os.close(fd)
        except OSError:
            pass
        raise OutboxUnavailable()

    return fd


class OutboxStore:
    """基于本地 JSON 文件的收件箱存储。"""

    def __init__(self, path, now=None):
        self.path = Path(path)
        self.lock_path = Path(str(self.path) + ".lock")
        self._now = now if now is not None else _utcnow

    def _clock(self):
        value = self._now() if callable(self._now) else self._now
        if value.tzinfo is None:
            value = value.replace(tzinfo=timezone.utc)
        return value

    def _check_symlinks(self):
        if self.path.is_symlink() or self.path.parent.is_symlink() or self.lock_path.is_symlink():
            raise OutboxUnavailable()

    def _ensure_parent(self):
        self._check_symlinks()
        parent = self.path.parent
        if not parent.exists():
            try:
                parent.mkdir(mode=0o700, parents=True)
            except FileExistsError:
                # Another writer may have created it before we could lock.
                # Validate below without changing permissions on its path.
                pass
            except OSError:
                raise OutboxUnavailable()
        if not parent.is_dir() or parent.is_symlink():
            raise OutboxUnavailable()

    @contextmanager
    def _locked(self, exclusive, ensure_parent=False):
        if ensure_parent:
            self._ensure_parent()
        else:
            self._check_symlinks()

        fd = _open_nofollow_regular(self.lock_path, os.O_RDWR | os.O_CREAT, 0o600)
        try:
            try:
                if hasattr(os, "fchmod"):
                    os.fchmod(fd, 0o600)
                fcntl.flock(fd, fcntl.LOCK_EX if exclusive else fcntl.LOCK_SH)
            except OSError:
                raise OutboxUnavailable()
            yield
        finally:
            try:
                fcntl.flock(fd, fcntl.LOCK_UN)
            except OSError:
                pass
            try:
                os.close(fd)
            except OSError:
                pass

    def _read_data(self):
        if not self.path.exists():
            return {"schema": SCHEMA, "items": []}

        fd = _open_nofollow_regular(self.path, os.O_RDONLY)
        try:
            handle = os.fdopen(fd, "rb")
        except OSError:
            try:
                os.close(fd)
            except OSError:
                pass
            raise OutboxUnavailable()

        try:
            with handle:
                raw = handle.read()
        except OSError:
            raise OutboxUnavailable()

        try:
            data = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            raise OutboxUnavailable()

        if not isinstance(data, dict) or data.get("schema") != SCHEMA or not isinstance(data.get("items"), list):
            raise OutboxUnavailable()
        for item in data["items"]:
            if not isinstance(item, dict):
                raise OutboxUnavailable()
        return data

    def _write_data(self, data):
        payload = json.dumps(data, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        parent = self.path.parent

        if self.path.is_symlink() or parent.is_symlink():
            raise OutboxUnavailable()

        try:
            fd, tmp_path = tempfile.mkstemp(prefix=".outbox-", suffix=".tmp", dir=str(parent))
        except OSError:
            raise OutboxUnavailable()

        try:
            handle = os.fdopen(fd, "wb")
        except OSError:
            try:
                os.unlink(tmp_path)
            except OSError:
                pass
            raise OutboxUnavailable()

        try:
            with handle:
                handle.write(payload)
                handle.flush()
                os.fsync(handle.fileno())
            os.chmod(tmp_path, 0o600)
            if self.path.is_symlink():
                raise OutboxUnavailable()
            os.replace(tmp_path, self.path)
        except (OSError, OutboxUnavailable):
            try:
                os.unlink(tmp_path)
            except OSError:
                pass
            raise OutboxUnavailable()

        try:
            dir_fd = os.open(str(parent), os.O_RDONLY | _NOFOLLOW | _DIRECTORY)
        except OSError:
            dir_fd = None
        if dir_fd is not None:
            try:
                os.fsync(dir_fd)
            except OSError:
                pass
            finally:
                try:
                    os.close(dir_fd)
                except OSError:
                    pass

    def add(self, payload):
        now = self._clock()
        item = prepare_outbox_item(payload, now=now)

        try:
            guard_outbound(
                {"topic": item["topic"], "instruction": item["instruction"]},
                channel="muse_handoff",
            )
        except OutboundBlocked as exc:
            raise SensitiveContent(_safe_message(exc))

        with self._locked(True, ensure_parent=True):
            data = self._read_data()
            items = _clean_items(data["items"], now)

            if any(existing.get("task_id") == item["task_id"] for existing in items):
                raise DuplicateTaskId()

            pending_count = sum(
                1
                for existing in items
                if existing.get("status") == "pending" and not _is_expired(existing, now)
            )
            if pending_count >= MAX_PENDING_ITEMS or len(items) >= MAX_TOTAL_ITEMS:
                raise OutboxFull()

            items.append(item)
            self._write_data({"schema": SCHEMA, "items": items})
            return item

    def list(self, limit=DEFAULT_LIMIT, include_acked=False):
        now = self._clock()
        self._check_symlinks()

        if not self.path.exists():
            return {
                "items": [],
                "count": 0,
                "pending_total": 0,
                "server_time": _format_datetime(now),
            }

        with self._locked(False):
            data = self._read_data()
            items = data["items"]

            pending = [
                item
                for item in items
                if item.get("status") == "pending" and not _is_expired(item, now)
            ]
            pending_total = len(pending)

            if include_acked:
                acked = [item for item in items if item.get("status") in ("done", "failed")]
                eligible = pending + acked
            else:
                eligible = pending

            eligible.sort(key=_sort_key)
            page = eligible[:limit]

            return {
                "items": page,
                "count": len(page),
                "pending_total": pending_total,
                "server_time": _format_datetime(now),
            }

    def ack(self, payload):
        now = self._clock()
        task_id, status, note = validate_ack_payload(payload)

        if note is not None:
            try:
                guard_outbound({"note": note}, channel="muse_handoff")
            except OutboundBlocked as exc:
                raise SensitiveContent(_safe_message(exc))

        self._check_symlinks()
        if not self.path.exists():
            raise TaskNotFound()

        with self._locked(True, ensure_parent=False):
            if not self.path.exists():
                raise TaskNotFound()

            data = self._read_data()
            items = data["items"]

            for index, item in enumerate(items):
                if item.get("task_id") != task_id:
                    continue

                current = item.get("status")
                if current == "pending":
                    updated = dict(item)
                    updated["status"] = status
                    updated["acked_at"] = _format_datetime(now)
                    if note is not None:
                        updated["ack_note"] = note
                    else:
                        updated.pop("ack_note", None)
                    items[index] = updated
                    self._write_data({"schema": SCHEMA, "items": items})
                    return updated, False

                if current == status:
                    return item, True

                raise AlreadyAcked(current)

            raise TaskNotFound()


def _env_token(name):
    return os.environ.get(name, "").strip()


def _tokens():
    reader = _env_token("MUSE_OUTBOX_TOKEN") or _env_token("SECTOR_WEBHOOK_TOKEN")
    writer = _env_token("MUSE_OUTBOX_WRITE_TOKEN")
    return reader, writer


def _bearer(handler):
    auth = handler.headers.get("Authorization", "")
    if not auth.startswith("Bearer "):
        return None
    return auth[7:].strip()


def _token_matches(provided, expected):
    if not provided or not expected:
        return False
    return hmac.compare_digest(provided.encode("utf-8"), expected.encode("utf-8"))


def _reject(handler, status, payload):
    handler.close_connection = True
    handler.reply(status, payload)
    return False


def _authorize_read(handler):
    reader, writer = _tokens()
    if not reader and not writer:
        return _reject(handler, 503, {"error": "outbox_unconfigured"})

    provided = _bearer(handler)
    if provided is None:
        return _reject(handler, 401, {"error": "unauthorized"})

    if _token_matches(provided, writer) or _token_matches(provided, reader):
        return True

    return _reject(handler, 401, {"error": "unauthorized"})


def _authorize_write(handler):
    reader, writer = _tokens()
    if not writer:
        return _reject(handler, 503, {"error": "outbox_write_unconfigured"})
    if reader and writer == reader:
        return _reject(handler, 503, {"error": "outbox_write_misconfigured"})

    provided = _bearer(handler)
    if provided is None:
        return _reject(handler, 401, {"error": "unauthorized"})

    if _token_matches(provided, writer):
        return True
    if _token_matches(provided, reader):
        return _reject(handler, 403, {"error": "forbidden"})

    return _reject(handler, 401, {"error": "unauthorized"})


def _read_body(handler, max_size):
    raw_length = handler.headers.get("Content-Length", "0")
    try:
        length = int(raw_length)
    except (TypeError, ValueError):
        handler.close_connection = True
        raise BodyError(400, {"error": "invalid_body_size"})

    if length <= 0:
        handler.close_connection = True
        raise BodyError(400, {"error": "invalid_body_size"})

    if length > max_size:
        handler.close_connection = True
        try:
            if length <= _DRAIN_LIMIT:
                remaining = length
                while remaining > 0:
                    chunk = handler.rfile.read(min(65536, remaining))
                    if not chunk:
                        break
                    remaining -= len(chunk)
            else:
                handler.rfile.read(min(max_size + 1, length))
        except OSError:
            pass
        raise BodyError(413, {"error": "invalid_body_size"})

    try:
        data = handler.rfile.read(length)
    except OSError:
        handler.close_connection = True
        raise BodyError(400, {"error": "invalid_body_size"})

    if len(data) != length:
        handler.close_connection = True
        raise BodyError(400, {"error": "invalid_body_size"})

    return data


def _read_json_object(handler, max_size):
    data = _read_body(handler, max_size)
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        raise BodyError(400, {"error": "invalid_json"})

    try:
        payload = json.loads(text)
    except json.JSONDecodeError:
        raise BodyError(400, {"error": "invalid_json"})

    if not isinstance(payload, dict):
        raise ValidationError("body", "请求体需为 JSON 对象")
    return payload


def _parse_list_query(query):
    params = parse_qs(query, keep_blank_values=True)

    limit = DEFAULT_LIMIT
    if "limit" in params:
        values = params["limit"]
        if len(values) != 1:
            raise QueryInvalid()
        raw = values[0]
        if not INT_RE.fullmatch(raw):
            raise QueryInvalid()
        value = int(raw)
        if value < 1 or value > MAX_LIMIT:
            raise QueryInvalid()
        limit = value

    include_acked = False
    if "include_acked" in params:
        values = params["include_acked"]
        if len(values) != 1:
            raise QueryInvalid()
        raw = values[0]
        if raw == "true":
            include_acked = True
        elif raw == "false":
            include_acked = False
        else:
            raise QueryInvalid()

    return limit, include_acked


def _store_for(handler):
    path = getattr(handler.server, "muse_outbox_path", None)
    if path is not None and str(path).strip():
        return OutboxStore(path)

    vault = getattr(handler.server, "vault", None)
    if vault is None or not str(vault).strip():
        return None

    return OutboxStore(Path(vault) / "muse" / "outbox.json")


def handle_get(handler):
    url = urlsplit(handler.path)
    if url.path != "/api/muse/outbox":
        handler.close_connection = True
        handler.reply(404, {"error": "not_found"})
        return

    if not _authorize_read(handler):
        return

    try:
        limit, include_acked = _parse_list_query(url.query)
    except QueryInvalid:
        handler.reply(422, {"error": "invalid_query"})
        return

    store = _store_for(handler)
    if store is None:
        handler.close_connection = True
        handler.reply(503, {"error": "outbox_unavailable"})
        return

    try:
        payload = store.list(limit=limit, include_acked=include_acked)
    except OutboxUnavailable:
        handler.reply(503, {"error": "outbox_unavailable"})
        return
    except OSError:
        handler.reply(503, {"error": "outbox_unavailable"})
        return

    handler.reply(200, payload)


def handle_post(handler, path=None):
    if path is None:
        path = urlsplit(handler.path).path

    if path == "/api/muse/outbox":
        _handle_post_outbox(handler)
        return

    if path == "/api/muse/ack":
        _handle_post_ack(handler)
        return

    handler.close_connection = True
    handler.reply(404, {"error": "not_found"})


def _handle_post_outbox(handler):
    if not _authorize_write(handler):
        return

    store = _store_for(handler)
    if store is None:
        handler.close_connection = True
        handler.reply(503, {"error": "outbox_unavailable"})
        return

    try:
        payload = _read_json_object(handler, MAX_OUTBOX_BODY)
    except BodyError as exc:
        handler.reply(exc.status, exc.payload)
        return
    except ValidationError as exc:
        handler.reply(422, exc.payload)
        return

    try:
        item = store.add(payload)
    except ValidationError as exc:
        handler.reply(422, exc.payload)
    except SensitiveContent as exc:
        handler.reply(422, {"error": "sensitive_content", "detail": exc.detail})
    except DuplicateTaskId:
        handler.reply(409, {"error": "duplicate_task_id"})
    except OutboxFull:
        handler.reply(429, {"error": "outbox_full"})
    except OutboxUnavailable:
        handler.reply(503, {"error": "outbox_unavailable"})
    except OSError:
        handler.reply(503, {"error": "outbox_unavailable"})
    else:
        handler.reply(201, {"item": item})


def _handle_post_ack(handler):
    if not _authorize_read(handler):
        return

    store = _store_for(handler)
    if store is None:
        handler.close_connection = True
        handler.reply(503, {"error": "outbox_unavailable"})
        return

    try:
        payload = _read_json_object(handler, MAX_ACK_BODY)
    except BodyError as exc:
        handler.reply(exc.status, exc.payload)
        return
    except ValidationError as exc:
        handler.reply(422, exc.payload)
        return

    try:
        item, idempotent = store.ack(payload)
    except ValidationError as exc:
        handler.reply(422, exc.payload)
    except SensitiveContent as exc:
        handler.reply(422, {"error": "sensitive_content", "detail": exc.detail})
    except TaskNotFound:
        handler.reply(404, {"error": "task_not_found"})
    except AlreadyAcked as exc:
        handler.reply(409, {"error": "already_acked", "status": exc.status})
    except OutboxUnavailable:
        handler.reply(503, {"error": "outbox_unavailable"})
    except OSError:
        handler.reply(503, {"error": "outbox_unavailable"})
    else:
        handler.reply(200, {"item": item, "idempotent": idempotent})
