from contextlib import redirect_stdout
from datetime import datetime, timezone
from io import StringIO
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from ops.scripts import jarvis_mail_sync as sync


class JarvisMailSyncTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.env_file = self.root / ".env"
        self.now = datetime(2026, 12, 13, 12, tzinfo=timezone.utc)
        self.enterContext(patch.object(sync, "RESEARCH_ROOT", self.root))
        self.enterContext(patch.object(sync, "ENV_FILE", self.env_file))
        clock = self.enterContext(patch.object(sync, "datetime"))
        clock.now.return_value = self.now
        self.smtp = self.enterContext(patch.object(sync.smtplib, "SMTP_SSL"))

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

    def test_digest_limits_total_body_including_headings_and_paths(self):
        for index in range(8):
            self.write_file(f"frontier/{index}.md", "前" * 15000)
        self.write_file("clues/bilibili/late.md", "待补字幕")

        body = sync.build_digest(self.now)

        with patch.object(sync, "send_digest") as send:
            sync.main([])
        parts = [call.args[1] for call in send.call_args_list]
        self.assertGreater(len(parts), 1)
        self.assertEqual("".join(parts), body)
        self.assertTrue(body.endswith("待补字幕"))
        for i, call in enumerate(send.call_args_list, 1):
            self.assertEqual(call.args[0], f"[Jarvis-Sync] 2026-12-13 ({i}/{len(parts)})")
            self.assertLessEqual(len(call.args[1].encode()), 80 * 1024)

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
        settings = (
            "JARVIS_SMTP_HOST=smtp.example.invalid\n"
            "JARVIS_SMTP_USER=sender@example.invalid\n"
            "JARVIS_SMTP_PASS='test-only#token'\n"
            "JARVIS_MAIL_TO=recipient@example.invalid\n"
        )
        for port_line, expected_port in (("", 465), ("JARVIS_SMTP_PORT=2465\n", 2465)):
            with self.subTest(port=expected_port):
                self.smtp.reset_mock()
                self.env_file.write_text(settings + port_line, encoding="utf-8")
                sync.main([])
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
