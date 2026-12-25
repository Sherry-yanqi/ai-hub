"""Read the latest Markdown report per sector from the IRS handoff directory."""

import os
import re
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import urlsplit

if __package__:
    from .vault_paths import vault_dir as configured_vault
else:
    from vault_paths import vault_dir as configured_vault

REPORT_TZ = timezone(timedelta(hours=8))
SECTORS = (
    "A股宽基", "创业板50", "恒生科技", "纳指100", "红利低波", "黄金",
    "机器人", "券商", "半导体", "低空经济", "银发经济",
)
FILENAME = re.compile(r"(\d{4}-\d{2}-\d{2})-(.+?)(-2)?\.md")
FIELDS = "板块|发布日期|评分|核心结论|失效红线|一手来源链接"
FIELD = re.compile(
    rf"^(?:[-*]\s+)?(?:\*\*)?({FIELDS})(?:\*\*)?\s*[：:]\s*(?:\*\*)?(.*)$"
)
LINK = re.compile(r"\[([^\]\n]+)\]\((https?://[^\s)]+)\)|<?(https?://[^\s<>),，；;]+)>?")


def parse_report(markdown):
    """Read the leading labeled block, then preserve the remaining Markdown."""
    lines = markdown.lstrip("\ufeff\r\n").splitlines()
    fields = {}
    title = None
    frontmatter = bool(lines and lines[0].strip() == "---")
    index = int(frontmatter)
    while index < len(lines):
        line = lines[index].strip()
        if line == "---" and fields:
            index += 1
            break
        match = FIELD.fullmatch(line)
        if match:
            name, value = match.groups()
            value = value.strip()
            if value.endswith("**") and line.removeprefix("- ").removeprefix("* ").startswith("**"):
                value = value[:-2].rstrip()
            if len(value) >= 2 and value[0] == value[-1] and value[0] in ('"', "'"):
                value = value[1:-1]
            fields.setdefault(name, value)
        elif line.startswith("# ") and title is None and not fields:
            title = line[2:].strip()
        elif line:
            break
        index += 1

    body = "\n".join(lines[index:]).strip()
    if title is None and body.startswith("# "):
        title = body.split("\n", 1)[0][2:].strip()

    links = []
    for match in LINK.finditer(fields.get("一手来源链接", "")):
        label, markdown_url, bare_url = match.groups()
        url = markdown_url or bare_url
        try:
            parsed = urlsplit(url)
            if parsed.hostname and not parsed.username and not parsed.password:
                links.append({"label": label or url, "url": url})
        except ValueError:
            continue
    return {
        "sector": fields.get("板块"),
        "title": title,
        "published_on": fields.get("发布日期"),
        "score": fields.get("评分"),
        "conclusion": fields.get("核心结论"),
        "red_line": fields.get("失效红线"),
        "sources": links,
        "body": body,
    }


def scan_reports(directory=None, *, today=None):
    directory = Path(directory if directory is not None else os.environ.get("IRS_INCOMING_DIR") or configured_vault().parent / "repos/investment-research-system/reports/incoming")
    today = today if today is not None else datetime.now(REPORT_TZ).date()
    latest = {}
    newest_mtime = None
    try:
        paths = list(directory.iterdir())
    except (FileNotFoundError, NotADirectoryError):
        paths = []
    for path in paths:
        match = FILENAME.fullmatch(path.name)
        if not match or match[2] not in SECTORS or path.is_symlink() or not path.is_file():
            continue
        try:
            date.fromisoformat(match[1])
            mtime = path.stat().st_mtime
            newest_mtime = mtime if newest_mtime is None else max(mtime, newest_mtime)
            report = parse_report(path.read_text(encoding="utf-8"))
            published_on = date.fromisoformat(report["published_on"] or "")
        except (FileNotFoundError, ValueError):
            continue
        sector = match[2]
        if report["sector"] != sector or published_on > today:
            continue
        rank = (published_on, bool(match[3]), mtime, path.name)
        if sector not in latest or rank > latest[sector][0]:
            report["title"] = report["title"] or sector
            report["published_on"] = published_on.isoformat()
            latest[sector] = (rank, report)

    counts = dict.fromkeys(("齐全", "过期", "空窗"), 0)
    items = []
    for sector in SECTORS:
        entry = latest.get(sector)
        status = "空窗"
        if entry:
            status = "齐全" if (today - entry[0][0]).days <= 14 else "过期"
        counts[status] += 1
        items.append({"sector": sector, "status": status, "report": entry[1] if entry else None})
    return {
        "counts": counts,
        "latest_file_at": datetime.fromtimestamp(newest_mtime, REPORT_TZ).isoformat(timespec="seconds")
        if newest_mtime is not None else None,
        "items": items,
    }
