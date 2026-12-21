"""Run one scheduled Phase 1 pass. Default to an ephemeral, mail-free probe."""
import argparse
import os
import re
import smtplib
import sqlite3
import ssl
import sys
from contextlib import closing
from email.message import EmailMessage
from pathlib import Path

from scripts.overseas_phase1 import run, sources

RECIPIENT = "fangxiacn@gmail.com"


def smtp_sender():
    host = os.environ["SMTP_HOST"]
    user = os.environ["SMTP_USER"]
    password = os.environ["SMTP_PASSWORD"]
    if not all((host, user, password)):
        raise ValueError

    def send(subject, body):
        message = EmailMessage()
        message["From"] = user
        message["To"] = RECIPIENT
        message["Subject"] = subject
        message.set_content(body)
        with smtplib.SMTP_SSL(host, 465, timeout=20, context=ssl.create_default_context()) as client:
            client.login(user, password)
            client.send_message(message, to_addrs=[RECIPIENT])

    return send


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--send", action="store_true", help="use vault SQLite and send notifications")
    args = parser.parse_args(argv)
    agent = os.environ.get("SEC_USER_AGENT", "")
    if not re.fullmatch(r"[^\r\n]+ +[^\s@]+@[^\s@]+\.[^\s@]+", agent):
        parser.error("SEC_USER_AGENT requires organization and contact email")
    try:
        feeds = sources()
        if len(feeds) != 18 or any(f["id"] == "ir-0001730168" for f in feeds):
            raise ValueError
        database = ":memory:"
        send = lambda subject, body: None
        if args.send:
            vault = Path(os.environ["VAULT_DIR"])
            if not vault.is_absolute():
                raise ValueError
            database = vault / "overseas_phase1.sqlite3"
            send = smtp_sender()
        with closing(sqlite3.connect(database)) as db:
            added = run(db, send, feeds=feeds, sec_agent=agent, sec_batch=10)
            for name, status, count, paused in db.execute("SELECT source,status,count,paused FROM health"):
                print(f"{name} HTTP={status} count={count} paused={paused}")
            print(f"send={args.send} added={len(added)}")
    except (KeyError, ValueError, OSError, sqlite3.Error, RuntimeError):
        print("Phase 1 failed. Check configuration, vault and SMTP.", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
