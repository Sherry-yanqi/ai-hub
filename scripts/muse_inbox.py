import importlib.util
import json
import sys
from datetime import datetime, timezone
from pathlib import Path

_HERE = Path(__file__).resolve().parent
_ROOT = _HERE.parent


def _load_module(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


try:
    import muse_outbox
except ImportError:
    muse_outbox = _load_module("muse_outbox", _HERE / "muse_outbox.py")

try:
    from guards.outbound_guard import OutboundBlocked, guard_outbound
except ImportError:
    from scripts.guards.outbound_guard import OutboundBlocked, guard_outbound


MAX_INBOX_BODY = 64 * 1024

_PULL_NAME = "inbox_muse_pull"
_PULL_PATH = _ROOT / "ops" / "scripts" / "inbox_muse_pull.py"
if _PULL_NAME in sys.modules:
    pull = sys.modules[_PULL_NAME]
else:
    pull = _load_module(_PULL_NAME, _PULL_PATH)


def handle_method_not_allowed(handler):
    handler.reply(405, {"error": "method_not_allowed"})


def _inbox_paths(vault):
    inbox = vault / "inbox" / "muse"
    return (
        vault / "inbox",
        inbox,
        inbox / "pending",
        inbox / "staging",
        inbox / "rejected",
    )


def _unsafe_path(path, vault_resolved):
    if path.is_symlink():
        return True
    if path.exists():
        try:
            resolved = path.resolve()
        except OSError:
            return True
        try:
            resolved.relative_to(vault_resolved)
        except ValueError:
            return True
    return False


def _paths_ok(handler, vault):
    try:
        vault_resolved = vault.resolve()
    except (OSError, ValueError):
        handler.reply(503, {"error": "inbox_unavailable"})
        return False

    inbox = vault / "inbox" / "muse"
    try:
        forbidden = pull.path_is_forbidden(inbox)
    except (OSError, ValueError):
        forbidden = True

    if forbidden:
        handler.reply(503, {"error": "inbox_unavailable"})
        return False

    for path in _inbox_paths(vault):
        if _unsafe_path(path, vault_resolved):
            handler.reply(503, {"error": "inbox_unavailable"})
            return False

    return True


def _match_pending(pending, task_id, digest):
    if not pending.is_dir():
        return None

    conflict_name = None
    for path in sorted(pending.iterdir()):
        if path.is_symlink():
            continue
        if not path.is_file() or path.name.startswith("."):
            continue

        try:
            existing = json.loads(path.read_bytes().decode("utf-8"))
        except ValueError:
            continue

        if not isinstance(existing, dict) or existing.get("task_id") != task_id:
            continue

        existing_digest = pull.sha256_text(pull.canonicalize(existing))
        if existing_digest == digest:
            return ("duplicate", path.name)
        conflict_name = path.name

    if conflict_name is not None:
        return ("conflict", conflict_name)
    return None


def handle_post(handler):
    if not muse_outbox._authorize_read(handler):
        return

    try:
        payload = muse_outbox._read_json_object(handler, MAX_INBOX_BODY)
    except muse_outbox.BodyError as exc:
        handler.reply(exc.status, exc.payload)
        return
    except muse_outbox.ValidationError as exc:
        handler.reply(422, exc.payload)
        return

    reason, normalized = pull.validate_payload(payload)
    if reason:
        handler.reply(400, {"error": reason})
        return

    try:
        guard_outbound(normalized, channel="muse_handoff")
    except OutboundBlocked as exc:
        handler.reply(
            400,
            {"error": "sensitive_content", "detail": muse_outbox._safe_message(exc)},
        )
        return

    vault_raw = getattr(handler.server, "vault", None)
    if not vault_raw:
        handler.reply(503, {"error": "inbox_unavailable"})
        return

    vault = Path(vault_raw)
    if not vault.is_dir():
        handler.reply(503, {"error": "inbox_unavailable"})
        return

    if not _paths_ok(handler, vault):
        return

    inbox = vault / "inbox" / "muse"
    pending = inbox / "pending"

    try:
        with pull.exclusive_lock(inbox, create=True):
            if not _paths_ok(handler, vault):
                return

            canonical = pull.canonicalize(normalized)
            digest = pull.sha256_text(canonical)
            task_id = normalized.get("task_id")

            match = _match_pending(pending, task_id, digest)
            if match is not None:
                kind, name = match
                if kind == "duplicate":
                    handler.reply(
                        200,
                        {
                            "ok": True,
                            "status": "duplicate",
                            "filename": name,
                            "sha256": digest[:12],
                        },
                    )
                else:
                    handler.reply(409, {"error": "task_id_conflict"})
                return

            name = Path(pull.allocate_name(inbox, datetime.now(timezone.utc), canonical)).name
            pull.stage_then_move(inbox, "pending", name, canonical)
            handler.reply(
                201,
                {
                    "ok": True,
                    "status": "accepted",
                    "filename": name,
                    "sha256": digest[:12],
                },
            )
    except (OSError, TypeError, pull.InboxError):
        handler.reply(503, {"error": "inbox_unavailable"})
