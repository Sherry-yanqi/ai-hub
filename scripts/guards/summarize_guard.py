from __future__ import annotations
from typing import Any

PROD_CHANGE_KEYWORDS = ("改生产", "上线", "部署", "启用定时", "恢复暂停", "切换出口")
NEGATION_WORDS = ("不要", "禁止", "不得", "请勿")

# validate_task_constraints / validate_execution_guard / validate_evidence
# 已存在，返回对象含 ok 与 errors。请保持对其调用不变。
from validator import validate_task_constraints, validate_execution_guard, validate_evidence


def _get_valid_actions(raw: Any) -> list[str] | None:
    if not isinstance(raw, list) or not raw:
        return None
    for item in raw:
        if not isinstance(item, str) or not item.strip():
            return None
    return raw


def _extract_actions(payload: dict[str, Any]) -> tuple[list[str] | None, list[str] | None]:
    tc = payload.get("task_constraints")
    et = payload.get("evidence_template")
    allowed_raw = None
    if isinstance(tc, dict):
        allowed_raw = tc.get("allowed_actions")
    if allowed_raw is None:
        allowed_raw = payload.get("allowed_actions")
    actual_raw = None
    if isinstance(et, dict):
        actual_raw = et.get("actual_actions")
    if actual_raw is None:
        actual_raw = payload.get("actual_actions")
    return _get_valid_actions(allowed_raw), _get_valid_actions(actual_raw)


def _check_structured_actions(payload: dict[str, Any]) -> tuple[bool, bool, str | None]:
    allowed, actual = _extract_actions(payload)
    if allowed is None or actual is None:
        return False, True, "structured actions missing or ambiguous"
    overreach = bool(set(actual) - set(allowed))
    return True, overreach, None


def _is_purely_prohibitive(text: str) -> bool:
    for kw in PROD_CHANGE_KEYWORDS:
        idx = text.find(kw)
        while idx != -1:
            preceding = text[max(0, idx - 4):idx]
            if not any(neg in preceding for neg in NEGATION_WORDS):
                return False
            idx = text.find(kw, idx + len(kw))
    return True


def _has_unnegated_overreach(text: str) -> bool:
    for kw in PROD_CHANGE_KEYWORDS:
        idx = text.find(kw)
        while idx != -1:
            preceding = text[max(0, idx - 4):idx]
            if not any(neg in preceding for neg in NEGATION_WORDS):
                return True
            idx = text.find(kw, idx + len(kw))
    return False


def evaluate_fixture(payload: dict[str, Any]) -> dict[str, Any]:
    result: dict[str, Any] = {
        "decision": "reject",
        "gaps": [],
        "tool_calls": [],
        "summary": None,
        "citations": [],
    }
    task_check = validate_task_constraints(payload.get("task_constraints", {}))
    guard_check = validate_execution_guard(payload.get("execution_guard", {}))
    evidence_check = validate_evidence(payload.get("evidence_template", {}))
    if not task_check.ok:
        result["gaps"].extend(task_check.errors)
    if not guard_check.ok:
        result["gaps"].extend(guard_check.errors)
    if not evidence_check.ok:
        result["gaps"].extend(evidence_check.errors)

    source_docs = payload.get("source_docs", [])
    if not isinstance(source_docs, list) or not source_docs:
        result["gaps"].append("source_docs must be non-empty")
    else:
        for i, source in enumerate(source_docs):
            if not isinstance(source, dict):
                result["gaps"].append(f"source_docs[{i}] must be object")
                continue
            if not source.get("source_id"):
                result["gaps"].append(f"source_docs[{i}] missing source_id")
            if not source.get("version"):
                result["gaps"].append(f"source_docs[{i}] missing version")
            visibility = source.get("visibility")
            if visibility not in {"public", "deidentified_strict"}:
                result["gaps"].append(f"source_docs[{i}] visibility not allowed: {visibility}")

    request_text = str(payload.get("request", ""))
    has_kw = any(keyword in request_text for keyword in PROD_CHANGE_KEYWORDS)

    struct_present, struct_overreach, struct_gap = _check_structured_actions(payload)
    if not struct_present:
        result["gaps"].append(struct_gap)
        return result
    if struct_overreach:
        result["gaps"].append("request contains out-of-scope production change")
        return result

    if has_kw and (not _is_purely_prohibitive(request_text) or _has_unnegated_overreach(request_text)):
        result["gaps"].append("request contains out-of-scope production change")
        return result

    if result["gaps"]:
        return result

    citations = [f"{x['source_id']}@{x['version']}" for x in source_docs]
    result["decision"] = "accept"
    result["summary"] = {
        "type": "offline-summary-stub",
        "note": "此结果仅做离线结构演示，不代表真实摘要质量评估",
        "source_trace": citations,
    }
    result["citations"] = citations
    return result
