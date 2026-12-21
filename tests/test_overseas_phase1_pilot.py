import json
import sqlite3
import tempfile
import unittest
from contextlib import closing
from datetime import datetime, timezone
from functools import partial
from pathlib import Path
from unittest.mock import patch

from scripts import jarvis_bus_ack as bus
from scripts import overseas_phase1_pilot as pilot
from scripts.overseas_phase1 import run, sources

AGENT = "Example contact@example.org"


def healthy_response(url, *_):
    if url.startswith("https://data.sec.gov/"):
        recent = {"accessionNumber": [url], "form": ["8-K"], "primaryDocument": ["a.htm"]}
        return 200, json.dumps({"filings": {"recent": recent}})
    if url.endswith("/showstories.json"):
        return 200, b"[1]"
    if url.endswith("/item/1.json"):
        return 200, b'{"type":"story","title":"Example"}'
    return 200, b"<rss><item><link>https://example.org/story</link></item></rss>"


@patch("scripts.overseas_phase1.time.sleep")
class Pilot(unittest.TestCase):
    def test_sec_backlog_and_validator(self, sleep):
        feed = next(f for f in sources() if f["id"].startswith("sec-"))
        recent = {"accessionNumber": list(map(str, range(23))),
                  "form": ["8-K"] * 23, "primaryDocument": ["a.htm"] * 23}
        raw = json.dumps({"filings": {"recent": recent}})
        mail = []

        def get(url, agent, conditions=None):
            if conditions:
                self.assertEqual(conditions, {"If-None-Match": "same"})
                return 304, b""
            return 200, raw, {"ETag": "same"}

        with closing(sqlite3.connect(":memory:")) as db:
            for n in (10, 10, 3, 0):
                rows = run(db, lambda *msg: mail.append(msg), feeds=[feed],
                           get=get, sec_agent=AGENT, sec_batch=10)
                self.assertEqual(len(rows), n)
            self.assertEqual(db.execute("SELECT count,status FROM health").fetchone(), (23, 304))
            self.assertEqual(len(mail), 1)

    @patch("scripts.overseas_phase1_pilot.os.environ", {"SEC_USER_AGENT": AGENT})
    @patch.object(bus, "smtp_send")
    @patch("scripts.overseas_phase1_pilot.run")
    def test_default_ephemeral(self, execute, sender, sleep):
        def check(db, send, **kwargs):
            self.assertEqual(db.execute("PRAGMA database_list").fetchone()[2], "")
            self.assertEqual(kwargs["sec_batch"], 10)
            self.assertEqual(len(kwargs["feeds"]), 18)
            db.execute("CREATE TABLE health(source,status,count,paused)")
            send("test", "body")
            return []

        execute.side_effect = check
        with patch("builtins.print"):
            self.assertEqual(pilot.main([]), 0)
        execute.assert_called_once()
        sender.assert_not_called()

    def configure_send(self, get):
        folder = self.enterContext(tempfile.TemporaryDirectory())
        env = dict(SEC_USER_AGENT=AGENT, VAULT_DIR=folder, GMAIL_APP_PASSWORD="dummy")
        self.enterContext(patch.object(pilot.os, "environ", env))
        self.output = self.enterContext(patch("builtins.print"))
        now = datetime(2026, 12, 21, tzinfo=timezone.utc)
        self.enterContext(patch.object(pilot, "run", partial(run, get=get, now=now)))
        return Path(folder) / "overseas_phase1.sqlite3"

    @patch.object(bus, "smtp_send")
    def test_heartbeat_once_via_ack_channel(self, send, sleep):
        database = self.configure_send(healthy_response)
        self.assertEqual(pilot.main(["--send"]), 0)
        self.assertTrue(database.exists())
        self.assertEqual(pilot.main(["--send"]), 0)
        send.assert_called_once()
        msg = send.call_args.args[0]
        self.assertEqual(msg["From"], bus.OWNER)
        self.assertEqual(msg["To"], bus.OWNER)
        self.assertEqual(msg["Subject"], "每日健康体检 2026-12-21")
        self.assertIn("blog last_success=2026-12-21", msg.get_content())
        self.assertNotIn("ir-0001730168", msg.get_content())
        with closing(sqlite3.connect(database)) as db:
            self.assertEqual(db.execute("SELECT day FROM heartbeat").fetchall(), [("2026-12-21",)])

    @patch.object(bus, "smtp_send")
    def test_http_alert_via_ack_channel(self, send, sleep):
        blog = next(f["url"] for f in sources() if f["id"] == "blog")
        self.configure_send(lambda url, *_: (429, b"private detail") if url == blog else healthy_response(url))
        self.assertEqual(pilot.main(["--send"]), 0)
        self.assertEqual(send.call_count, 2)
        alert, heartbeat = [c.args[0] for c in send.call_args_list]
        self.assertEqual(alert["To"], bus.OWNER)
        self.assertEqual(alert["Subject"], "海外源告警")
        self.assertEqual(alert.get_content().strip(), "blog HTTP=429 count=None failures=1 paused=0")
        self.assertEqual(heartbeat["Subject"], "每日健康体检 2026-12-21")

    @patch.object(bus, "smtp_send")
    def test_failed_heartbeat_redacted_and_retried(self, send, sleep):
        self.configure_send(healthy_response)
        send.side_effect = [OSError("private detail"), None]
        self.assertEqual(pilot.main(["--send"]), 1)
        self.assertNotIn("private detail", str(self.output.call_args_list))
        self.assertEqual(pilot.main(["--send"]), 0)
        self.assertEqual([c.args[0]["Subject"] for c in send.call_args_list],
                         ["每日健康体检 2026-12-21"] * 2)
