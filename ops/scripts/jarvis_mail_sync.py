"""Email a plain-text digest of research Markdown updated in the last day."""

import argparse
from datetime import date, datetime, timedelta
from email.message import EmailMessage
from email.policy import SMTP
import fcntl
import json
import os
import sys
from pathlib import Path
import smtplib
import ssl
import tempfile

if not __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from scripts.vault_paths import vault_dir


MAX_FILE_CHARS = 15000
MAX_MAIL_BYTES = 80 * 1024
SECTIONS = (
    ("海外前沿", ("frontier",)),
    ("投研与线索", ("reports/incoming", "clues/bilibili")),
)


def build_digest(now, root=None):
    root = Path(root or os.environ.get("JARVIS_RESEARCH_ROOT") or vault_dir().parent / "repos/investment-research-system")
    end = now.timestamp()
    cutoff = end - 24 * 60 * 60
    sections = []
    has_updates = False
    for heading, directories in SECTIONS:
        entries = []
        for directory in directories:
            for path in sorted((root / directory).glob("*.md")):
                if not path.is_file() or not cutoff <= path.stat().st_mtime <= end:
                    continue
                with path.open(encoding="utf-8", errors="replace") as file:
                    excerpt = file.read(MAX_FILE_CHARS + 1)
                if len(excerpt) > MAX_FILE_CHARS:
                    excerpt = excerpt[:MAX_FILE_CHARS].rstrip() + "…"
                entries.append(f"{path.relative_to(root)}\n{excerpt.strip()}")
        has_updates = has_updates or bool(entries)
        sections.extend([heading, *entries])
    return "\n\n".join(sections) if has_updates else ""


def make_message(subject, data, sender, recipient):
    message = EmailMessage(policy=SMTP)
    message["Subject"] = subject
    message["From"] = sender
    message["To"] = recipient
    # Bytes preserve the exact text at split points, including trailing newlines.
    message.set_content(data, maintype="text", subtype="plain", cte="base64",
                        params={"charset": "utf-8"})
    return message


def batches(body, subject="", sender="", recipient=""):
    data = body.replace("\r\n", "\n").encode("utf-8")

    def fits(label, size):
        return len(make_message(label, data[:size], sender, recipient).as_bytes()) <= MAX_MAIL_BYTES

    if len(data) <= MAX_MAIL_BYTES and fits(subject, len(data)):
        yield data.decode("utf-8")
        return

    # Base64 size depends only on the byte count. Find the payload limit once,
    # allowing enough digits for even one part per character.
    digits = "9" * len(str(len(body)))
    label = f"{subject} ({digits}/{digits})"
    low, high = 0, min(len(data), MAX_MAIL_BYTES)
    while low < high:
        mid = (low + high + 1) // 2
        if fits(label, mid):
            low = mid
        else:
            high = mid - 1

    start = 0
    while start < len(data):
        end = min(start + low, len(data))
        if end < len(data):
            boundary = data.rfind(b"\n\n", start + low // 2, end)
            if boundary >= 0:
                end = boundary + 2
            else:
                while end > start and data[end] & 0xc0 == 0x80:
                    end -= 1
        if end == start:
            raise ValueError("Mail headers leave no room for content")
        yield data[start:end].decode("utf-8")
        start = end


def digest_messages(subject, body, sender="", recipient=""):
    parts = list(batches(body, subject, sender, recipient))
    for index, part in enumerate(parts, 1):
        label = subject if len(parts) == 1 else f"{subject} ({index}/{len(parts)})"
        message = make_message(label, part.encode("utf-8"), sender, recipient)
        if len(message.as_bytes()) > MAX_MAIL_BYTES:
            raise ValueError("Serialized message exceeds 80 KiB")
        yield label, message


def save_state(path, sent):
    tmp = tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False)
    temp_path = Path(tmp.name)
    try:
        with tmp:
            json.dump(sent, tmp, ensure_ascii=False, indent=2)
            tmp.flush()
            os.fsync(tmp.fileno())
        temp_path.replace(path)
    finally:
        temp_path.unlink(missing_ok=True)


def load_state(path, today):
    try:
        sent = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    if not isinstance(sent, dict):
        raise ValueError("Invalid mail state")
    cutoff = today - timedelta(days=14)
    recent = {key: value for key, value in sent.items()
              if date.fromisoformat(key.partition("|")[0]) >= cutoff}
    if len(recent) != len(sent):
        save_state(path, recent)
    return recent


def mail_settings(env_file, recipient):
    required = ("JARVIS_SMTP_HOST", "JARVIS_SMTP_USER", "JARVIS_SMTP_PASS")
    if recipient is None:
        required += ("JARVIS_MAIL_TO",)
    settings = {}
    for line in env_file.read_text(encoding="utf-8").splitlines():
        key, _, value = line.strip().removeprefix("export ").partition("=")
        key = key.strip()
        if key in (*required, "JARVIS_SMTP_PORT", "JARVIS_MAIL_STATE_FILE"):
            value = value.strip()
            if len(value) >= 2 and value[0] in "'\"" and value[-1] == value[0]:
                value = value[1:-1]
            settings[key] = value

    missing = [key for key in required if not settings.get(key)]
    if missing:
        raise SystemExit("Missing mail settings: " + ", ".join(missing))
    try:
        port = int(settings.get("JARVIS_SMTP_PORT") or "465")
    except ValueError:
        raise SystemExit("Invalid JARVIS_SMTP_PORT") from None
    return settings, port


def send_digest(subject, body, *, recipient=None, env_file=None, force=False):
    env_file = Path(env_file or os.environ.get("JARVIS_ENV_FILE") or vault_dir() / ".env")
    settings, port = mail_settings(env_file, recipient)
    sender = settings["JARVIS_SMTP_USER"]
    recipient = recipient or settings["JARVIS_MAIL_TO"]
    messages = list(digest_messages(subject, body, sender, recipient))

    state = Path(os.environ.get("JARVIS_MAIL_STATE_FILE") or settings.get("JARVIS_MAIL_STATE_FILE")
                 or env_file.parent / "data/jarvis_mail_state.json")
    state.parent.mkdir(parents=True, exist_ok=True)
    # Lock a stable inode because each successful send replaces the state file.
    with state.with_name(state.name + ".lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        today = datetime.now().astimezone().date()
        sent = load_state(state, today)
        pending = []
        for label, message in messages:
            key = f"{today}|{label}"
            if key in sent and force is not True:
                print(f"跳过当日已发送邮件 {key}")
            else:
                pending.append((key, message))
        if not pending:
            return
        with smtplib.SMTP_SSL(
            settings["JARVIS_SMTP_HOST"], port, timeout=30, context=ssl.create_default_context()
        ) as smtp:
            smtp.login(sender, settings["JARVIS_SMTP_PASS"])
            for key, message in pending:
                smtp.send_message(message)
                sent[key] = True
                save_state(state, sent)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path)
    parser.add_argument("--env-file", type=Path)
    parser.add_argument("--force", action="store_true", help="Resend subjects already sent today")
    parser.add_argument("--dry-run", action="store_true", help="Print the mail preview")
    args = parser.parse_args(argv)

    now = datetime.now().astimezone()
    body = build_digest(now, args.root)
    if not body:
        return
    subject = f"[Jarvis-Sync] {now:%Y-%m-%d}"
    if args.dry_run:
        for label, message in digest_messages(subject, body):
            print(f"{label}\n\n{message.get_content()}")
    else:
        send_digest(subject, body, env_file=args.env_file, force=args.force)


if __name__ == "__main__":
    main()
