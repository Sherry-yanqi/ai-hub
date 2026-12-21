import json
import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

from scripts import overseas_phase1_pilot as pilot
from scripts.overseas_phase1 import run, sources

AGENT = "Example contact@example.org"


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
    @patch("scripts.overseas_phase1_pilot.smtp_sender")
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

    @patch("scripts.overseas_phase1_pilot.smtplib.SMTP_SSL")
    @patch("scripts.overseas_phase1_pilot.run")
    def test_send_fixed_recipient_and_failure(self, execute, smtp, sleep):
        with tempfile.TemporaryDirectory() as folder:
            env = dict(SEC_USER_AGENT=AGENT, VAULT_DIR=folder, SMTP_HOST="example.org",
                       SMTP_USER="test@example.org", SMTP_PASSWORD="dummy")

            def deliver(db, send, **kwargs):
                db.execute("CREATE TABLE IF NOT EXISTS health(source,status,count,paused)")
                send("test", "body")
                return []

            execute.side_effect = deliver
            with patch.object(pilot.os, "environ", env), patch("builtins.print") as output:
                self.assertEqual(pilot.main(["--send"]), 0)
                self.assertTrue((Path(folder) / "overseas_phase1.sqlite3").exists())
                client = smtp.return_value.__enter__.return_value
                args, kwargs = client.send_message.call_args
                self.assertEqual(args[0]["To"], "fangxiacn@gmail.com")
                self.assertEqual(kwargs["to_addrs"], ["fangxiacn@gmail.com"])
                client.login.side_effect = OSError("private detail")
                self.assertEqual(pilot.main(["--send"]), 1)
                self.assertNotIn("private detail", str(output.call_args_list))
