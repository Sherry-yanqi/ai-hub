"""Run one scheduled Phase 1 pass. Default to an ephemeral, mail-free probe."""
import argparse
import os
import re
import sqlite3
import sys
from contextlib import closing
from pathlib import Path

from scripts import jarvis_bus_ack
from scripts.overseas_phase1 import run, sources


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
            if not vault.is_absolute() or not os.environ.get("GMAIL_APP_PASSWORD"):
                raise ValueError
            database = vault / "overseas_phase1.sqlite3"
            send = jarvis_bus_ack.send_owner_mail
        with closing(sqlite3.connect(database)) as db:
            added = run(db, send, feeds=feeds, sec_agent=agent, sec_batch=10)
            for name, status, count, paused in db.execute("SELECT source,status,count,paused FROM health"):
                print(f"{name} HTTP={status} count={count} paused={paused}")
            print(f"send={args.send} added={len(added)}")
    except (KeyError, ValueError, OSError, sqlite3.Error, RuntimeError):
        print("Phase 1 failed. Check configuration, vault and Jarvis mail.", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
