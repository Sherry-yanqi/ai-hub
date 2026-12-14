"""Email a plain-text digest of research Markdown updated in the last day."""

import argparse
from datetime import datetime
from email.message import EmailMessage
from pathlib import Path
import smtplib
import ssl


RESEARCH_ROOT = Path("/home/lixianrui/repos/investment-research-system")
ENV_FILE = Path("/home/lixianrui/vault/.env")
MAX_FILE_CHARS = 15000
MAX_MAIL_CHARS = 120000
SECTIONS = (
    ("海外前沿", ("frontier",)),
    ("投研与线索", ("reports/incoming", "clues/bilibili")),
)


def build_digest(now):
    end = now.timestamp()
    cutoff = end - 24 * 60 * 60
    sections = []
    has_updates = False
    for heading, directories in SECTIONS:
        entries = []
        for directory in directories:
            for path in sorted((RESEARCH_ROOT / directory).glob("*.md")):
                if not path.is_file() or not cutoff <= path.stat().st_mtime <= end:
                    continue
                with path.open(encoding="utf-8", errors="replace") as file:
                    excerpt = file.read(MAX_FILE_CHARS + 1)
                if len(excerpt) > MAX_FILE_CHARS:
                    excerpt = excerpt[:MAX_FILE_CHARS].rstrip() + "…"
                entries.append(f"{path.relative_to(RESEARCH_ROOT)}\n{excerpt.strip()}")
        has_updates = has_updates or bool(entries)
        sections.append("\n\n".join([heading, *entries]))
    body = "\n\n".join(sections) if has_updates else ""
    if len(body) > MAX_MAIL_CHARS:
        return body[:MAX_MAIL_CHARS - 1].rstrip() + "…"
    return body


def send_digest(subject, body, *, recipient=None, env_file=None):
    required = ("JARVIS_SMTP_HOST", "JARVIS_SMTP_USER", "JARVIS_SMTP_PASS")
    if recipient is None:
        required += ("JARVIS_MAIL_TO",)
    settings = {}
    for line in (env_file or ENV_FILE).read_text(encoding="utf-8").splitlines():
        key, _, value = line.strip().removeprefix("export ").partition("=")
        key = key.strip()
        if key in (*required, "JARVIS_SMTP_PORT"):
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

    message = EmailMessage()
    message["Subject"] = subject
    message["From"] = settings["JARVIS_SMTP_USER"]
    message["To"] = recipient or settings["JARVIS_MAIL_TO"]
    message.set_content(body)
    with smtplib.SMTP_SSL(
        settings["JARVIS_SMTP_HOST"], port, timeout=30, context=ssl.create_default_context()
    ) as smtp:
        smtp.login(settings["JARVIS_SMTP_USER"], settings["JARVIS_SMTP_PASS"])
        smtp.send_message(message)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dry-run", action="store_true", help="Print the mail preview")
    args = parser.parse_args(argv)

    now = datetime.now().astimezone()
    body = build_digest(now)
    if not body:
        return
    subject = f"[Jarvis-Sync] {now:%Y-%m-%d}"
    if args.dry_run:
        print(f"{subject}\n\n{body}")
    else:
        send_digest(subject, body)


if __name__ == "__main__":
    main()
