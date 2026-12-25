#!/usr/bin/env python3
"""Offline author deduplication and optional IMAP task discovery before scraping X.

filter-tasks uses JARVIS_IMAP_USER and JARVIS_IMAP_PASS over TLS. Override
JARVIS_IMAP_HOST and JARVIS_IMAP_PORT for a server other than imap.gmail.com:993.
dedup-authors accepts a JSON array of handles or objects with a "handle" field.
State maps normalized handles to UTC ISO 8601 timestamps. Commit only authors
whose collection succeeded. Preview never creates files.
"""

import argparse
from datetime import datetime, timedelta, timezone
from email import policy
from email.parser import BytesParser
import fcntl
from html.parser import HTMLParser
import imaplib
import json
import os
from pathlib import Path
import re
import ssl
import tempfile


TASK_SUBJECT = "[Jarvis-Task-Grok]"
LESSONS = Path(os.environ.get("JARVIS_LESSONS_PATH", "/workspace/jarvis-gmail-bus/LESSONS.md"))


def read_lessons(path):
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return "", [f"错题本不存在，已跳过：{path}"]
    lines = len(text.splitlines())
    warnings = [f"错题本共 {lines} 行，超过 50 行，请精简。"] if lines > 50 else []
    return text, warnings


class BodyText(HTMLParser):
    """Read HTML-only tasks without rendering or loading remote resources."""

    def __init__(self):
        super().__init__()
        self.fragments = []
        self.hidden = False

    def handle_data(self, data):
        if not self.hidden:
            self.fragments.append(data)

    def handle_starttag(self, tag, attrs):
        if tag in ("script", "style"):
            self.hidden = True
        elif tag in ("br", "div", "p", "li"):
            self.fragments.append("\n")

    def handle_endtag(self, tag):
        if tag in ("script", "style"):
            self.hidden = False


def parse_task(uid, raw):
    message = BytesParser(policy=policy.default).parsebytes(raw)
    subject = str(message.get("Subject", ""))
    if TASK_SUBJECT not in subject:
        return None
    # Walk nested MIME parts, including inline files and Content-Type name=.
    for part in message.walk():
        filename = (part.get_filename() or "").replace("\\", "/").strip()
        if filename.rsplit("/", 1)[-1].casefold() == "index.html":
            return None
    body = message.get_body(preferencelist=("plain", "html"))
    text = ""
    if body is not None and not body.get_filename():
        text = body.get_content()
        if body.get_content_type() == "text/html":
            parser = BodyText()
            parser.feed(text)
            parser.close()
            text = "".join(parser.fragments).strip()
    return {"uid": uid, "subject": subject, "date": str(message.get("Date", "")), "text": text}


def checked(response):
    status, data = response
    if status != "OK":
        raise imaplib.IMAP4.error("IMAP command failed")
    return data


def scan_tasks(mailbox, ack_uids):
    checked(mailbox.select("INBOX", readonly=not ack_uids))
    result = checked(mailbox.uid("search", None, "UNSEEN", "SUBJECT", f'"{TASK_SUBJECT}"'))
    tasks = []
    for uid in (result[0] or b"").decode("ascii").split():
        parts = checked(mailbox.uid("fetch", uid, "(BODY.PEEK[])"))
        raw = next((part[1] for part in parts if isinstance(part, tuple)), None)
        if raw is None:  # Expunged between SEARCH and FETCH.
            continue
        task = parse_task(uid, raw)
        if task is not None:
            tasks.append(task)

    # Never pass the caller's UID set directly to STORE. Excluded mail belongs
    # to jarvis-reader even if explicitly listed by mistake.
    acknowledged = [task["uid"] for task in tasks if task["uid"] in ack_uids]
    if acknowledged:
        checked(mailbox.uid("store", ",".join(acknowledged), "+FLAGS.SILENT", r"(\Seen)"))
    return tasks, acknowledged


def filter_tasks(args):
    lessons, warnings = read_lessons(args.lessons)
    tasks, acknowledged = [], []
    if not args.dry_run:
        user = os.environ.get("JARVIS_IMAP_USER")
        password = os.environ.get("JARVIS_IMAP_PASS")
        if not user or not password:
            raise ValueError("请配置 JARVIS_IMAP_USER 和 JARVIS_IMAP_PASS")
        host = os.environ.get("JARVIS_IMAP_HOST", "imap.gmail.com")
        port = int(os.environ.get("JARVIS_IMAP_PORT", "993"))
        with imaplib.IMAP4_SSL(host, port, ssl_context=ssl.create_default_context(), timeout=30) as mail:
            mail.login(user, password)
            tasks, acknowledged = scan_tasks(mail, args.ack_uids)
    return {"dry_run": args.dry_run, "tasks": tasks, "acked_uids": acknowledged,
            "lessons": lessons, "warnings": warnings}


def normalize_handle(value):
    if not isinstance(value, str):
        raise ValueError("候选作者必须是字符串或含 handle 的对象")
    handle = value.strip().removeprefix("@").strip().lower()
    if not handle:
        raise ValueError("handle 不能为空")
    return handle


def filter_authors(candidates, history, days, now):
    if not isinstance(candidates, list) or not isinstance(history, dict):
        raise ValueError("候选文件必须是数组，状态文件必须是对象")
    cutoff = now - timedelta(days=days)
    recent = {}
    for name, stamp in history.items():
        handle = normalize_handle(name)
        if not isinstance(stamp, str):
            raise ValueError("状态时间必须是带时区的 ISO 8601 字符串")
        seen = datetime.fromisoformat(stamp)
        if seen.tzinfo is None:
            raise ValueError("状态时间缺少时区")
        if seen > cutoff and (handle not in recent or seen > recent[handle]):
            recent[handle] = seen

    selected, skipped = [], []
    for item in candidates:
        handle = normalize_handle(item.get("handle") if isinstance(item, dict) else item)
        if handle in recent:
            skipped.append(handle)
            continue
        selected.append({**item, "handle": handle} if isinstance(item, dict) else handle)
        recent[handle] = now
    state = {key: stamp.astimezone(timezone.utc).isoformat() for key, stamp in recent.items()}
    return {"candidates": selected, "skipped": skipped}, state


def save_state(path, state):
    tmp = tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False)
    temp_path = Path(tmp.name)
    try:
        with tmp:
            json.dump(state, tmp, ensure_ascii=False, indent=2, sort_keys=True)
            tmp.write("\n")
            tmp.flush()
            os.fsync(tmp.fileno())
        temp_path.replace(path)
    finally:
        temp_path.unlink(missing_ok=True)


def dedup_authors(args):
    candidates = json.loads(args.input.read_text(encoding="utf-8"))
    path = args.state

    def evaluate():
        try:
            history = json.loads(path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            history = {}
        return filter_authors(candidates, history, args.days, datetime.now(timezone.utc))

    if not args.commit:
        result, _ = evaluate()
    else:
        path.parent.mkdir(parents=True, exist_ok=True)
        # Use a separate lock inode since save_state replaces the state file.
        with path.with_name(path.name + ".lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            result, state = evaluate()
            save_state(path, state)
    return {**result, "committed": args.commit}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    commands = parser.add_subparsers(dest="command", required=True)
    tasks = commands.add_parser("filter-tasks", allow_abbrev=False)
    tasks.add_argument("--lessons", type=Path, default=LESSONS)
    tasks.add_argument("--ack-uids", nargs="+", default=[], help="Mark only these eligible UIDs as seen")
    tasks.add_argument("--dry-run", action="store_true", help="Read lessons offline without contacting IMAP")
    authors = commands.add_parser("dedup-authors", allow_abbrev=False)
    authors.add_argument("--input", type=Path, required=True)
    authors.add_argument("--state", type=Path, required=True)
    authors.add_argument("--days", type=int, default=7)
    authors.add_argument("--commit", action="store_true", help="Record the selected handles and prune old entries")
    args = parser.parse_args(argv)
    try:
        if args.command == "filter-tasks":
            args.ack_uids = {uid for group in args.ack_uids for uid in group.split(",")}
            if any(not re.fullmatch(r"[1-9][0-9]*", uid) for uid in args.ack_uids):
                parser.error("--ack-uids 仅接受空格或逗号分隔的正整数")
            result = filter_tasks(args)
        else:
            if args.days < 1:
                parser.error("--days 必须是正整数")
            result = dedup_authors(args)
    except imaplib.IMAP4.error:
        parser.exit(1, "IMAP 操作失败，请检查邮箱配置与权限。\n")
    except (OSError, ValueError, OverflowError, LookupError) as error:
        parser.exit(1, f"{args.command}: {error}\n")
    print(json.dumps(result, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
