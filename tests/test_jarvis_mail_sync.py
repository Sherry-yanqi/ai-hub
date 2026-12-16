from concurrent.futures import ThreadPoolExecutor
from contextlib import redirect_stdout
from datetime import datetime, timedelta, timezone
from io import StringIO
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Barrier
import unittest
from unittest.mock import patch

from ops.scripts import jarvis_mail_sync as sync


SETTINGS = (
    "JARVIS_SMTP_HOST=smtp.example.invalid\n"
    "JARVIS_SMTP_USER=sender@example.invalid\n"
    "JARVIS_SMTP_PASS='test-only#token'\n"
    "JARVIS_MAIL_TO=recipient@example.invalid\n"
)


class JarvisMailSyncTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.env_file = self.root / ".env"
        self.state = self.root / "state" / "sent.json"
        self.enterContext(patch.dict(os.environ, {"JARVIS_MAIL_STATE_FILE": str(self.state)}, clear=True))
        self.now = datetime(2026, 12, 13, 12, tzinfo=timezone.utc)
        self.enterContext(patch.object(sync, "RESEARCH_ROOT", self.root))
        self.enterContext(patch.object(sync, "ENV_FILE", self.env_file))
        clock = self.enterContext(patch.object(sync, "datetime"))
        clock.now.return_value = self.now
        self.smtp = self.enterContext(patch.object(sync.smtplib, "SMTP_SSL"))
        self.connection = self.smtp.return_value.__enter__.return_value

    def messages(self):
        return [call.args[0] for call in self.connection.send_message.call_args_list]

    def write_file(self, relative_path, content, age_seconds=0):
        path = self.root / relative_path
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
        timestamp = self.now.timestamp() - age_seconds
        os.utime(path, (timestamp, timestamp))

    def test_dry_run_groups_recent_markdown_and_limits_each_file(self):
        self.write_file("frontier/recent.md", "前" * 15000 + "尾")
        self.write_file("reports/incoming/report.md", "投研摘要", age_seconds=86400)
        self.write_file("clues/bilibili/NO_SUBTITLE_QUEUE.md", "待补字幕")
        self.write_file("frontier/old.md", "旧记录", age_seconds=86401)
        self.write_file("frontier/future.md", "未来记录", age_seconds=-1)
        self.write_file("frontier/nested/ignored.md", "嵌套记录")
        self.write_file("frontier/ignored.txt", "文本记录")
        output = StringIO()
        with redirect_stdout(output):
            sync.main(["--dry-run"])

        self.assertEqual(
            output.getvalue(),
            "[Jarvis-Sync] 2026-12-13\n\n海外前沿\n\nfrontier/recent.md\n"
            + "前" * 15000
            + "…\n\n投研与线索\n\nreports/incoming/report.md\n投研摘要"
            "\n\nclues/bilibili/NO_SUBTITLE_QUEUE.md\n待补字幕\n",
        )
        self.smtp.assert_not_called()
        self.assertFalse(self.state.parent.exists())

    def test_digest_limits_total_body_including_headings_and_paths(self):
        for index in range(8):
            self.write_file(f"frontier/{index}.md", "前" * 15000)
        self.write_file("clues/bilibili/late.md", "待补字幕")

        body = sync.build_digest(self.now)

        self.env_file.write_text(SETTINGS, encoding="utf-8")
        sync.main([])
        self.smtp.assert_called_once()
        messages = self.messages()
        self.assertGreater(len(messages), 1)
        self.assertEqual("".join(msg.get_content() for msg in messages), body)
        self.assertTrue(body.endswith("待补字幕"))
        for i, msg in enumerate(messages, 1):
            self.assertEqual(msg["Subject"], f"[Jarvis-Sync] 2026-12-13 ({i}/{len(messages)})")
            self.assertLessEqual(len(msg.as_bytes()), 80 * 1024)

    def test_send_digest_limits_serialized_mime_and_preserves_normalized_text(self):
        self.env_file.write_text(SETTINGS, encoding="utf-8")
        cases = (
            ("中" * 40000, True),
            ("中文段落。\n\n" * 2000, False),
            ("a" * 90000, True),
            ("段落🎬\r\n\r\n" * 10000, True),
            ("中" * 22000, True),  # Under 80 KiB before MIME encoding.
        )
        for i, (body, split) in enumerate(cases):
            with self.subTest(i=i):
                self.smtp.reset_mock()
                subject = f"转卖商机扫描 {i}"
                sync.send_digest(subject, body, recipient="other@example.invalid", env_file=self.env_file)
                self.smtp.assert_called_once()
                self.connection.login.assert_called_once()
                messages = self.messages()
                self.assertTrue(messages)
                self.assertEqual(len(messages) > 1, split)
                self.assertEqual("".join(msg.get_content() for msg in messages), body.replace("\r\n", "\n"))
                for msg in messages:
                    self.assertEqual(msg["To"], "other@example.invalid")
                    self.assertLessEqual(len(msg.as_bytes()), 80 * 1024)

    def test_same_day_exact_subject_force_and_retention(self):
        self.env_file.write_text(SETTINGS, encoding="utf-8")
        self.state.parent.mkdir()
        self.state.write_text(json.dumps({"2026-11-28|old": True, "2026-11-29|keep": True}))
        sync.send_digest("主题|A", "原文")
        with redirect_stdout(StringIO()) as log:
            sync.send_digest("主题|A", "更新")
        self.assertIn("2026-12-13|主题|A", log.getvalue())
        self.smtp.assert_called_once()
        self.connection.send_message.assert_called_once()
        self.assertEqual(set(json.loads(self.state.read_text())), {"2026-11-29|keep", "2026-12-13|主题|A"})
        sync.send_digest("主题|A", "重发", force=True)
        sync.send_digest("主题|a", "不同主题")
        sync.datetime.now.return_value = self.now + timedelta(days=1)
        sync.send_digest("主题|A", "次日")
        self.assertEqual([msg.get_content() for msg in self.messages()], ["原文", "重发", "不同主题", "次日"])

    def test_retry_after_failure_only_sends_unsent_parts(self):
        self.env_file.write_text(SETTINGS, encoding="utf-8")
        body = "a" * 90000
        self.connection.send_message.side_effect = [None, OSError("SMTP failure")]
        with self.assertRaises(OSError):
            sync.send_digest("长文", body)
        self.assertEqual(set(json.loads(self.state.read_text())), {"2026-12-13|长文 (1/2)"})
        self.connection.send_message.reset_mock(side_effect=True)
        sync.send_digest("长文", body)
        self.assertEqual([msg["Subject"] for msg in self.messages()], ["长文 (2/2)"])

    def test_invalid_state_does_not_allow_an_untracked_send(self):
        self.env_file.write_text(SETTINGS, encoding="utf-8")
        self.state.parent.mkdir()
        self.state.write_text("[]")
        with self.assertRaises(ValueError):
            sync.send_digest("主题", "正文")
        self.smtp.assert_not_called()
        self.assertEqual(self.state.read_text(), "[]")

    def test_concurrent_senders_share_the_same_lock(self):
        self.env_file.write_text(SETTINGS, encoding="utf-8")
        barrier = Barrier(2, timeout=5)
        flock = sync.fcntl.flock

        def synchronized_lock(file, operation):
            if operation == sync.fcntl.LOCK_EX:
                barrier.wait()
            return flock(file, operation)

        with patch.object(sync.fcntl, "flock", side_effect=synchronized_lock), ThreadPoolExecutor(2) as pool:
            jobs = [pool.submit(sync.send_digest, "并发", "正文") for _ in range(2)]
            for job in jobs:
                job.result()
        self.smtp.assert_called_once()
        self.connection.send_message.assert_called_once()

    def test_cli_paths_override_environment_and_force_resends(self):
        self.write_file("env/frontier/recent.md", "环境路径")
        self.write_file("cli/frontier/recent.md", "命令行路径")
        self.write_file("env/settings", SETTINGS)
        self.write_file("cli/settings", SETTINGS + "JARVIS_SMTP_PORT=2465\n")
        with patch.dict(os.environ, {
            "JARVIS_RESEARCH_ROOT": str(self.root / "env"),
            "JARVIS_ENV_FILE": str(self.root / "env/settings"),
        }):
            sync.main([])
            sync.main(["--root", str(self.root / "cli"), "--env-file", str(self.root / "cli/settings"), "--force"])
        self.assertEqual([call.args[1] for call in self.smtp.call_args_list], [465, 2465])
        first, second = self.messages()
        self.assertIn("环境路径", first.get_content())
        self.assertIn("命令行路径", second.get_content())

    def test_long_unbroken_unicode_paragraph(self):
        body = "视频🎬" * 20000
        parts = list(sync.batches(body))
        self.assertEqual("".join(parts), body)
        self.assertTrue(all(len(part.encode()) <= 80 * 1024 for part in parts))

    def test_no_updates_exits_without_credentials_or_smtp(self):
        self.write_file("frontier/old.md", "旧记录", age_seconds=86401)
        output = StringIO()
        with redirect_stdout(output):
            sync.main([])
        self.assertEqual(output.getvalue(), "")
        self.smtp.assert_not_called()

    def test_smtp_ssl_uses_configured_credentials_and_port(self):
        self.write_file("frontier/recent.md", "前沿摘要")
        for port_line, expected_port in (("", 465), ("JARVIS_SMTP_PORT=2465\n", 2465)):
            with self.subTest(port=expected_port):
                self.smtp.reset_mock()
                self.env_file.write_text(SETTINGS + port_line, encoding="utf-8")
                sync.main(["--force"])
                self.assertEqual(self.smtp.call_args.args, ("smtp.example.invalid", expected_port))
                connection = self.smtp.return_value.__enter__.return_value
                connection.login.assert_called_once_with("sender@example.invalid", "test-only#token")
                connection.send_message.assert_called_once()
                message = connection.send_message.call_args.args[0]
                self.assertEqual(message["Subject"], "[Jarvis-Sync] 2026-12-13")
                self.assertEqual(message["From"], "sender@example.invalid")
                self.assertEqual(message["To"], "recipient@example.invalid")
                self.assertEqual(message.get_content_type(), "text/plain")
                self.assertIn("前沿摘要", message.get_content())
