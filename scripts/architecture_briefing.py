#!/usr/bin/env python3
"""Machine-generated architecture briefing from cited sources.

The briefing quotes redline bullets from the two AGENTS.md files. It does not
restate them as a second architecture document. Public merged pull requests
come from the unauthenticated GitHub API for this public repository only.
"""

from __future__ import annotations

import os
import re
import subprocess
from datetime import datetime, timezone
from pathlib import Path

if __package__:
    from .collect_status import SAFETY_SUMMARY_KEYS, present_public_summary
    from .repo_profile import public_github_json
    from .guards.outbound_guard import guard_outbound
else:
    try:
        from collect_status import SAFETY_SUMMARY_KEYS, present_public_summary
        from repo_profile import public_github_json
        from guards.outbound_guard import guard_outbound
    except ImportError:  # repo-root import of scripts.architecture_briefing
        from scripts.collect_status import SAFETY_SUMMARY_KEYS, present_public_summary
        from scripts.repo_profile import public_github_json
        from scripts.guards.outbound_guard import guard_outbound

PUBLIC_REPOSITORY = "Sherry-yanqi/ai-hub"
HUB_AGENTS = "ai-hub/AGENTS.md"
PEER_AGENTS = "investment-research-system/AGENTS.md"
PEER_DIRECTORY = "investment-research-system"
ARCHIVE_PATH = "context/my_architecture.md"
ARCHIVE_NOTE = "context/my_architecture.md 是历史档案，可能落后，不是当前架构。"
PRIVACY_STATEMENT = "本简报不包含雇主资料、密钥和原始日志。"
COPY_LIMIT = 3500
COPY_NOTE = "…（已按字数上限截断）"
BULLET_LIMIT = 8
BULLET_CHARS = 240
HEADING_RE = re.compile(r"^(#{1,6})\s+(.*\S)\s*$")
BULLET_RE = re.compile(r"^\s*[-*]\s+(.*\S)\s*$")
REDLINE_HEADING = re.compile(r"红线|严禁|负面清单|隐私")
SHA_RE = re.compile(r"^[0-9a-f]{40}$")
SECRET_RE = re.compile(
    r"sk-[A-Za-z0-9]{8,}|BEGIN (?:RSA |EC |OPENSSH )?PRIVATE KEY|"
    r"log_tail|gh[pousr]_[A-Za-z0-9_]|github_pat_|AKIA[0-9A-Z]{16}|"
    r"预期年化|预期收益|余额\s*\d|工资\s*\d|年收入\s*\d",
    re.IGNORECASE,
)
HOME_RE = re.compile(r"/home/(?:[A-Za-z0-9._-]+/)*[A-Za-z0-9._-]+/?")
HOST_RE = re.compile(r"\b(?:\d{1,3}\.){3}\d{1,3}\b|\b[A-Za-z0-9.-]+\.(?:local|internal|lan)\b", re.IGNORECASE)
ISO_RE = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:\d{2})$")
SUMMARY_LABELS = (
    ("module_code", "模块代号"),
    ("collected_at", "采集时间"),
    ("freshness", "时效"),
    ("consistency", "一致性"),
    ("reason_code", "原因码"),
    ("stale_count", "过期计数"),
    ("unresolved_count", "未解决"),
    ("disk_used_pct", "磁盘使用"),
    ("mem_avail_mib", "可用内存"),
)


def scrub_public(value: object) -> str:
    """Drop secret-like lines and redact paths or host-like tokens."""
    if not isinstance(value, str):
        return ""
    line = value.replace("\x00", " ").strip()
    if not line or SECRET_RE.search(line):
        return ""
    line = HOME_RE.sub("〔路径已省略〕", line)
    line = HOST_RE.sub("〔主机已省略〕", line)
    return re.sub(r"\s+", " ", line).strip()


def redline_bullets(markdown: str, limit: int = BULLET_LIMIT) -> list[dict]:
    """Cite list items under redline headings. Other sections are not copied."""
    if not isinstance(markdown, str) or not markdown:
        return []
    heading = ""
    active = False
    bullets: list[dict] = []
    for raw in markdown.splitlines():
        found = HEADING_RE.match(raw)
        if found:
            heading = scrub_public(found.group(2))
            active = bool(REDLINE_HEADING.search(found.group(2)))
            continue
        if not active:
            continue
        item = BULLET_RE.match(raw)
        if not item:
            continue
        text = scrub_public(item.group(1))
        if not text or not heading:
            continue
        if len(text) > BULLET_CHARS:
            text = text[: BULLET_CHARS - 1].rstrip() + "…"
        bullets.append({"heading": heading[:80], "text": text})
        if len(bullets) >= limit:
            break
    return bullets


def _git(repo: Path, args: list[str]) -> str | None:
    try:
        completed = subprocess.run(
            ["git", "-C", str(repo), *args],
            check=False,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=3,
            env={**os.environ, "GIT_TERMINAL_PROMPT": "0"},
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    if completed.returncode != 0:
        return None
    return completed.stdout


def committed_agents(repo: Path) -> tuple[str | None, str | None]:
    """Return the commit SHA and the AGENTS.md content stored in that commit."""
    if repo is None or not (repo / ".git").exists():
        return None, None
    shown = _git(repo, ["log", "-1", "--format=%H", "--", "AGENTS.md"])
    sha = (shown or "").strip().splitlines()[0] if shown else ""
    if not SHA_RE.fullmatch(sha):
        return None, None
    text = _git(repo, ["show", f"{sha}:AGENTS.md"])
    if text is None:
        return None, None
    return sha, text[:100000]


def worktree_agents(repo: Path) -> str | None:
    path = repo / "AGENTS.md"
    if path.is_symlink() or not path.is_file():
        return None
    try:
        resolved = path.resolve()
        resolved.relative_to(repo.resolve())
    except (OSError, ValueError):
        return None
    try:
        return path.read_text(encoding="utf-8")[:100000]
    except OSError:
        return None


def load_agents(repo: Path | None, label: str) -> dict:
    record = {"path": label, "commit_sha": None, "bullets": []}
    if repo is None:
        return record
    sha, text = committed_agents(repo)
    if text is None:
        text = worktree_agents(repo)
        sha = None
    if text is None:
        return record
    record["commit_sha"] = sha
    record["bullets"] = redline_bullets(text)
    return record


def peer_repo(hub: Path) -> Path | None:
    parent = hub.resolve().parent
    candidate = parent / PEER_DIRECTORY
    try:
        resolved = candidate.resolve()
    except OSError:
        return None
    if resolved.parent != parent or resolved == hub.resolve():
        return None
    agents = candidate / "AGENTS.md"
    if agents.is_symlink() or not agents.is_file():
        return None
    return candidate


def fetch_merged_pulls(repository: str = PUBLIC_REPOSITORY, transport=None, limit: int = 8) -> dict:
    """Closed pulls that GitHub marks merged, from the public API with no token."""
    unavailable = {"status": "unavailable", "items": []}
    if not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", repository or ""):
        return unavailable
    if repository != PUBLIC_REPOSITORY:
        return unavailable
    url = (
        "https://api.github.com/repos/"
        + repository
        + "/pulls?state=closed&sort=updated&direction=desc&per_page=30"
    )
    getter = transport or public_github_json
    try:
        status, _headers, payload = getter(url, {"Accept": "application/vnd.github+json"})
    except (OSError, ValueError, TypeError):
        return unavailable
    if status != 200 or not isinstance(payload, list):
        return unavailable
    prefix = f"https://github.com/{repository}/pull/"
    items = []
    for item in payload:
        if not isinstance(item, dict) or not item.get("merged_at"):
            continue
        number = item.get("number")
        merged = item.get("merged_at")
        title = scrub_public(item.get("title"))
        html = item.get("html_url")
        if not isinstance(number, int) or number < 1 or not isinstance(merged, str) or not ISO_RE.fullmatch(merged):
            continue
        if not title or not isinstance(html, str) or html != prefix + str(number):
            continue
        items.append({
            "number": number,
            "title": title[:140],
            "merged_at": merged,
            "html_url": html,
        })
    items.sort(key=lambda row: row["merged_at"], reverse=True)
    return {"status": "ok", "items": items[:limit]}


def _summary_lines(summary: dict | None) -> list[str]:
    if not isinstance(summary, dict):
        return ["未采集"]
    lines = []
    for key, label in SUMMARY_LABELS:
        value = summary.get(key)
        if key == "disk_used_pct" and isinstance(value, (int, float)) and not isinstance(value, bool):
            shown = f"{value}%"
        elif key == "mem_avail_mib" and isinstance(value, (int, float)) and not isinstance(value, bool):
            shown = f"{value} MiB"
        elif value is None:
            shown = "未采集"
        else:
            shown = str(value)
        lines.append(f"{label}：{shown}")
    return lines


def render_copy(briefing: dict) -> str:
    lines = [
        "【架构简报】",
        "隐私声明：" + PRIVACY_STATEMENT,
        "生成时间：" + (briefing.get("generated_at") or "未采集"),
        "",
    ]
    for agent in briefing.get("agents") or []:
        lines.append(f"【{agent.get('path')}】")
        lines.append("提交：" + (agent.get("commit_sha") or "未采集"))
        bullets = agent.get("bullets") or []
        if bullets:
            lines.append("红线原文：")
            for bullet in bullets:
                lines.append(f"- （{bullet.get('heading')}）{bullet.get('text')}")
        else:
            lines.append("红线原文：未采集")
        lines.append("")
    lines.append("【安全摘要白名单】")
    lines.extend(_summary_lines(briefing.get("summary")))
    lines.append("")
    lines.append("【ai-hub 最近已合并的公开 PR】")
    pulls = briefing.get("merged_pulls") or []
    if pulls:
        for item in pulls:
            lines.append(f"- #{item['number']} {item['title']}（{item['merged_at']}）")
    elif briefing.get("pulls_status") == "ok":
        lines.append("没有已合并的公开 PR")
    else:
        lines.append("未采集")
    lines.append("")
    lines.append(ARCHIVE_NOTE)
    text = "\n".join(lines)
    if len(text) > COPY_LIMIT:
        text = text[: COPY_LIMIT - len(COPY_NOTE)] + COPY_NOTE
    guard_outbound(text, channel="content_export")
    return text


def public_model_context(hub: Path, limit: int = 2500) -> str:
    """Cited public-hub redlines for an operator-approved model prompt.

    The peer repository is omitted here so an automatic caller cannot send it out.
    """
    record = load_agents(hub, HUB_AGENTS)
    lines = [
        "以下是 ai-hub/AGENTS.md 的红线原文摘录，不是另一份架构说明。",
        "隐私声明：" + PRIVACY_STATEMENT,
        "提交：" + (record["commit_sha"] or "未采集"),
    ]
    for bullet in record["bullets"]:
        lines.append(f"- （{bullet['heading']}）{bullet['text']}")
    if len(record["bullets"]) == 0:
        lines.append("- 红线原文：未采集")
    return "\n".join(lines)[:limit]


def build_briefing(
    hub: Path,
    *,
    now: datetime,
    summary: dict | None,
    pulls: dict | None,
    peer: Path | None = None,
) -> dict:
    """Assemble the briefing. Callers pass an already whitelisted summary."""
    moment = now if now.tzinfo is not None else now.replace(tzinfo=timezone.utc)
    safe_summary = None
    if isinstance(summary, dict):
        safe_summary = present_public_summary(summary, moment)
        if set(safe_summary) != set(SAFETY_SUMMARY_KEYS):
            safe_summary = None
    pull_doc = pulls if isinstance(pulls, dict) else {"status": "unavailable", "items": []}
    items = []
    for item in pull_doc.get("items") or []:
        if not isinstance(item, dict):
            continue
        title = scrub_public(item.get("title"))
        number = item.get("number")
        merged = item.get("merged_at")
        html = item.get("html_url")
        expected = f"https://github.com/{PUBLIC_REPOSITORY}/pull/{number}"
        if not title or not isinstance(number, int) or not isinstance(merged, str) or html != expected:
            continue
        items.append({"number": number, "title": title[:140], "merged_at": merged, "html_url": expected})
    peer_root = peer if peer is not None else peer_repo(hub)
    briefing = {
        "generated_at": moment.isoformat(timespec="seconds"),
        "privacy_statement": PRIVACY_STATEMENT,
        "agents": [
            load_agents(hub, HUB_AGENTS),
            load_agents(peer_root, PEER_AGENTS),
        ],
        "summary": safe_summary,
        "merged_pulls": items[:8],
        "pulls_status": pull_doc.get("status") if pull_doc.get("status") in {"ok", "unavailable"} else "unavailable",
        "archive": {
            "path": ARCHIVE_PATH,
            "role": "historical_archive",
            "used_as_default": False,
            "note": ARCHIVE_NOTE,
        },
    }
    briefing["copy_text"] = render_copy(briefing)
    return briefing
