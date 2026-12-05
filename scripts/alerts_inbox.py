"""Alerts inbox management with four-state lifecycle and atomic writes."""

import json
import os
import tempfile
from pathlib import Path
from typing import Any, Dict, List, Optional

DEFAULT_INBOX_REL = "var/alerts/inbox.json"
ENV_KEY = "AI_HUB_ALERTS_INBOX"
VALID_STATES = {"unacknowledged", "acknowledged", "resolved", "exempted"}


class AlertsInboxError(Exception):
    """Raised when inbox data is corrupted or fails validation."""


def _inbox_path() -> Path:
    env = os.environ.get(ENV_KEY)
    if env:
        return Path(env)
    repo_root = Path(__file__).resolve().parent.parent
    return repo_root / DEFAULT_INBOX_REL


def inbox_path() -> Path:
    """Public alias for the resolved inbox path."""
    return _inbox_path()


def validate_inbox(data: Any) -> None:
    """Validate the inbox schema.

    Rules:
    - data must be a dict with ``schema`` == 1 and ``alerts`` as list.
    - Each alert must contain ``status`` in VALID_STATES.
    - ``resolved`` alerts require a ``resolution`` dict with keys
      ``record_id`` (str) and ``reviewed`` (bool).
    - ``exempted`` alerts require an ``exemption`` dict with keys
      ``approved_by`` (str), ``scope`` (str), ``expires_at`` (str).
    """
    if not isinstance(data, dict):
        raise AlertsInboxError("Inbox root must be a dict")
    if data.get("schema") != 1:
        raise AlertsInboxError("Unsupported or missing schema version")
    alerts = data.get("alerts")
    if not isinstance(alerts, list):
        raise AlertsInboxError("'alerts' must be a list")

    for idx, alert in enumerate(alerts):
        if not isinstance(alert, dict):
            raise AlertsInboxError(f"Alert at index {idx} is not a dict")
        status = alert.get("status")
        if status not in VALID_STATES:
            raise AlertsInboxError(
                f"Alert {idx}: invalid status '{status}'"
            )
        if status == "resolved":
            res = alert.get("resolution")
            if not isinstance(res, dict):
                raise AlertsInboxError(
                    f"Alert {idx}: resolved requires 'resolution' dict"
                )
            if "record_id" not in res or "reviewed" not in res:
                raise AlertsInboxError(
                    f"Alert {idx}: resolution missing record_id/reviewed"
                )
        if status == "exempted":
            ex = alert.get("exemption")
            if not isinstance(ex, dict):
                raise AlertsInboxError(
                    f"Alert {idx}: exempted requires 'exemption' dict"
                )
            for key in ("approved_by", "scope", "expires_at"):
                if key not in ex:
                    raise AlertsInboxError(
                        f"Alert {idx}: exemption missing '{key}'"
                    )


def load_inbox(path: Optional[Path] = None) -> Dict[str, Any]:
    """Load the alerts inbox from *path* (defaults to env / repo path).

    Returns the default skeleton when the file does not exist.
    Raises :class:`AlertsInboxError` on corruption or validation failure.
    """
    target = Path(path) if path else _inbox_path()
    if not target.exists():
        return {"schema": 1, "alerts": []}
    try:
        raw = target.read_text(encoding="utf-8")
        data = json.loads(raw)
    except (json.JSONDecodeError, OSError) as exc:
        raise AlertsInboxError(f"Failed to read inbox: {exc}") from exc
    validate_inbox(data)
    return data


def unresolved_alerts(inbox: Dict[str, Any]) -> List[Dict[str, Any]]:
    """Return alerts that are still considered unresolved.

    An alert is unresolved when:
    - status is ``unacknowledged`` or ``acknowledged``, **or**
    - status is ``resolved`` but the ``resolution`` dict is missing, or
    - status is ``exempted`` but the ``exemption`` dict is missing.
    """
    result: List[Dict[str, Any]] = []
    for alert in inbox.get("alerts", []):
        status = alert.get("status")
        if status in ("unacknowledged", "acknowledged"):
            result.append(alert)
        elif status == "resolved" and not isinstance(alert.get("resolution"), dict):
            result.append(alert)
        elif status == "exempted" and not isinstance(alert.get("exemption"), dict):
            result.append(alert)
    return result


def append_alert(alert: Dict[str, Any], path: Optional[Path] = None) -> Path:
    """Append *alert* to the inbox using an atomic write.

    Returns the :class:`~pathlib.Path` of the written file.
    """
    target = Path(path) if path else _inbox_path()
    target.parent.mkdir(parents=True, exist_ok=True)

    # Load existing or start fresh
    try:
        data = load_inbox(target)
    except AlertsInboxError:
        data = {"schema": 1, "alerts": []}

    data["alerts"].append(alert)
    validate_inbox(data)

    payload = json.dumps(data, ensure_ascii=False, indent=2)

    # Atomic write via temp file + rename
    fd, tmp_name = tempfile.mkstemp(
        dir=str(target.parent), prefix=".inbox_", suffix=".tmp"
    )
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(payload)
            fh.flush()
            os.fsync(fh.fileno())
        Path(tmp_name).replace(target)
    except BaseException:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise
    return target
