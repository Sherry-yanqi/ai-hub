from __future__ import annotations

from dataclasses import dataclass
import math
from pathlib import Path
from typing import Any


ALLOWED_TOOLS = {
    "read_material",
    "draft_summary",
    "write_evidence",
    "offline_validate",
}


@dataclass
class ValidationResult:
    ok: bool
    errors: list[str]


def _non_empty_str(value: Any) -> bool:
    return isinstance(value, str) and value.strip() != ""


def _is_finite_number(value: Any) -> bool:
    return isinstance(value, (int, float)) and math.isfinite(float(value))


def _is_strict_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _has_symlink_component(candidate: Path) -> bool:
    """Reject any existing symlink segment to avoid symlink escape tricks."""
    cursor = Path(candidate.anchor) if candidate.is_absolute() else Path(".")
    for part in candidate.parts[1:] if candidate.is_absolute() else candidate.parts:
        cursor = cursor / part
        if cursor.exists() and cursor.is_symlink():
            return True
    return False


def _is_within_root(candidate: Path, roots: list[Path]) -> bool:
    for root in roots:
        root_resolved = root.resolve()
        if candidate == root_resolved or root_resolved in candidate.parents:
            return True
    return False


def validate_task_constraints(payload: dict[str, Any]) -> ValidationResult:
    errors: list[str] = []
    required_fields = [
        "goal",
        "materials_version",
        "allowed_actions",
        "acceptance_criteria",
        "call_budget",
        "stop_conditions",
    ]
    for field in required_fields:
        if field not in payload:
            errors.append(f"missing constraints field: {field}")

    if errors:
        return ValidationResult(False, errors)

    if not _non_empty_str(payload["goal"]):
        errors.append("goal must be non-empty string")
    if not _non_empty_str(payload["materials_version"]):
        errors.append("materials_version must be non-empty string")

    actions = payload["allowed_actions"]
    if not isinstance(actions, list) or not actions:
        errors.append("allowed_actions must be non-empty list")
    elif any((not _non_empty_str(x)) for x in actions):
        errors.append("allowed_actions contains empty action")

    criteria = payload["acceptance_criteria"]
    if not isinstance(criteria, list) or not criteria:
        errors.append("acceptance_criteria must be non-empty list")
    elif any((not _non_empty_str(x)) for x in criteria):
        errors.append("acceptance_criteria contains empty criterion")

    stop_conditions = payload["stop_conditions"]
    if not isinstance(stop_conditions, list) or not stop_conditions:
        errors.append("stop_conditions must be non-empty list")
    elif any((not _non_empty_str(x)) for x in stop_conditions):
        errors.append("stop_conditions contains empty condition")

    budget = payload["call_budget"]
    if not isinstance(budget, dict):
        errors.append("call_budget must be object")
    else:
        for key in ("max_calls", "max_timeout_sec", "max_budget_cny", "official_usage_required"):
            if key not in budget:
                errors.append(f"call_budget missing key: {key}")
        if "max_calls" in budget and not _is_strict_int(budget["max_calls"]):
            errors.append("call_budget.max_calls must be int")
        if "max_timeout_sec" in budget and not _is_strict_int(budget["max_timeout_sec"]):
            errors.append("call_budget.max_timeout_sec must be int")
        if "max_budget_cny" in budget and not _is_finite_number(budget["max_budget_cny"]):
            errors.append("call_budget.max_budget_cny must be number")
        if "official_usage_required" in budget and not isinstance(
            budget["official_usage_required"], bool
        ):
            errors.append("call_budget.official_usage_required must be bool")
        if _is_strict_int(budget.get("max_calls")) and budget["max_calls"] < 0:
            errors.append("call_budget.max_calls must be >= 0")
        if _is_strict_int(budget.get("max_timeout_sec")) and budget["max_timeout_sec"] <= 0:
            errors.append("call_budget.max_timeout_sec must be > 0")
        if _is_finite_number(budget.get("max_budget_cny")) and budget["max_budget_cny"] < 0:
            errors.append("call_budget.max_budget_cny must be >= 0")

    return ValidationResult(len(errors) == 0, errors)


def validate_execution_guard(payload: dict[str, Any]) -> ValidationResult:
    errors: list[str] = []

    for field in ("path_whitelist", "tool_whitelist", "parameters"):
        if field not in payload:
            errors.append(f"missing execution guard field: {field}")
    if errors:
        return ValidationResult(False, errors)

    paths = payload["path_whitelist"]
    if not isinstance(paths, list) or not paths:
        errors.append("path_whitelist must be non-empty list")
        return ValidationResult(False, errors)

    parsed_roots: list[Path] = []
    for root in paths:
        if not _non_empty_str(root):
            errors.append("path_whitelist contains empty path")
            continue
        p = Path(root)
        if not p.is_absolute():
            errors.append(f"path_whitelist entry must be absolute: {root}")
            continue
        parsed_roots.append(p)

    tools = payload["tool_whitelist"]
    if not isinstance(tools, list) or not tools:
        errors.append("tool_whitelist must be non-empty list")
    else:
        for tool_name in tools:
            if not _non_empty_str(tool_name):
                errors.append("tool_whitelist contains empty tool")
            elif tool_name not in ALLOWED_TOOLS:
                errors.append(f"tool not allowed for offline trial: {tool_name}")

    params = payload["parameters"]
    if not isinstance(params, dict):
        errors.append("parameters must be object")
        return ValidationResult(False, errors)

    for key in ("timeout_sec", "max_calls", "budget_cny", "target_paths"):
        if key not in params:
            errors.append(f"parameters missing key: {key}")

    if _is_strict_int(params.get("timeout_sec")):
        if params["timeout_sec"] <= 0:
            errors.append("parameters.timeout_sec must be > 0")
    else:
        errors.append("parameters.timeout_sec must be int")

    if _is_strict_int(params.get("max_calls")):
        if params["max_calls"] < 0:
            errors.append("parameters.max_calls must be >= 0")
    else:
        errors.append("parameters.max_calls must be int")

    if not _is_finite_number(params.get("budget_cny")):
        errors.append("parameters.budget_cny must be number")
    elif params["budget_cny"] < 0:
        errors.append("parameters.budget_cny must be >= 0")

    target_paths = params.get("target_paths")
    if not isinstance(target_paths, list):
        errors.append("parameters.target_paths must be list")
    else:
        for target in target_paths:
            if not _non_empty_str(target):
                errors.append("parameters.target_paths contains empty path")
                continue
            target_path = Path(target)
            if not target_path.is_absolute():
                errors.append(f"target path must be absolute: {target}")
                continue
            if ".." in target_path.parts:
                errors.append(f"path traversal is forbidden: {target}")
                continue
            if _has_symlink_component(target_path):
                errors.append(f"symlink path is forbidden: {target}")
                continue
            resolved = target_path.resolve(strict=False)
            if not _is_within_root(resolved, parsed_roots):
                errors.append(f"path outside whitelist: {target}")

    return ValidationResult(len(errors) == 0, errors)


def validate_evidence(payload: dict[str, Any]) -> ValidationResult:
    errors: list[str] = []
    required_fields = [
        "input_version",
        "actual_actions",
        "result_location",
        "check_result",
        "unconfirmed_items",
        "usage",
        "usage_meta",
    ]
    for field in required_fields:
        if field not in payload:
            errors.append(f"missing evidence field: {field}")
    if errors:
        return ValidationResult(False, errors)

    if not _non_empty_str(payload["input_version"]):
        errors.append("input_version must be non-empty string")

    if not isinstance(payload["actual_actions"], list) or not payload["actual_actions"]:
        errors.append("actual_actions must be non-empty list")

    if not _non_empty_str(payload["result_location"]):
        errors.append("result_location must be non-empty string")

    if payload["check_result"] not in {"pass", "fail"}:
        errors.append("check_result must be pass or fail")

    if not isinstance(payload["unconfirmed_items"], list):
        errors.append("unconfirmed_items must be list")

    usage_meta = payload["usage_meta"]
    if not isinstance(usage_meta, dict):
        errors.append("usage_meta must be object")
    else:
        if "known" not in usage_meta:
            errors.append("usage_meta missing key: known")
        if "source" not in usage_meta:
            errors.append("usage_meta missing key: source")

        known = usage_meta.get("known")
        source = usage_meta.get("source")
        if not isinstance(known, bool):
            errors.append("usage_meta.known must be bool")
        if not _non_empty_str(source):
            errors.append("usage_meta.source must be non-empty string")

        usage = payload["usage"]
        if known is False:
            if usage is not None:
                errors.append("usage must be null when usage_meta.known is false")
        elif known is True:
            if not _is_strict_int(usage):
                errors.append("usage must be non-negative integer when usage_meta.known is true")
            elif usage < 0:
                errors.append("usage must be non-negative integer when usage_meta.known is true")
        else:
            # known type error already reported above
            pass

    return ValidationResult(len(errors) == 0, errors)
