"""Read one page per monitored account and deliver a daily Markdown digest."""

import argparse
from datetime import datetime
from email.message import EmailMessage
import json
import os
from pathlib import Path
import random
import re
import resource
import smtplib
import sqlite3
import ssl
import stat
import sys
import time
from urllib.error import HTTPError
from urllib.parse import urlencode, urlsplit
from urllib.request import HTTPRedirectHandler, ProxyHandler, build_opener
from zoneinfo import ZoneInfo


VAULT = Path("/home/lixianrui/vault")
MIN_AVAILABLE_KIB = 384 * 1024
MAX_PAGE_BYTES = 512 * 1024
MAX_ADDRESS_SPACE = 128 * 1024 * 1024
PLATFORMS = {"douyin": (3, 5, "www.douyin.com", "video"),
             "xiaohongshu": (5, 8, "www.xiaohongshu.com", "explore")}
RECIPIENT = "fangxiacn@gmail.com"


class MonitorError(Exception):
    pass


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def check_memory():
    with open("/proc/meminfo", encoding="ascii") as meminfo:
        for line in meminfo:
            if line.startswith("MemAvailable:"):
                available = int(line.split()[1])
                if available < MIN_AVAILABLE_KIB:
                    raise MonitorError(f"memory_low available_kib={available}")
                return available
    raise MonitorError("memory_unknown")


def read_private_file(name):
    path = VAULT / name
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW), encoding="utf-8") as handle:
        info = os.fstat(handle.fileno())
        if not stat.S_ISREG(info.st_mode) or stat.S_IMODE(info.st_mode) != 0o600:
            raise MonitorError("private_file_requires_mode_600")
        content = handle.read(65537)
    if len(content) > 65536:
        raise MonitorError("private_file_too_large")
    return content


def read_sources():
    config = json.loads(read_private_file("media-monitor.json"))
    if not isinstance(config, dict) or not config or config.keys() - PLATFORMS.keys():
        raise MonitorError("invalid_platform_config")
    sources = {}
    for platform, (minimum, maximum, _, _) in PLATFORMS.items():
        if platform not in config:
            continue
        source = config[platform]
        endpoint = urlsplit(source["endpoint"])
        accounts = source["accounts"]
        threshold = source["min_likes"]
        if (endpoint.scheme != "http" or endpoint.hostname != "127.0.0.1"
                or endpoint.username is not None or endpoint.query or endpoint.fragment
                or not endpoint.port or not endpoint.path
                or not isinstance(accounts, list) or not minimum <= len(accounts) <= maximum
                or not all(isinstance(account, str) and re.fullmatch(r"[A-Za-z0-9_-]{1,128}", account)
                           for account in accounts)
                or len(set(accounts)) != len(accounts)
                or type(threshold) is not int or threshold < 1):
            raise MonitorError(f"invalid_config platform={platform}")
        sources[platform] = source
    return sources


def fetch_page(endpoint, account):
    url = endpoint + "?" + urlencode({"account": account, "page": 1})
    opener = build_opener(ProxyHandler({}), NoRedirect())
    with opener.open(url, timeout=15) as response:
        payload = response.read(MAX_PAGE_BYTES + 1)
    if len(payload) > MAX_PAGE_BYTES:
        raise MonitorError("response_too_large")
    page = json.loads(payload)
    if not isinstance(page, dict):
        raise MonitorError("invalid_page")
    if page.get("ok") is not True:
        code = page.get("error_code")
        code = code if type(code) is int or (
            isinstance(code, str) and re.fullmatch(r"[A-Z_0-9-]{1,32}", code)
        ) else "unknown"
        raise MonitorError(f"provider_error code={code}")
    items = page.get("items")
    if not isinstance(items, list) or len(items) > 50:
        raise MonitorError("invalid_page_items")
    return items


def normalize(item, now):
    post_id = item["id"]
    published = item["published_at"]
    if (not isinstance(post_id, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", post_id)
            or type(published) is not int or not 0 < published <= now):
        raise MonitorError("invalid_post_identity_or_time")
    result = {"id": post_id, "published_at": published}
    for field in ("likes", "favorites", "comments"):
        value = item.get(field)
        if value is not None and (type(value) is not int or value < 0):
            raise MonitorError("invalid_interaction_count")
        result[field] = value
    for field, limit in (("title", 240), ("text", 3000), ("subtitles", 3000)):
        value = item.get(field)
        if value is not None and not isinstance(value, str):
            raise MonitorError("invalid_post_text")
        result[field] = value.strip()[:limit] if value else ""
    return result


def collect(db, sources, now):
    selected, updates = [], []
    failed = False
    requested = False
    for platform, source in sources.items():
        for index, account in enumerate(source["accounts"], 1):
            if requested:
                time.sleep(random.uniform(8, 15))
            check_memory()
            requested = True
            try:
                page = fetch_page(source["endpoint"], account)
                posts = {post["id"]: post for post in (normalize(item, now) for item in page)}
            except (OSError, ValueError, TypeError, KeyError, MonitorError) as error:
                reason = f"http_status={error.code}" if isinstance(error, HTTPError) else (
                    str(error) if isinstance(error, MonitorError) else type(error).__name__
                )
                print(f"platform={platform} account_index={index} {reason}", file=sys.stderr)
                failed = True
                break

            previous = db.execute(
                "SELECT watermark, ids FROM watermarks WHERE platform=? AND account=?",
                (platform, account),
            ).fetchone()
            watermark, ids = previous if previous else (now - 86400, "[]")
            seen = set(json.loads(ids))
            for post in posts.values():
                published = post["published_at"]
                is_new = published > watermark or (published == watermark and post["id"] not in seen)
                if is_new and post["likes"] is not None and post["likes"] >= source["min_likes"]:
                    selected.append((platform, post))
            latest = max((watermark, *(post["published_at"] for post in posts.values())))
            latest_ids = seen if latest == watermark else set()
            latest_ids.update(post["id"] for post in posts.values() if post["published_at"] == latest)
            updates.append((platform, account, latest, json.dumps(sorted(latest_ids))))
    return selected, updates, failed


def render(selected, timezone):
    sections = ["# AI 自媒体对标监控"]
    for platform, post in sorted(selected, key=lambda entry: entry[1]["likes"], reverse=True):
        _, _, host, path = PLATFORMS[platform]
        published = datetime.fromtimestamp(post["published_at"], timezone)
        title = " ".join(post["title"].split()) or "缺测"
        counts = " / ".join(str(post[key]) if post[key] is not None else "缺测"
                            for key in ("likes", "favorites", "comments"))
        lines = [
            f"## {title}", f"- 平台：{platform}", f"- 发布时间：{published:%Y-%m-%d %H:%M %Z}",
            f"- 点赞 / 收藏 / 评论：{counts}", f"- 链接：https://{host}/{path}/{post['id']}",
        ]
        for field, label in (("text", "文案"), ("subtitles", "字幕")):
            excerpt = "\n".join(f"> {line}" for line in post[field].splitlines()) or "> 缺测"
            lines.extend(("", f"**{label}**", excerpt))
        sections.append("\n".join(lines))
    return "\n\n".join(sections)


def send_digest(subject, body):
    settings = {}
    for line in read_private_file("media-monitor.env").splitlines():
        key, separator, value = line.partition("=")
        if separator and key in {"JARVIS_SMTP_USER", "JARVIS_SMTP_PASS"}:
            settings[key] = value.strip()
    if not all(settings.get(key) for key in ("JARVIS_SMTP_USER", "JARVIS_SMTP_PASS")):
        raise MonitorError("missing_mail_settings")
    message = EmailMessage()
    message["Subject"] = subject
    message["From"] = settings["JARVIS_SMTP_USER"]
    message["To"] = RECIPIENT
    message.set_content(body)
    with smtplib.SMTP_SSL("smtp.gmail.com", 465, timeout=30, context=ssl.create_default_context()) as smtp:
        smtp.login(settings["JARVIS_SMTP_USER"], settings["JARVIS_SMTP_PASS"])
        smtp.send_message(message)


def run(dry_run):
    sources = read_sources()
    timezone = ZoneInfo("Asia/Shanghai")
    now = datetime.now(timezone)
    subject = f"[Jarvis-Sync] Grok-Media {now:%Y-%m-%d}"
    available = check_memory()
    db_file = VAULT / "media-monitor.sqlite3"
    if dry_run:
        database = f"{db_file.as_uri()}?mode=ro" if db_file.exists() else ":memory:"
    else:
        database = db_file
    db = sqlite3.connect(database, timeout=0, uri=dry_run)
    try:
        if not dry_run:
            db.execute("BEGIN IMMEDIATE")
        db.execute("CREATE TABLE IF NOT EXISTS watermarks (platform TEXT, account TEXT,"
                   " watermark INTEGER, ids TEXT, PRIMARY KEY (platform, account))")
        selected, updates, failed = collect(db, sources, int(now.timestamp()))
        if selected:
            available = min(available, check_memory())
            body = render(selected, timezone)
            if dry_run:
                print(f"{subject}\n\n{body}")
            else:
                send_digest(subject, body)
        if not dry_run:
            db.executemany("INSERT OR REPLACE INTO watermarks VALUES (?, ?, ?, ?)", updates)
            db.commit()
    finally:
        db.close()
    print(f"available_kib={available} peak_rss_kib={resource.getrusage(resource.RUSAGE_SELF).ru_maxrss}"
          f" selected={len(selected)}", file=sys.stderr)
    return int(failed)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dry-run", action="store_true", help="Fetch and preview without mail or state changes")
    args = parser.parse_args()
    os.umask(0o077)
    _, hard = resource.getrlimit(resource.RLIMIT_AS)
    limit = MAX_ADDRESS_SPACE if hard == resource.RLIM_INFINITY else min(MAX_ADDRESS_SPACE, hard)
    resource.setrlimit(resource.RLIMIT_AS, (limit, hard))
    try:
        return run(args.dry_run)
    except (OSError, sqlite3.Error, ValueError, TypeError, KeyError, MonitorError, MemoryError) as error:
        reason = str(error) if isinstance(error, MonitorError) else type(error).__name__
        print(f"media_monitor failed: {reason}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
