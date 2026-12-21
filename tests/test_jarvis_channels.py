"""Offline delivery exercises. Never contact a mailbox, a host, or GitHub."""
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from email.message import EmailMessage
import os
from pathlib import Path
import sqlite3
from subprocess import CompletedProcess
from tempfile import TemporaryDirectory
from threading import Barrier
import unittest
from unittest.mock import MagicMock, Mock, call, patch

from scripts import jarvis_bus_ack as bus
from scripts import jarvis_channels as channels


NOW = datetime(2026, 12, 21, 13, tzinfo=timezone.utc)
ORDER = "sample-101"
REPO = "Sherry-yanqi/ai-hub"
TASK = "请为公开示例增加单元测试。"
LINK = f"https://github.com/{REPO}/issues/42"


def issue(number=42, **overrides):
    return {"number": number, "state": "open", "labels": [{"name": "runner:codex"}],
            "created_at": NOW.isoformat(), "title": ORDER, "body": f"Order-ID: {ORDER}", **overrides}


def message(prefix, content, order=ORDER, sender=bus.OWNER):
    msg = EmailMessage()
    msg["From"] = sender
    msg["Subject"] = prefix + " example"
    msg.set_content(f"Order-ID: {order}\n目标仓库：{REPO}\n{content}")
    msg.add_attachment(b"not-public", maintype="application", subtype="octet-stream")
    return msg.as_bytes()


class ChannelTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.dict(os.environ, {}, clear=True))
        self.db = sqlite3.connect(":memory:")
        self.addCleanup(self.db.close)
        self.receive, self.legacy, self.send, self.api = Mock(), Mock(), Mock(), Mock()
        self.bridge = bus.Bridge(self.db, self.receive, self.legacy, self.send, api=self.api)
        self.channel = self.bridge.channels

    def deliver(self, prefix, content, **kwargs):
        self.bridge.handle("123", [rb"\Sent"], message(prefix, content, **kwargs))
        self.legacy.assert_not_called()
        return self.send.call_args.args[0]

    @patch.object(bus.imaplib, "IMAP4_SSL")
    def test_inbox_three_prefixes_still_read_only(self, imap):
        os.environ["GMAIL_APP_PASSWORD"] = "offline"
        client = imap.return_value.__enter__.return_value
        client.login.return_value = client.select.return_value = ("OK", [])
        client.uid.side_effect = [("OK", [b"1"]), ("OK", [rb"1 (X-GM-MSGID 23 X-GM-LABELS (\Sent))"]),
                                  ("OK", [(b"BODY[]", b"example")])]
        self.assertEqual(list(bus.inbox()), [("23", [rb"\Sent"], b"example")])
        client.select.assert_called_once_with("INBOX", readonly=True)
        query = client.uid.call_args_list[0].args[2]
        for prefix in (bus.PREFIX, channels.ECS, channels.CODEX):
            self.assertIn(f'SUBJECT "{prefix[1:-1]}"', query)
        self.assertIn("BODY.PEEK[]", client.uid.call_args.args[2])

    def test_authentication_precedes_both_new_channels(self):
        with patch.object(channels, "ecs_action") as action, self.assertLogs(bus.LOG, "ERROR"):
            for prefix in (channels.ECS, channels.CODEX):
                for labels, sender in (([rb"\SentFake"], bus.OWNER), ([rb"\Sent"], "other@example.invalid")):
                    self.bridge.handle("3", labels, message(prefix, "Action: health", sender=sender))
                    self.assertIn("防伪校验失败", self.send.call_args.args[0]["Subject"])
            action.assert_not_called()
        self.api.assert_not_called()
        self.legacy.assert_not_called()

    def test_grok_priority_even_when_subject_mentions_new_prefixes(self):
        self.legacy.return_value = LINK
        raw = message(bus.PREFIX + " " + channels.ECS + channels.CODEX, TASK)
        self.receive.return_value = [("1", [rb"\Sent"], raw)]
        self.bridge.poll()
        self.bridge.poll()
        self.legacy.assert_called_once_with(REPO, ORDER)
        self.api.assert_not_called()
        self.send.assert_called_once()
        self.assertEqual(self.send.call_args.args[0]["Subject"], f"[Jarvis-Feedback] Grok｜ACK {ORDER}")

    def test_logs_fixed_argv_default_cap_and_redaction(self):
        result = CompletedProcess([], 0, "healthy\ncontact user@example.invalid\n"
                                  "key=short\nauth: short\npwd=short\n"
                                  "Authorization: Bearer private\nGITHUB_TOKEN=sample\npassword: secret\n")
        with patch.object(channels.subprocess, "run", return_value=result) as run:
            for value, expected in (("", "50"), ("\n行数：201", "200"), ("\nLines: 8", "8")):
                receipt = self.deliver(channels.ECS, "动作：logs\n服务：ai-hub-dashboard-api" + value)
                argv = run.call_args.args[0]
                self.assertEqual(argv, ["/usr/bin/journalctl", "--no-pager", "--quiet", "--output=short-iso",
                                        "--lines", expected, "--unit", "ai-hub-dashboard-api.service"])
                self.assertFalse(run.call_args.kwargs.get("shell"))
                self.assertTrue(run.call_args.kwargs["timeout"] > 0)
                self.assertTrue(receipt["Subject"].startswith("[Jarvis-Feedback] ECS｜回执"))
                self.assertEqual(receipt["To"], bus.OWNER)
                body = receipt.get_content()
                for value in (ORDER, "动作: logs", "耗时:", "healthy"):
                    self.assertIn(value, body)
                for value in ("user@example", "private", "GITHUB_TOKEN", "password", "secret", "short"):
                    self.assertNotIn(value, body)
        self.api.assert_not_called()

    def test_status_units_poller_and_unknown_restart_count(self):
        with (patch.object(channels, "_poller", return_value=("123", None)),
              patch.object(channels, "_read", return_value="ActiveState=active\nNRestarts=3") as read):
            body = self.deliver(channels.ECS, "Action: status").get_content()
        self.assertEqual([c.args[0][-1] for c in read.call_args_list],
                         ["ai-hub-webhook-deploy.service", "ai-hub-dashboard-api.service"])
        self.assertIn("run_poller.sh: state=running pid=123 NRestarts=unknown", body)
        self.assertEqual(body.count("NRestarts=3"), 2)

    def test_poller_logs_limited_to_its_pid(self):
        with (patch.object(channels, "_poller", return_value=("456", "shared.service")),
              patch.object(channels, "_read", return_value="healthy") as read):
            self.deliver(channels.ECS, "Action: logs\nService: run_poller.sh")
        self.assertEqual(read.call_args.args[0][-1], "_PID=456")

    def test_poller_restart_count_only_for_own_unit(self):
        with (patch.object(channels, "_poller", return_value=("456", "poller.service")),
              patch.object(channels, "_read") as read):
            for pid, expected in (("456", "3"), ("999", "unknown")):
                read.return_value = f"ActiveState=active\nMainPID={pid}\nNRestarts=3"
                body = self.deliver(channels.ECS, "Action: status").get_content()
                self.assertIn(f"NRestarts={expected}", body.split("run_poller.sh:")[1])

    def test_health_only_connects_to_local_ports(self):
        with (patch.object(channels.socket, "create_connection", side_effect=[MagicMock(), OSError]) as connect,
              patch.object(Path, "read_text", return_value="MemTotal: 4096 kB\nMemAvailable: 512 kB\n")):
            body = self.deliver(channels.ECS, "Action: health").get_content()
        self.assertEqual(connect.call_args_list, [
            call(("127.0.0.1", 8765), timeout=2), call(("127.0.0.1", 8766), timeout=2)])
        for field in ("disk_free", "MemTotal", "MemAvailable", "load=", "8765: up", "8766: down"):
            self.assertIn(field, body)

    def test_unknown_ambiguous_or_injected_actions_never_run(self):
        with patch.object(channels.subprocess, "run") as run:
            for content in ("Action: restart", "Action: merge", "Action: status; whoami",
                            "Action: logs\nService: other", "Action: logs\nService: run_poller.sh; id",
                            "Action: logs\nService: ai-hub-dashboard-api\nLines: -1",
                            "Action: logs\nService: ai-hub-webhook-deploy\nLines: 10 --follow",
                            "Action: health\ncommand: id", "Action: queue\n动作: status", "Action: status\nid"):
                with self.subTest(content=content):
                    msg = self.deliver(channels.ECS, content)
                    self.assertTrue(msg["Subject"].startswith("[Jarvis-Alert]"))
                    self.assertNotIn(content, msg.get_content())
            run.assert_not_called()
        self.api.assert_not_called()

    def test_queue_is_read_only_excludes_pr_and_reports_timeouts(self):
        self.api.side_effect = [[issue(), issue(43), issue(44, pull_request={}),
                                 issue(45, labels=[]), issue(46, state="closed")],
                                [{"draft": True, "body": "Refs #43"}]]
        with patch.object(channels, "datetime", wraps=datetime) as clock:
            clock.now.return_value = NOW + timedelta(minutes=31)
            body = self.deliver(channels.ECS, "Action: queue").get_content()
        self.assertIn("open runner:codex: 2", body)
        self.assertIn(LINK + " timeout", body)
        self.assertIn("issues/43 draft", body)
        for query in self.api.call_args_list:
            self.assertEqual(len(query.args), 1)

    def test_codex_fixed_issue_label_public_task_and_optional_mention(self):
        for order, mention in (("one", "@codex\n"), ("two", "")):
            self.api.side_effect = [[], issue(42 if order == "one" else 43)]
            receipt = self.deliver(channels.CODEX, TASK, order=order)
            self.api.assert_called_with(REPO + "/issues", {
                "title": order, "labels": ["runner:codex"],
                "body": f"{mention}Order-ID: {order}\n\n{TASK}"})
            self.assertIn("[Jarvis-Feedback] Codex", receipt["Subject"])
            os.environ["JARVIS_CODEX_MENTION"] = "0"

    def test_codex_private_or_cross_repository_request_never_published(self):
        for text in ("user@example.invalid", "目标仓库: other/repo", "token: private",
                     "Order-ID: other", "@codex extra"):
            msg = self.deliver(channels.CODEX, text)
            self.assertTrue(msg["Subject"].startswith("[Jarvis-Alert]"))
            self.assertNotIn(text, msg.get_content())
        self.api.assert_not_called()

    def test_blocked_by_open_runner_on_second_page(self):
        self.api.side_effect = [[issue(pull_request={})] * 100, [issue()]]
        result = self.deliver(channels.CODEX, TASK)
        self.assertIn("排队阻塞", result["Subject"])
        self.assertIn(LINK, result.get_content())
        self.assertEqual(self.api.call_args_list, [
            call(f"{REPO}/issues?state=open&labels=runner:codex&per_page=100&page={page}") for page in (1, 2)])

    def test_smtp_retry_reuses_persisted_issue_and_ack(self):
        self.api.side_effect = [[], issue()]
        self.send.side_effect = [OSError, None]
        with self.assertRaises(OSError):
            self.deliver(channels.CODEX, TASK)
        restarted = bus.Bridge(self.db, self.receive, self.legacy, self.send, api=self.api)
        restarted.handle("2", [rb"\Sent"], message(channels.CODEX, TASK))
        restarted.handle("3", [rb"\Sent"], message(channels.CODEX, TASK))
        self.assertEqual(self.send.call_count, 2)
        self.assertEqual(self.api.call_count, 2)
        self.assertIn(LINK, self.send.call_args.args[0].get_content())

    def test_missing_label_alerts_without_duplicate_creation(self):
        self.api.side_effect = [[], issue(labels=[])]
        self.channel.submit(ORDER, TASK)
        self.channel.submit(ORDER, TASK)
        self.send.assert_called_once()
        self.assertIn("[Jarvis-Alert]", self.send.call_args.args[0]["Subject"])
        self.assertEqual(self.api.call_count, 2)

    def test_timeout_strictly_after_thirty_minutes_once_even_after_restart(self):
        self.api.side_effect = [[], issue(), issue(), [
            {"draft": False, "body": "Refs #42"}, {"draft": True, "body": "other/project#42 and #420"}]]
        self.deliver(channels.CODEX, TASK)
        self.channel.watch(NOW + timedelta(minutes=30))
        self.assertEqual(self.api.call_count, 2)
        self.channel.watch(NOW + timedelta(minutes=30, seconds=1))
        channels.Channels(self.db, self.bridge.mail, self.api).watch(NOW + timedelta(hours=2))
        self.assertEqual(self.send.call_count, 2)
        alert = self.send.call_args.args[0]
        self.assertIn("[Jarvis-Alert]", alert["Subject"])
        self.assertIn(LINK, alert.get_content())
        self.assertIn("人工核查", alert.get_content())

    def test_matching_draft_suppresses_timeout_via_poll(self):
        old = issue(created_at=(datetime.now(timezone.utc) - timedelta(hours=1)).isoformat())
        self.api.side_effect = [[], old, old, [{"draft": True, "body": "Refs " + LINK}]]
        self.receive.return_value = [("1", [rb"\Sent"], message(channels.CODEX, TASK))]
        self.bridge.poll()
        self.assertEqual(self.api.call_count, 4)
        self.send.assert_called_once()
        self.assertIn("ACK", self.send.call_args.args[0]["Subject"])

    def test_watch_failure_stays_due_and_does_not_interrupt_grok(self):
        old = issue(created_at=(datetime.now(timezone.utc) - timedelta(hours=1)).isoformat())
        self.api.side_effect = [[], old, bus.HTTPException("sensitive"), old, []]
        self.deliver(channels.CODEX, TASK)
        self.receive.return_value = [("2", [rb"\Sent"], message(bus.PREFIX, TASK))]
        self.legacy.return_value = LINK
        with self.assertLogs(bus.LOG, "ERROR") as log:
            self.bridge.poll()
        self.assertNotIn("sensitive", str(log.output))
        self.legacy.assert_called_once_with(REPO, ORDER)
        self.bridge.poll()
        self.assertIn("超过 30 分钟", self.send.call_args.args[0]["Subject"])

    def test_read_only_dry_run(self):
        # Memory-only inbox, GitHub, SQLite and outbox. No live credentials.
        self.receive.return_value = [
            (str(i), [rb"\Sent"], message(prefix, content, order=f"dry-{i}"))
            for i, (prefix, content) in enumerate([
                (channels.ECS, "动作：queue"), (channels.ECS, "动作：restart"),
                (channels.CODEX, TASK), (channels.CODEX, TASK), (bus.PREFIX, TASK)])]
        self.api.side_effect = [[], [], issue(), [issue()], issue(), []]
        self.legacy.return_value = LINK
        with patch.object(channels, "datetime", wraps=datetime) as clock:
            clock.now.return_value = NOW
            self.bridge.poll()
            clock.now.return_value = NOW + timedelta(minutes=31)
            self.bridge.poll()
            self.bridge.poll()
        subjects = [c.args[0]["Subject"] for c in self.send.call_args_list]
        self.assertEqual(len(subjects), 6)
        for subject, expected in zip(subjects, ("ECS｜回执", "拒绝", "Codex｜ACK", "排队阻塞",
                                                "Grok｜ACK", "超过 30 分钟")):
            self.assertIn(expected, subject)
        self.assertEqual(sum(len(c.args) == 2 for c in self.api.call_args_list), 1)

    def test_single_flight_across_connections(self):
        barrier = Barrier(2, timeout=5)
        opened, replies = [], []

        def api(path, payload=None):
            if payload is None:
                return list(opened)
            row = issue(title=payload["title"], body=payload["body"])
            opened.append(row)
            return row

        with TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "test.sqlite"

            def submit(order):
                db = sqlite3.connect(db_path)
                try:
                    client = channels.Channels(db, lambda subject, body: replies.append(subject), api)
                    barrier.wait()
                    client.submit(order, TASK)
                finally:
                    db.close()

            with ThreadPoolExecutor(2) as pool:
                list(pool.map(submit, ["one", "two"]))
        self.assertEqual(len(opened), 1)
        self.assertEqual(sum("排队阻塞" in subject for subject in replies), 1)
        self.assertEqual(sum("ACK" in subject for subject in replies), 1)
