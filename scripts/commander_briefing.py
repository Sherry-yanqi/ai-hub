#!/usr/bin/env python3
"""指挥官简报只读投影。

只读取两份本地材料：工单登记 ``outputs/ticket_register.json`` 与脱敏简报
``outputs/redacted_briefings.json``。操作地图、升级计划、队列统计、报错摘要
仅在这两份材料里已经写入且 ``reviewed`` 为真时进入页面，否则记缺测。
本模块不打开上述原始文件，也不把人工登录核看写成已完成。
"""

from __future__ import annotations

import json
import re
from datetime import datetime
from typing import Any, Callable, Optional

TICKET_REL = "outputs/ticket_register.json"
BRIEFING_REL = "outputs/redacted_briefings.json"
TICKET_SCHEMA = "ticket_register_v1"
BRIEFING_SCHEMA = "redacted_briefings_v1"
MISSING = "缺测"
MAX_BYTES = 262144
MAX_ITEMS = 30
MAX_TEXT = 240
INCLUSION_KEYS = ("ops_map", "upgrade_plan", "queue_stats", "error_summary")
INCLUSION_LABELS = {
    "ops_map": "操作地图",
    "upgrade_plan": "升级计划",
    "queue_stats": "队列统计",
    "error_summary": "报错摘要",
}
SOURCE_NOTE = (
    "本页只读本地工单登记（outputs/ticket_register.json）与脱敏简报"
    "（outputs/redacted_briefings.json）。操作地图、升级计划、队列统计、报错摘要"
    "仅在已纳入这两类材料且经审定时展示，不直接读取原始来源；未纳入的记缺测。"
    "简报须先经脚本脱敏再经人工复核。人工登录核看尚未完成，接口返回不能代替肉眼核看。"
)
DATA_SOURCES = (
    "本地工单登记 outputs/ticket_register.json",
    "脱敏简报 outputs/redacted_briefings.json",
)

_CARD = re.compile(r"\d{13,19}")
_EMAIL = re.compile(r"[\w.+-]+@[\w.-]+\.[A-Za-z]{2,}")
_VALUE_LEAK = re.compile(r"(余额|卡号|尾号|证件号|订单号|保单|密码|令牌|secret|token|api[_-]?key)", re.IGNORECASE)
_URL = re.compile(r"https?://", re.IGNORECASE)
_LABEL = re.compile(r"^[A-Za-z0-9_\u4e00-\u9fff-]{1,32}$")
_REF = re.compile(r"^[A-Za-z0-9_./-]{1,120}$")
_TICKET_ID = re.compile(r"^[A-Za-z0-9_.:-]{1,64}$")
_TICKET_STATUS = re.compile(r"^[A-Za-z0-9_\u4e00-\u9fff-]{1,32}$")


def _extra_unsafe(text: str) -> bool:
    if _CARD.search(text) or _EMAIL.search(text) or _URL.search(text):
        return True
    if text.startswith("/") or "\\" in text or "/home/" in text or "/Users/" in text:
        return True
    if _VALUE_LEAK.search(text) and re.search(r"\d", text):
        return True
    return False


def _clean_text(value: Any, sensitive: Callable[[str], bool]) -> Optional[str]:
    if not isinstance(value, str):
        return None
    text = " ".join(value.split())
    if not text:
        return None
    if sensitive(text) or _extra_unsafe(text):
        return "[已脱敏]"
    if len(text) > MAX_TEXT:
        text = text[:MAX_TEXT]
    return text


def _clean_ref(value: Any, sensitive: Callable[[str], bool]) -> str:
    if not isinstance(value, str) or not _REF.fullmatch(value):
        return MISSING
    parts = value.split("/")
    if value.startswith("/") or ".." in parts or "" in parts:
        return MISSING
    if sensitive(value) or _extra_unsafe(value):
        return MISSING
    return value


def _load_doc(dash: Any, find: Callable[..., Any], rel: str, schema: str) -> Optional[dict]:
    try:
        path = find(dash, rel)
    except Exception:
        return None
    try:
        if path.is_symlink() or not path.is_file() or path.stat().st_size > MAX_BYTES:
            return None
        payload = json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return None
    if not isinstance(payload, dict) or payload.get("schema") != schema:
        return None
    return payload


def _stamp(value: Any, parse_time: Callable[[Any], Optional[datetime]]) -> Optional[datetime]:
    if isinstance(value, datetime):
        return value if value.tzinfo else None
    return parse_time(value)


def _lines(value: Any, sensitive: Callable[[str], bool]) -> list[str]:
    if not isinstance(value, list):
        return []
    out: list[str] = []
    for item in value:
        if len(out) >= MAX_ITEMS:
            break
        text = _clean_text(item, sensitive)
        if text:
            out.append(text)
    return out


def _evidence(value: Any, sensitive: Callable[[str], bool]) -> list[dict]:
    if not isinstance(value, list):
        return []
    out: list[dict] = []
    seen: set[tuple[str, str]] = set()
    for item in value:
        if len(out) >= MAX_ITEMS:
            break
        if not isinstance(item, dict):
            continue
        label = _clean_text(item.get("label"), sensitive)
        if not label or label == "[已脱敏]":
            continue
        ref = _clean_ref(item.get("ref"), sensitive)
        key = (label, ref)
        if key in seen:
            continue
        seen.add(key)
        out.append({"label": label, "ref": ref})
    return out


def _observations(
    source_name: str,
    doc: Optional[dict],
    parse_time: Callable[[Any], Optional[datetime]],
    iso_utc: Callable[[datetime], str],
    cn: Callable[[datetime], str],
    sensitive: Callable[[str], bool],
) -> list[dict]:
    if not isinstance(doc, dict):
        return []
    rows: list[dict] = []

    def add(label: str, raw: Any) -> None:
        if len(rows) >= MAX_ITEMS:
            return
        moment = _stamp(raw, parse_time)
        if moment is None:
            return
        safe_label = label if _LABEL.fullmatch(label) else None
        if safe_label is None:
            cleaned = _clean_text(label, sensitive)
            if not cleaned or cleaned == "[已脱敏]" or not _LABEL.fullmatch(cleaned):
                return
            safe_label = cleaned
        rows.append({
            "source": source_name,
            "label": safe_label,
            "at": iso_utc(moment),
            "at_cn": cn(moment),
        })

    add("生成时点", doc.get("generated_at"))
    observed = doc.get("source_observed_at")
    if isinstance(observed, dict):
        for key, raw in observed.items():
            if not isinstance(key, str):
                continue
            add(key, raw)
    return rows


def _inclusions_from(doc: Optional[dict], sensitive: Callable[[str], bool]) -> dict[str, str]:
    found = {key: MISSING for key in INCLUSION_KEYS}
    if not isinstance(doc, dict):
        return found
    block = doc.get("reviewed_inclusions")
    if not isinstance(block, dict):
        return found
    for key in INCLUSION_KEYS:
        item = block.get(key)
        if not isinstance(item, dict) or item.get("reviewed") is not True:
            continue
        text = _clean_text(item.get("text"), sensitive)
        if text and text != "[已脱敏]":
            found[key] = text
    return found


def _merge_inclusions(parts: list[dict[str, str]]) -> dict[str, str]:
    merged = {key: MISSING for key in INCLUSION_KEYS}
    for part in parts:
        for key in INCLUSION_KEYS:
            if merged[key] == MISSING and part.get(key) not in (None, "", MISSING):
                merged[key] = part[key]
    return merged


def _tickets(doc: Optional[dict], sensitive: Callable[[str], bool]) -> list[dict]:
    if not isinstance(doc, dict) or not isinstance(doc.get("tickets"), list):
        return []
    out: list[dict] = []
    for item in doc["tickets"]:
        if len(out) >= MAX_ITEMS:
            break
        if not isinstance(item, dict):
            continue
        raw_id = item.get("id")
        raw_status = item.get("status")
        ticket_id = raw_id if isinstance(raw_id, str) and _TICKET_ID.fullmatch(raw_id) else MISSING
        status = raw_status if isinstance(raw_status, str) and _TICKET_STATUS.fullmatch(raw_status) else MISSING
        title = _clean_text(item.get("title"), sensitive) or MISSING
        if ticket_id == MISSING and status == MISSING and title == MISSING:
            continue
        out.append({"id": ticket_id, "status": status, "title": title})
    return out


def _accepted_briefings(doc: Optional[dict]) -> tuple[list[dict], Optional[int]]:
    if not isinstance(doc, dict):
        return [], None
    items = doc.get("items")
    if not isinstance(items, list):
        return [], None
    kept: list[dict] = []
    dropped = 0
    for item in items:
        if not isinstance(item, dict):
            dropped += 1
            continue
        if item.get("script_redacted") is not True or item.get("human_reviewed") is not True:
            dropped += 1
            continue
        kept.append(item)
    return kept, dropped


def _latest(moments: list[datetime], iso_utc: Callable[[datetime], str], cn: Callable[[datetime], str]) -> tuple[Optional[str], Optional[str]]:
    if not moments:
        return None, None
    moment = max(moments)
    return iso_utc(moment), cn(moment)


def _markdown(view: dict) -> str:
    lines = [
        "# 指挥官简报",
        "",
        view["source_note"],
        "",
        f"- 生成时点：{view['generated_at_cn'] or view['generated_at'] or MISSING}",
        f"- 状态截点：{view['status_as_of_cn'] or view['status_as_of'] or MISSING}",
        "- 各来源观察时点：",
    ]
    observed = view["source_observed_at"]
    if not observed:
        lines.append(f"  - {MISSING}")
    else:
        for row in observed:
            lines.append(f"  - {row['source']} / {row['label']}：{row['at_cn'] or row['at']}")
    lines.append("- 证据索引：")
    if not view["evidence_index"]:
        lines.append(f"  - {MISSING}")
    else:
        for item in view["evidence_index"]:
            lines.append(f"  - {item['label']}（{item['ref']}）")
    lines.append("- 待批与禁区：")
    if not view["pending_and_forbidden"]:
        lines.append(f"  - {MISSING}")
    else:
        lines.extend(f"  - {item}" for item in view["pending_and_forbidden"])
    lines.append("- 下一步及缺口：")
    if not view["next_steps_and_gaps"]:
        lines.append(f"  - {MISSING}")
    else:
        lines.extend(f"  - {item}" for item in view["next_steps_and_gaps"])
    lines.append("- 工单状态：")
    if not view["tickets"] and not view["ticket_notes"]:
        lines.append(f"  - {MISSING}")
    for item in view["tickets"]:
        lines.append(f"  - {item['id']} {item['status']} {item['title']}")
    for note in view["ticket_notes"]:
        lines.append(f"  - {note}")
    for key in INCLUSION_KEYS:
        lines.append(f"- {INCLUSION_LABELS[key]}：{view['inclusions'][key]}")
    gates = view["gates"]
    dropped = gates["dropped_unreviewed"]
    dropped_text = MISSING if dropped is None else str(dropped)
    lines.extend([
        f"- 脱敏门槛：脚本{gates['script_redaction']}；人工复核{gates['human_review']}；未过门槛条数：{dropped_text}",
        f"- 人工登录核看：{view['human_check']}。{view['human_check_note']}",
        "",
    ])
    return "\n".join(lines)


def build_commander(
    dash: Any,
    now: datetime,
    *,
    find: Callable[..., Any],
    parse_time: Callable[[Any], Optional[datetime]],
    iso_utc: Callable[[datetime], str],
    cn: Callable[[datetime], str],
    sensitive: Callable[[str], bool],
) -> dict:
    """投影指挥官简报。不读取工单与脱敏简报以外的文件。"""
    register = _load_doc(dash, find, TICKET_REL, TICKET_SCHEMA)
    briefings = _load_doc(dash, find, BRIEFING_REL, BRIEFING_SCHEMA)
    accepted, dropped = _accepted_briefings(briefings)

    moments: list[datetime] = []
    for doc in [register, *accepted]:
        if not isinstance(doc, dict):
            continue
        moment = _stamp(doc.get("status_as_of"), parse_time)
        if moment is not None:
            moments.append(moment)
    status_as_of, status_as_of_cn = _latest(moments, iso_utc, cn)

    observed: list[dict] = []
    observed.extend(_observations("工单登记", register, parse_time, iso_utc, cn, sensitive))
    for item in accepted:
        observed.extend(_observations("脱敏简报", item, parse_time, iso_utc, cn, sensitive))
    observed = observed[:MAX_ITEMS]

    evidence = _evidence(None if register is None else register.get("evidence_index"), sensitive)
    seen = {(item["label"], item["ref"]) for item in evidence}
    for item in accepted:
        for row in _evidence(item.get("evidence_index"), sensitive):
            key = (row["label"], row["ref"])
            if key in seen or len(evidence) >= MAX_ITEMS:
                continue
            seen.add(key)
            evidence.append(row)

    pending = _lines(None if register is None else register.get("pending_and_forbidden"), sensitive)
    gaps = _lines(None if register is None else register.get("next_steps_and_gaps"), sensitive)
    for item in accepted:
        for line in _lines(item.get("pending_and_forbidden"), sensitive):
            if line not in pending and len(pending) < MAX_ITEMS:
                pending.append(line)
        for line in _lines(item.get("next_steps_and_gaps"), sensitive):
            if line not in gaps and len(gaps) < MAX_ITEMS:
                gaps.append(line)

    notes: list[str] = []
    for item in accepted:
        text = _clean_text(item.get("ticket_status_note"), sensitive)
        if text and text not in notes and len(notes) < MAX_ITEMS:
            notes.append(text)

    inclusion_parts = [_inclusions_from(register, sensitive)]
    inclusion_parts.extend(_inclusions_from(item, sensitive) for item in accepted)
    inclusions = _merge_inclusions(inclusion_parts)

    generated_at = iso_utc(now)
    generated_at_cn = cn(now)
    view = {
        "source_note": SOURCE_NOTE,
        "data_sources": list(DATA_SOURCES),
        "generated_at": generated_at,
        "generated_at_cn": generated_at_cn,
        "status_as_of": status_as_of,
        "status_as_of_cn": status_as_of_cn,
        "source_observed_at": observed,
        "evidence_index": evidence,
        "pending_and_forbidden": pending,
        "next_steps_and_gaps": gaps,
        "tickets": _tickets(register, sensitive),
        "ticket_notes": notes,
        "inclusions": inclusions,
        "gates": {
            "script_redaction": "已执行",
            "human_review": "已通过" if accepted else "未通过",
            "dropped_unreviewed": dropped,
        },
        "human_check": "未完成",
        "human_check_note": "人工登录核看须由授权人在驾驶舱肉眼完成，本接口不能代替。",
    }
    view["markdown"] = _markdown(view)
    return view
