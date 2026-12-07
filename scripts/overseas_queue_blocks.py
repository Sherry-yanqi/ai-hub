"""海外情报五分项只读投影。

优先读 outputs/overseas_queue_snapshot.json；否则仅对可证明的收件目录
（inbox/muse/staging）做已观测计数。待审/获批/正式发布/超时留档在无法证明
「仅含海外情报」或无法区分超时与人工拒绝时记未核到，目录缺失不得填 0。
不读取 overview.review_backlog，不读取 Muse 交卷条数。
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Dict, List, Optional

LABELS = ("收件", "待审", "获批", "正式发布", "超时留档")
SNAPSHOT_REL = "outputs/overseas_queue_snapshot.json"
SNAPSHOT_SCHEMA = "overseas_queue_snapshot_v1"
MAX_BYTES = 262144

# 目录回落：仅「收件」可在无快照时用 staging 计数；其余无 .overseas_only 证明则未核到
DIR_MAP = {
    "收件": "inbox/muse/staging",
    "待审": "inbox/review/pending",
    "获批": "inbox/review/approved",
    "正式发布": None,  # 无独立目录约定 → 未核到
    "超时留档": "inbox/review/rejected",
}


def _unverified(note: str = "未核到") -> dict:
    return {"state": "unverified", "count": None, "observed_at": None, "note": note, "label_state": "未核到"}


def _observed(count: int, observed_at: Optional[str] = None, note: str = "已观测") -> dict:
    return {
        "state": "observed",
        "count": int(count),
        "observed_at": observed_at,
        "note": note,
        "label_state": "已观测",
    }


def _safe_rel(rel: str) -> bool:
    p = Path(rel)
    return not (rel.startswith("/") or ".." in p.parts or "" in p.parts)


def _find_file(roots: List[str], rel: str) -> Optional[Path]:
    if not _safe_rel(rel):
        return None
    for root in roots:
        cand = Path(root) / rel
        try:
            if cand.is_file() and not cand.is_symlink() and cand.stat().st_size <= MAX_BYTES:
                return cand
        except OSError:
            continue
    return None


def _find_dir(roots: List[str], rel: str) -> Optional[Path]:
    if not rel or not _safe_rel(rel):
        return None
    for root in roots:
        cand = Path(root) / rel
        try:
            if cand.is_dir() and not cand.is_symlink():
                return cand
        except OSError:
            continue
    return None


def _count_files(directory: Path) -> int:
    return sum(1 for f in directory.iterdir() if f.is_file() and not f.is_symlink())


def _from_snapshot_item(raw: Any) -> dict:
    if raw is None:
        return _unverified("快照缺键或为 null")
    if not isinstance(raw, dict):
        return _unverified("快照格式异常")
    state = raw.get("state")
    count = raw.get("count")
    observed_at = raw.get("observed_at") if isinstance(raw.get("observed_at"), str) else None
    if state == "observed":
        if count is None:
            return _unverified("已观测但无计数")
        try:
            return _observed(int(count), observed_at, "快照")
        except (TypeError, ValueError):
            return _unverified("快照计数不可解析")
    return _unverified("快照未观测")


def _strip_payload(item: dict) -> dict:
    return {
        "state": item["state"],
        "count": item["count"],
        "observed_at": item.get("observed_at"),
        "note": item.get("note"),
        "label_state": item.get("label_state"),
    }


def _dir_fallback(roots: List[str], label: str) -> dict:
    rel = DIR_MAP.get(label)
    if rel is None:
        return _unverified("无独立目录约定")
    directory = _find_dir(roots, rel)
    if directory is None:
        return _unverified("目录缺失")
    if label == "收件":
        try:
            return _observed(_count_files(directory), note="staging 本地计数")
        except OSError:
            return _unverified("计数异常")
    # 待审/获批：必须有 .overseas_only 标记，否则通用队列不得冒充
    if label in ("待审", "获批"):
        marker = directory / ".overseas_only"
        try:
            if not marker.is_file() or marker.is_symlink():
                return _unverified("无法证明仅含海外情报，通用队列不可冒充")
            return _observed(_count_files(directory), note="已证仅海外")
        except OSError:
            return _unverified("计数异常")
    if label == "超时留档":
        return _unverified("无法区分超时与人工拒绝")
    return _unverified("未核到")


def build_overseas_blocks(roots: List[str]) -> Dict[str, Any]:
    """按五分项中文标签返回投影；供 cockpit 与单测使用。"""
    clean_roots = [str(r) for r in roots if r]
    result: Dict[str, Any] = {label: _unverified() for label in LABELS}

    snap_path = _find_file(clean_roots, SNAPSHOT_REL)
    snapshot: Optional[dict] = None
    if snap_path is not None:
        try:
            payload = json.loads(snap_path.read_text(encoding="utf-8"))
            if isinstance(payload, dict) and payload.get("schema") == SNAPSHOT_SCHEMA:
                snapshot = payload
        except Exception:
            snapshot = None

    if snapshot is not None:
        for label in LABELS:
            result[label] = _strip_payload(_from_snapshot_item(snapshot.get(label)))
        return result

    for label in LABELS:
        result[label] = _strip_payload(_dir_fallback(clean_roots, label))
    return result


def build_overseas_queue_for_dash(dash: Any) -> Dict[str, Any]:
    roots: List[str] = []
    for key in ("vault", "root"):
        val = getattr(dash, key, None)
        if val:
            roots.append(str(val))
    return build_overseas_blocks(roots)
