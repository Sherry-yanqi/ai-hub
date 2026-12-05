"""Adapter around model_routing.gate. No network requests."""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Dict, Optional


class ModelGateDenied(Exception):
    """Raised when a model request is denied by the gate or quota registry."""


def check_model_request(
    task_type: str,
    ledger: Any = None,
    *,
    human_confirm_deepseek: bool = False,
    policy: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Call model_routing.gate and normalize the result.

    Returns ``{"ok": bool, "decision": str, "reason": str, "exit_code": int|None, "raw": dict|None}``.
    """
    out: Dict[str, Any] = {
        "ok": False,
        "decision": "stop",
        "reason": "",
        "exit_code": None,
        "raw": None,
    }
    try:
        import model_routing

        result = model_routing.gate(
            task_type,
            ledger,
            human_confirm_deepseek=human_confirm_deepseek,
            policy=policy,
        )
        out["raw"] = result if isinstance(result, dict) else None
        if not isinstance(result, dict):
            out["reason"] = "gate_returned_non_dict"
            return out
        decision = str(result.get("decision") or "stop")
        allowed = bool(result.get("allowed")) and decision == "proceed"
        out.update(
            {
                "ok": allowed,
                "decision": decision,
                "reason": str(result.get("reason") or result.get("message") or ""),
                "exit_code": result.get("exit_code"),
            }
        )
    except Exception as exc:  # noqa: BLE001 — gate failures must fail closed
        out["reason"] = f"gate_error:{type(exc).__name__}"
        out["exit_code"] = 1
    return out


def assert_gate_or_raise(
    task_type: str,
    ledger: Any = None,
    *,
    human_confirm_deepseek: bool = False,
    policy: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    result = check_model_request(
        task_type,
        ledger,
        human_confirm_deepseek=human_confirm_deepseek,
        policy=policy,
    )
    if not result.get("ok"):
        raise ModelGateDenied(result.get("reason") or result.get("decision") or "denied")
    return result


def load_quota_registry(path: Optional[str | Path] = None) -> Dict[str, Any]:
    """Load quota provider registry; refuse auto_routing.enabled=true."""
    if path is None:
        path = Path(__file__).resolve().parents[1] / "config" / "quota_provider_registry.json"
    target = Path(path)
    if not target.exists():
        # Missing registry in CI fixtures: treat as empty, not a host failure.
        return {}
    try:
        data = json.loads(target.read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError) as exc:
        raise ModelGateDenied(f"quota_registry_unreadable:{exc}") from exc
    if not isinstance(data, dict):
        raise ModelGateDenied("quota_registry_invalid")
    auto = data.get("auto_routing") if isinstance(data.get("auto_routing"), dict) else {}
    if auto.get("enabled") is True:
        raise ModelGateDenied("auto_routing_enabled_forbidden")
    return data
