#!/usr/bin/env python3
"""离线投影：从指挥官底座相对约定生成 outputs/ticket_register.json。

不访问网络；不写绝对主机路径进产物；不改 crontab/Caddy/密钥。
优先读取 tickets/TICKET-REGISTER.md 的「状态」列；若无 MD，再从
views/STATUS-VIEW.json 的下一步/阻塞推导短状态（该 JSON 无「状态」字段）。
"""

from __future__ import annotations

import json
import os
import sys
from datetime import datetime, timezone
from pathlib import Path

TICKET_SCHEMA = "ticket_register_v1"
OUTPUT = Path("outputs") / "ticket_register.json"


def _safe_rel(path: Path) -> bool:
    return not path.is_absolute() and ".." not in path.parts


def _short_status(text: str) -> str:
    raw = " ".join(str(text or "").split())
    if not raw:
        return "缺测"
    if raw.startswith("完成"):
        return "完成"
    if "待验收" in raw[:16]:
        return "待验收"
    if raw.startswith("执行中"):
        return "执行中"
    return raw[:32]


def parse_md(path: Path) -> list:
    tickets = []
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except Exception as exc:
        print(f"[WARN] {path}: {exc}", file=sys.stderr)
        return tickets
    headers = []
    start = None
    for i, line in enumerate(lines):
        if "|" in line and "编号" in line and "状态" in line:
            headers = [h.strip() for h in line.split("|") if h.strip()]
            start = i
            break
    if start is None:
        return tickets
    for line in lines[start + 1 :]:
        if not line.strip() or set(line.replace("|", "").strip()) <= {"-", ":"}:
            continue
        cols = [c.strip() for c in line.split("|")]
        if cols and cols[0] == "":
            cols = cols[1:]
        if cols and cols[-1] == "":
            cols = cols[:-1]
        if len(cols) < len(headers):
            continue
        row = dict(zip(headers, cols[: len(headers)]))
        tid = row.get("编号", "").strip()
        if not tid:
            continue
        tickets.append({
            "id": tid,
            "status": _short_status(row.get("状态", "")),
            "title": row.get("标题", "") or "缺测",
        })
    return tickets


def parse_view(path: Path) -> list:
    tickets = []
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except Exception as exc:
        print(f"[WARN] {path}: {exc}", file=sys.stderr)
        return tickets
    if not isinstance(data, list):
        return tickets
    for item in data:
        if not isinstance(item, dict):
            continue
        tid = str(item.get("编号", "")).strip()
        if not tid:
            continue
        status = _short_status(item.get("阻塞") or item.get("下一步") or "")
        tickets.append({
            "id": tid,
            "status": status,
            "title": str(item.get("脱敏标题") or "缺测"),
        })
    return tickets


def main() -> int:
    now = datetime.now(timezone.utc).isoformat(timespec="seconds")
    env_rel = os.environ.get("COMMANDER_BASE_REL", "").strip()
    candidates = []
    if env_rel:
        candidates.append(Path(env_rel))
    candidates.extend([Path("commander-base"), Path("outputs/commander-base")])

    found = None
    for cand in candidates:
        if not _safe_rel(cand):
            continue
        if cand.is_dir() and not cand.is_symlink():
            found = cand
            break

    tickets = []
    evidence = []
    if found is not None:
        md = found / "tickets" / "TICKET-REGISTER.md"
        view = found / "views" / "STATUS-VIEW.json"
        if md.is_file() and not md.is_symlink():
            tickets = parse_md(md)
            if tickets:
                evidence.append({"label": "工单登记", "ref": (found / "tickets" / "TICKET-REGISTER.md").as_posix()})
        if not tickets and view.is_file() and not view.is_symlink():
            tickets = parse_view(view)
            if tickets:
                evidence.append({"label": "状态视图", "ref": (found / "views" / "STATUS-VIEW.json").as_posix()})

    payload = {
        "schema": TICKET_SCHEMA,
        "generated_at": now,
        "status_as_of": now,
        "source_observed_at": {"底座投影": now},
        "evidence_index": evidence,
        "pending_and_forbidden": ["试点工单不可关单", "人工登录核看未完成"],
        "next_steps_and_gaps": [
            "脱敏简报须脚本脱敏且人工复核通过后才可展示正文",
            "human_check 保持未完成",
        ],
        "tickets": tickets,
        "reviewed_inclusions": {},
    }
    OUTPUT.parent.mkdir(parents=True, exist_ok=True)
    OUTPUT.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(f"[INFO] projected {len(tickets)} tickets -> {OUTPUT.as_posix()}")
    print("[INFO] 将此文件只读放到 ECS vault/outputs/；缺文件时页面记缺测。")
    print("[INFO] 合并后须另获权再重启驾驶舱接口；本投影脚本不执行重启。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
