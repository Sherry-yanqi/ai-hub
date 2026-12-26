import json
import sqlite3
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import Mock

from scripts.jarvis_channels import Channels, draft_body
from scripts.jarvis_spool import Spool
from scripts.jarvis_bus_ack import Bridge
from scripts.guards.pr_body import errors


class QueueTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.db = sqlite3.connect(self.root / "state.sqlite")
        self.addCleanup(self.db.close)
        self.queue = Spool(self.db)
        self.channel = Channels(self.db, Mock(), codex=True, spool=self.queue)
        self.mail = Mock()
        self.bridge = Bridge(self.db, Mock(), Mock(), Mock(), self.channel)
        self.channel.submit("a", "sample text", self.mail, "1")

    def test_worker_does_not_block_intake_or_replay(self):
        started, release = threading.Event(), threading.Event()

        def runner(order, task, mail):
            started.set()
            release.wait(4)
            return {"status": "pr_created", "pr_number": 81}

        def work():
            db = sqlite3.connect(self.root / "state.sqlite")
            try:
                Spool(db).process_one(runner, self.mail)
            finally:
                db.close()

        thread = threading.Thread(target=work)
        thread.start()
        try:
            self.assertTrue(started.wait(2))
            self.channel.submit("a", "duplicate", self.mail, "2")
            self.channel.submit("b", "another", self.mail, "3")
            self.assertEqual(self.queue.snapshot(self.root, 0)["codex"], {"running": 1, "queued": 1})
            self.assertNotIn("another", (self.root / "jarvis_status.json").read_text())
        finally:
            release.set()
            thread.join(5)
        self.assertEqual(self.db.execute("SELECT number FROM codex_orders WHERE order_id='a'").fetchone(), (81,))
        self.assertIsNone(self.db.execute("SELECT task FROM jarvis_jobs WHERE order_id='a'").fetchone()[0])
        self.mail.assert_not_called()

    def test_unknown_outcome(self):
        runner = Mock(side_effect=TimeoutError)
        self.queue.process_one(runner, self.mail)
        self.assertFalse(self.queue.process_one(runner, self.mail))
        self.assertEqual(runner.call_count, 1)
        self.assertEqual(self.queue.snapshot(self.root, 1)["codex"], {"unknown": 1})
        self.mail.assert_called_once()

    def test_recovery(self):
        with self.db:
            self.db.execute("UPDATE jarvis_jobs SET state='running', task=NULL")
        self.assertEqual(self.queue.recover(), 1)
        self.assertFalse(self.queue.process_one(self.fail, self.mail))
        self.assertEqual(self.queue.recover(), 0)

    def test_body_never_leaks_raw_output_or_exempts_frontend(self):
        output = "private text\nRan 3 tests in 1.000s\nOK"
        body = draft_body("abc", "b"*40, ["scripts/sample.py"], output, 1)
        self.assertIn("Ran 3 tests", body)
        self.assertNotIn("private text", body)
        self.assertFalse(list(errors(body, False)))
        ui = draft_body("abc", "b"*40, ["dashboard.html"], output, 1)
        self.assertTrue(list(errors(ui, True)))
        self.assertNotIn("无前端改动", ui)
