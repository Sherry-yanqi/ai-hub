import contextlib
import io
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from urllib.error import HTTPError

from ops.scripts import media_monitor as monitor


class MediaMonitorTests(unittest.TestCase):
    def setUp(self):
        self.vault = tempfile.TemporaryDirectory()
        self.addCleanup(self.vault.cleanup)
        self.root = Path(self.vault.name)
        self.sources = {
            "douyin": {"endpoint": "http://127.0.0.1:8781/posts",
                       "accounts": ["dy"], "min_likes": 100},
            "xiaohongshu": {"endpoint": "http://127.0.0.1:8782/posts",
                           "accounts": ["xhs"], "min_likes": 100},
        }
        self.item = {"id": "example", "published_at": 1760000000, "likes": 120,
                     "title": "自动化", "text": "公开文案"}
        for name, value in (("VAULT", self.root), ("read_sources", self.sources),
                            ("check_memory", 500000)):
            p = patch.object(monitor, name, value) if name == "VAULT" else patch.object(
                monitor, name, return_value=value
            )
            p.start()
            self.addCleanup(p.stop)
        p = patch.object(monitor.time, "sleep")
        p.start()
        self.addCleanup(p.stop)
        p = patch.object(monitor, "datetime", wraps=monitor.datetime)
        clock = p.start()
        self.addCleanup(p.stop)
        clock.now.side_effect = lambda tz: clock.fromtimestamp(1760000100, tz)

    @patch.object(monitor, "send_digest")
    @patch.object(monitor, "fetch_page")
    def test_daily_delivery_deduplicates_and_preserves_missing_counts(self, fetch, send):
        fetch.side_effect = [[self.item], [], [self.item], []]
        self.assertEqual(monitor.run(False), 0)
        self.assertEqual(monitor.run(False), 0)
        send.assert_called_once()
        subject, body = send.call_args.args
        self.assertEqual(subject, "[Jarvis-Sync] Grok-Media 2025-10-09")
        self.assertIn("120 / 缺测 / 缺测", body)
        self.assertIn("https://www.douyin.com/video/example", body)

    @patch.object(monitor, "send_digest")
    @patch.object(monitor, "fetch_page")
    def test_xiaohongshu_block_keeps_douyin_delivery(self, fetch, send):
        fetch.side_effect = [[self.item], HTTPError("http://localhost", 429, "", {}, None)]
        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr):
            self.assertEqual(monitor.run(False), 1)
        self.assertIn("platform=xiaohongshu account_index=1 http_status=429", stderr.getvalue())
        send.assert_called_once()
        with sqlite3.connect(self.root / "media-monitor.sqlite3") as db:
            self.assertEqual(db.execute("SELECT platform FROM watermarks").fetchall(), [("douyin",)])

    @patch.object(monitor, "send_digest", side_effect=OSError)
    @patch.object(monitor, "fetch_page")
    def test_preview_and_failed_mail_do_not_consume_new_posts(self, fetch, send):
        fetch.side_effect = [[self.item], [], [self.item], []]
        with contextlib.redirect_stdout(io.StringIO()) as preview:
            self.assertEqual(monitor.run(True), 0)
        self.assertIn("公开文案", preview.getvalue())
        send.assert_not_called()
        self.assertFalse((self.root / "media-monitor.sqlite3").exists())
        with self.assertRaises(OSError):
            monitor.run(False)
        with sqlite3.connect(self.root / "media-monitor.sqlite3") as db:
            self.assertIsNone(db.execute("SELECT name FROM sqlite_master WHERE name='watermarks'").fetchone())
