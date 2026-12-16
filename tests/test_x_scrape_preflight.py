from concurrent.futures import ThreadPoolExecutor
from contextlib import redirect_stderr, redirect_stdout
from datetime import datetime, timedelta, timezone
from email.message import EmailMessage
from io import StringIO
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Barrier
from types import SimpleNamespace
import unittest
from unittest.mock import call, patch

from ops.scripts import x_scrape_preflight as preflight


NOW = datetime(2026, 12, 16, 12, tzinfo=timezone.utc)


class PreflightTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.lessons = self.root / "LESSONS.md"
        self.input = self.root / "candidates.json"
        self.state = self.root / "data" / "state.json"

    def cli(self, *args):
        with redirect_stdout(StringIO()) as output:
            self.assertEqual(preflight.main(list(args)), 0)
        return json.loads(output.getvalue())

    def filter_tasks(self, *options):
        return self.cli("filter-tasks", "--lessons", str(self.lessons), *options)

    def mailbox(self):
        self.enterContext(patch.dict(os.environ, {
            "JARVIS_IMAP_USER": "reader@example.invalid", "JARVIS_IMAP_PASS": "mock",
            "JARVIS_IMAP_HOST": "imap.example.invalid",
        }, clear=True))
        client = self.enterContext(patch.object(preflight.imaplib, "IMAP4_SSL"))
        mail = client.return_value.__enter__.return_value
        mail.select.return_value = ("OK", [b"5"])

        def command(action, *args):
            if action == "search":
                return "OK", [b"11 12 13 14 15"]
            if action == "store":
                return "OK", [None]
            self.assertEqual(action, "fetch")
            uid, query = args
            self.assertEqual(query, "(BODY.PEEK[])")
            message = EmailMessage()
            message["Subject"] = "[Jarvis-Task-Grok] 任务" if uid != "15" else "其他任务"
            message["Date"] = NOW
            message.set_content("作者清单")
            if uid == "12":
                message.add_attachment(b"reader", maintype="text", subtype="html", filename="index.html")
            if uid == "13":
                inner = EmailMessage()
                inner.set_content("嵌套")
                inner.add_attachment(b"reader", maintype="text", subtype="html",
                                     disposition="inline", filename="dir/INDEX.HTML")
                message.add_attachment(inner)
            if uid == "14":
                message.add_attachment("附件内容", filename="notes.txt")
            return "OK", [(b"BODY[]", message.as_bytes()), b")"]

        mail.uid.side_effect = command
        return mail

    def test_read_only_peek_excludes_reader_and_returns_only_task_text(self):
        mail = self.mailbox()
        result = self.filter_tasks()
        mail.select.assert_called_once_with("INBOX", readonly=True)
        self.assertEqual(mail.uid.call_args_list, [
            call("search", None, "UNSEEN", "SUBJECT", '"[Jarvis-Task-Grok]"'),
            *(call("fetch", str(uid), "(BODY.PEEK[])") for uid in range(11, 16)),
        ])
        self.assertEqual(result["acked_uids"], [])
        self.assertEqual(result["tasks"], [
            {"uid": uid, "subject": "[Jarvis-Task-Grok] 任务", "text": "作者清单\n",
             "date": "Wed, 16 Dec 2026 12:00:00 +0000"} for uid in ("11", "14")
        ])

    def test_html_body_without_index_attachment_is_a_task(self):
        message = EmailMessage()
        message["Subject"] = "[Jarvis-Task-Grok] HTML"
        message.set_content("<p>甲 &amp; 乙<br>作者</p>", subtype="html")
        task = preflight.parse_task("10", message.as_bytes())
        self.assertEqual(task["text"], "甲 & 乙\n作者")
        message.set_param("name", "index.html")
        self.assertIsNone(preflight.parse_task("10", message.as_bytes()))

    def test_ack_whitelists_only_requested_eligible_uids(self):
        mail = self.mailbox()
        result = self.filter_tasks("--ack-uids", "11,12", "13", "15", "999")
        mail.select.assert_called_once_with("INBOX", readonly=False)
        self.assertEqual(result["acked_uids"], ["11"])
        stores = [c for c in mail.uid.call_args_list if c.args[0] == "store"]
        self.assertEqual(stores, [call("store", "11", "+FLAGS.SILENT", r"(\Seen)")])

    def test_reader_only_ack_does_not_store(self):
        mail = self.mailbox()
        self.assertEqual(self.filter_tasks("--ack-uids", "12,13")["acked_uids"], [])
        self.assertFalse(any(c.args[0] == "store" for c in mail.uid.call_args_list))

    def test_failed_search_is_not_reported_as_empty_inbox(self):
        mail = self.mailbox()
        mail.uid.side_effect = None
        mail.uid.return_value = ("NO", [b"error"])
        with redirect_stderr(StringIO()), self.assertRaises(SystemExit) as error:
            self.filter_tasks("--ack-uids", "11")
        self.assertEqual(error.exception.code, 1)
        mail.uid.assert_called_once()

    def test_offline_lessons_missing_and_line_limit(self):
        with patch.object(preflight.imaplib, "IMAP4_SSL") as client:
            result = self.filter_tasks("--dry-run", "--ack-uids", "12")
            self.assertIn("不存在", result["warnings"][0])
            self.assertEqual(result["acked_uids"], [])
            self.assertFalse(self.lessons.exists())
            for count in (50, 51):
                text = "需核对\n" * count
                self.lessons.write_text(text, encoding="utf-8")
                result = self.filter_tasks("--dry-run")
                self.assertEqual(result["lessons"], text)
                if count == 50:
                    self.assertEqual(result["warnings"], [])
                else:
                    self.assertIn("超过 50 行，请精简", result["warnings"][0])
            client.assert_not_called()

    def dedup(self, *options):
        return self.cli("dedup-authors", "--input", str(self.input), "--state", str(self.state), *options)

    def test_preview_normalizes_handles_preserving_order_and_metadata_without_writes(self):
        self.input.write_text(json.dumps([" @Author ", "AUTHOR", {"handle": " @NEXT ", "rank": 1}]))
        result = self.dedup("--days", "7")
        self.assertEqual(result["candidates"], ["author", {"handle": "next", "rank": 1}])
        self.assertEqual(result["skipped"], ["author"])
        self.assertFalse(result["committed"])
        self.assertFalse(self.state.parent.exists())

    def test_exact_rolling_window_commit_prunes_without_refreshing_skipped(self):
        self.state.parent.mkdir()
        recent = NOW - timedelta(days=6, hours=23)
        expired = NOW - timedelta(days=7, seconds=1)
        original = json.dumps({
            " @Author ": recent.isoformat(), "expired": expired.isoformat(),
            "boundary": (NOW - timedelta(days=7)).isoformat(), "obsolete": expired.isoformat(),
        })
        self.state.write_text(original)
        self.input.write_text(json.dumps(["author", " @Expired ", "Boundary"]))
        with patch.object(preflight, "datetime", wraps=datetime) as clock:
            clock.now.return_value = NOW
            preview = self.dedup()
            self.assertEqual(preview["candidates"], ["expired", "boundary"])
            self.assertEqual(preview["skipped"], ["author"])
            self.assertEqual(self.state.read_text(), original)
            self.assertEqual(list(self.state.parent.iterdir()), [self.state])
            result = self.dedup("--commit")
            self.assertEqual(result["candidates"], preview["candidates"])
            self.assertTrue(result["committed"])
            self.assertEqual(json.loads(self.state.read_text()), {
                "author": recent.isoformat(), "expired": NOW.isoformat(), "boundary": NOW.isoformat(),
            })
            self.assertEqual(self.dedup()["candidates"], [])
            self.assertEqual(self.dedup("--days", "6")["candidates"], ["author"])

    def test_concurrent_commits_select_each_author_once(self):
        self.input.write_text('["@Author"]')
        args = SimpleNamespace(input=self.input, state=self.state, commit=True, days=7)
        barrier = Barrier(2, timeout=5)
        flock = preflight.fcntl.flock

        def synchronize(file, operation):
            self.assertEqual(operation, preflight.fcntl.LOCK_EX)
            barrier.wait()
            return flock(file, operation)

        with patch.object(preflight.fcntl, "flock", side_effect=synchronize) as lock, ThreadPoolExecutor(2) as pool:
            results = list(pool.map(preflight.dedup_authors, [args, args]))
        self.assertEqual(lock.call_count, 2)
        self.assertCountEqual([item["candidates"] for item in results], [["author"], []])
        self.assertEqual(list(json.loads(self.state.read_text())), ["author"])

    def test_invalid_state_is_not_overwritten(self):
        self.input.write_text('["@author"]')
        self.state.parent.mkdir()
        self.state.write_text('{"author": "invalid"}')
        with redirect_stderr(StringIO()), self.assertRaises(SystemExit):
            self.dedup("--commit")
        self.assertEqual(self.state.read_text(), '{"author": "invalid"}')

    def test_failed_atomic_replace_preserves_state_and_removes_temporary_file(self):
        self.state.parent.mkdir()
        self.state.write_text("{}")
        with patch.object(Path, "replace", side_effect=OSError("failed")), self.assertRaises(OSError):
            preflight.save_state(self.state, {"author": NOW.isoformat()})
        self.assertEqual(self.state.read_text(), "{}")
        self.assertEqual(list(self.state.parent.iterdir()), [self.state])
