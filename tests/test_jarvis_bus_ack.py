import os
import sqlite3
import tempfile
import unittest
from email.message import EmailMessage
from pathlib import Path
from unittest.mock import Mock, call, patch

from scripts import jarvis_bus_ack as bus

REPO = "Sherry-yanqi/ai-hub"
ORDER = "Jarvis-Task-Grok-42"
URL = f"https://github.com/{REPO}/issues/7"
LABELS = [{"name": "status:执行中"}]


def delivery(key="1", sender=bus.OWNER, subject=bus.PREFIX, labels=(rb"\Sent",),
             repo=REPO, kind="代码", body=None):
    msg = EmailMessage()
    msg["From"], msg["Subject"] = sender, subject
    if body is None:
        body = f"工单类型：{kind}\nOrder-ID: {ORDER}\n目标仓库：{repo}\nprivate stdout"
    msg.set_content(body)
    msg.add_attachment(b"private", maintype="image", subtype="png")
    return key, labels, msg.as_bytes()


class BusTest(unittest.TestCase):
    def setUp(self):
        self.db = sqlite3.connect(":memory:")
        self.addCleanup(self.db.close)
        self.receive = Mock(return_value=[delivery()])
        self.issue = Mock(return_value=URL)
        self.send = Mock()
        self.bridge = bus.Bridge(self.db, self.receive, self.issue, self.send)

    def test_duplicate_delivery_plain_ack(self):
        self.receive.return_value.append(delivery("2"))
        self.bridge.poll()
        self.bridge.poll()
        self.issue.assert_called_once_with(REPO, ORDER)
        self.send.assert_called_once()
        msg = self.send.call_args.args[0]
        self.assertEqual(msg["To"], "fangxiacn@gmail.com")
        self.assertEqual(msg["Subject"], f"[Jarvis-Feedback] Grok｜ACK {ORDER}")
        self.assertEqual(msg.get_content_type(), "text/plain")
        for field in (ORDER, URL, "接单时间", "status:执行中"):
            self.assertIn(field, msg.get_content())
        self.assertNotIn("private", msg.get_content())

    def test_untyped_order_duplicate_ack(self):
        body = f"Order-ID：{ORDER}\n目标仓库：{REPO}"
        self.receive.return_value = [delivery(key, body=body) for key in ("1", "2")]
        self.bridge.poll()
        self.issue.assert_called_once_with(REPO, ORDER)
        self.send.assert_called_once()
        ack = self.send.call_args.args[0]
        self.assertEqual(ack["Subject"], f"[Jarvis-Feedback] Grok｜ACK {ORDER}")
        self.assertIn(ORDER, ack.get_content())
        self.assertIn(URL, ack.get_content())

    def test_real_dispatch_duplicate_delivery(self):
        source = Path(__file__).resolve().parent / "fixtures" / "task-email-1a295077a3b5eb9a.txt"
        body = source.read_text(encoding="utf-8")
        expected = [
            ("Sherry-yanqi/jarvis-reader", "Jarvis-Task-Grok-20261221-ReaderUX-PR14"),
            (REPO, "Jarvis-Task-Grok-20261221-BusIssuesACK"),
        ]
        urls = [f"https://github.com/{repo}/issues/{i}" for i, (repo, _) in enumerate(expected, 1)]
        self.issue.side_effect = urls
        self.receive.return_value = [delivery(key, body=body) for key in ("1", "2")]
        self.bridge.poll()
        self.bridge.poll()
        self.assertEqual(self.issue.call_args_list, [call(*args) for args in expected])
        self.assertEqual(self.send.call_count, 2)
        for (_, order), url, sent in zip(expected, urls, self.send.call_args_list):
            ack = sent.args[0]
            self.assertEqual(ack["Subject"], f"[Jarvis-Feedback] Grok｜ACK {order}")
            for field in (order, url, "接单时间", "当前状态: status:执行中"):
                self.assertIn(field, ack.get_content())

    def test_sections_do_not_share_repo_or_type(self):
        body = (f"Order-ID：{ORDER}\n"
                f"Order-ID：{ORDER}-B\n目标仓库：{REPO}（脚本）及其他仓库\n"
                f"工单类型：出图\nOrder-ID：{ORDER}-C\n目标仓库：{REPO}\n"
                f"Order-ID：{ORDER}-D\n目标仓库：{REPO}-fake")
        self.receive.return_value = [delivery(body=body)]
        with self.assertLogs(bus.LOG, "ERROR") as logs:
            self.bridge.poll()
            self.bridge.poll()
        self.assertEqual(len(logs.output), 2)
        self.issue.assert_called_once_with(REPO, ORDER + "-B")
        self.assertEqual(self.send.call_count, 3)
        for i in (0, 2):
            self.assertIn("[Jarvis-Alert]", self.send.call_args_list[i].args[0]["Subject"])

    def test_missing_or_unclear_fields_alert(self):
        bodies = [f"目标仓库：{REPO}", f"Order-ID：{ORDER}",
                  f"工单类型：未知\nOrder-ID：{ORDER}\n目标仓库：{REPO}"]
        self.receive.return_value = [delivery(str(i), body=b) for i, b in enumerate(bodies)]
        with self.assertLogs(bus.LOG, "ERROR") as logs:
            self.bridge.poll()
        self.assertEqual(len(logs.output), len(bodies))
        self.assertEqual(self.send.call_count, len(bodies))
        self.issue.assert_not_called()

    def test_restart_after_smtp_failure(self):
        self.send.side_effect = [OSError(), None]
        with self.assertLogs(bus.LOG):
            self.bridge.poll()
        bus.Bridge(self.db, self.receive, self.issue, self.send).poll()
        self.issue.assert_called_once()
        self.assertEqual(self.send.call_count, 2)
        self.assertIn(URL, self.send.call_args.args[0].get_content())

    def test_forgery_immediate_log_and_alert(self):
        self.receive.return_value = [
            delivery(sender="other@example.org"), delivery("2", labels=[rb"\SentFake"]),
            delivery("3", subject="Re: " + bus.PREFIX)]
        with self.assertLogs(bus.LOG, "ERROR") as logs:
            self.bridge.poll()
        self.assertEqual(len(logs.output), 3)
        self.assertEqual(self.send.call_count, 3)
        for call in self.send.call_args_list:
            self.assertIn("防伪校验失败", call.args[0]["Subject"])
            self.assertEqual(call.args[0]["To"], bus.OWNER)
        self.issue.assert_not_called()

    def test_three_consecutive_failures_reset_on_success(self):
        self.receive.side_effect = [OSError, OSError, [], OSError, OSError,
                                    TimeoutError("private-marker"), OSError]
        with self.assertLogs(bus.LOG):
            for _ in range(5):
                self.bridge.poll()
            self.send.assert_not_called()
            self.bridge.poll()
            self.send.assert_called_once()
            self.bridge.poll()
        self.send.assert_called_once()
        msg = self.send.call_args.args[0]
        self.assertIn("连续失败 3 次", msg["Subject"])
        self.assertIn("TimeoutError（连接超时）", msg.get_content())
        self.assertNotIn("private-marker", msg.get_content())
        self.assertEqual(msg["To"], bus.OWNER)

    def test_non_code_stays_in_mail(self):
        self.receive.return_value = [delivery(kind="投研同步"), delivery("2", kind="出图"),
                                     delivery("3", kind="内容排期")]
        self.bridge.poll()
        self.issue.assert_not_called()
        self.send.assert_not_called()

    def test_repo_conflict_and_unknown_repo(self):
        self.receive.return_value += [delivery("2", repo="Sherry-yanqi/jarvis-reader"),
                                      delivery("3", repo="unknown/ai-hub")]
        with self.assertLogs(bus.LOG):
            self.bridge.poll()
        self.issue.assert_called_once_with(REPO, ORDER)
        self.assertEqual(self.send.call_count, 3)

    def test_create_minimal_issue(self):
        api = Mock(side_effect=[[], {"number": 7, "labels": LABELS}])
        self.assertEqual(bus.ensure_issue(REPO, ORDER, api), URL)
        api.assert_called_with(REPO + "/issues", {
            "title": ORDER, "body": "Order-ID: " + ORDER, "labels": [bus.STATUS]})

    def test_remote_recovery_skips_pr_and_partial_id(self):
        row = dict(number=7, body="Order-ID: " + ORDER, labels=[], state="open")
        api = Mock(side_effect=[[dict(row, pull_request={})] * 100,
                                [dict(row, body=row["body"] + "0", number=8), row], LABELS])
        self.assertEqual(bus.ensure_issue(REPO, ORDER, api), URL)
        api.assert_called_with(REPO + "/issues/7/labels", {"labels": [bus.STATUS]})

    @patch.object(bus.imaplib, "IMAP4_SSL")
    @patch.dict(bus.os.environ, GMAIL_APP_PASSWORD="offline")
    def test_gmail_quoted_sent_and_forgery(self, imap):
        client = imap.return_value.__enter__.return_value
        client.login.return_value = client.select.return_value = ("OK", [])
        sent = rb'("\\Sent")'
        responses = [("OK", [b"3 2 1"])]
        for key, labels, sender in [
            (b"1", sent, bus.OWNER),
            (b"2", rb'("custom \" \\Sent label" "\\SentFake")', bus.OWNER),
            (b"3", sent, "other@example.org"),
        ]:
            meta = b"1 (X-GM-MSGID " + key + b" X-GM-LABELS " + labels + b")"
            responses.extend([("OK", [meta]), ("OK", [(b"BODY[]", delivery(sender=sender)[2])])])
        client.uid.side_effect = responses
        self.bridge.receive = bus.inbox
        with self.assertLogs(bus.LOG, "ERROR"):
            self.bridge.poll()
        self.issue.assert_called_once_with(REPO, ORDER)
        subjects = [entry.args[0]["Subject"] for entry in self.send.call_args_list]
        self.assertEqual(subjects, [f"[Jarvis-Feedback] Grok｜ACK {ORDER}",
                                    "[Jarvis-Alert] 防伪校验失败",
                                    "[Jarvis-Alert] 防伪校验失败"])

    @patch.object(bus.imaplib, "IMAP4_SSL")
    @patch.dict(bus.os.environ, GMAIL_APP_PASSWORD="offline")
    def test_read_only_poll(self, imap):
        self.assertEqual(bus.POLL_SECONDS, 120)
        client = imap.return_value.__enter__.return_value
        client.login.return_value = client.select.return_value = ("OK", [])
        raw = delivery()[2]
        client.uid.side_effect = [("OK", [b"9"]), ("OK", [
            rb"1 (X-GM-MSGID 25 X-GM-LABELS (\Sent))"]), ("OK", [(b"BODY[]", raw)])]
        self.assertEqual(list(bus.inbox()), [("25", [rb"\Sent"], raw)])
        client.select.assert_called_once_with("INBOX", readonly=True)
        self.assertIn("BODY.PEEK[]", client.uid.call_args.args[2])

class ProxyEnvTest(unittest.TestCase):
    def _env_file(self, text, mode=0o600):
        tmp = tempfile.NamedTemporaryFile("w", delete=False)
        tmp.write(text); tmp.close()
        os.chmod(tmp.name, mode)
        self.addCleanup(os.unlink, tmp.name)
        return tmp.name

    def test_load_proxy_env_file_only_proxy_keys(self):
        path = self._env_file(
            "HTTPS_PROXY=http://user:proxy-secret@127.0.0.1:8080\n"
            "GITHUB_TOKEN=should-not-load\n# comment\n")
        loaded = bus.load_proxy_env_file(path, environ={})
        self.assertEqual(list(loaded), ["HTTPS_PROXY"])
        self.assertNotIn("should-not-load", str(loaded))

    def test_load_proxy_env_file_rejects_loose_perms(self):
        path = self._env_file("HTTPS_PROXY=http://user:proxy-secret@127.0.0.1:8080\n",
                              mode=0o644)
        with self.assertRaises(OSError) as ctx:
            bus.load_proxy_env_file(path, environ={})
        self.assertNotIn("proxy-secret", str(ctx.exception))

    def test_redact_proxy_url_hides_user_pass(self):
        redacted = bus.redact_proxy_url("http://user:proxy-secret@127.0.0.1:8080")
        self.assertNotIn("user", redacted)
        self.assertNotIn("proxy-secret", redacted)
        self.assertIn("127.0.0.1:8080", redacted)

    @patch.dict(bus.os.environ, {"HTTPS_PROXY": "http://user:proxy-secret@127.0.0.1:8080",
                                  "JARVIS_PROXY_INJECTED": "1",
                                  "GMAIL_APP_PASSWORD": "x"})
    @patch.object(bus, "ProxyIMAP4_SSL")
    @patch.object(bus.imaplib, "IMAP4_SSL")
    def test_inbox_uses_proxy_no_direct_fallback(self, direct, proxy_cls):
        client = proxy_cls.return_value.__enter__.return_value
        client.login.return_value = client.select.return_value = ("OK", [])
        client.uid.return_value = ("OK", [b""])
        self.assertEqual(list(bus.inbox()), [])
        proxy_cls.assert_called_once()
        direct.assert_not_called()

    def test_run_poller_script_pins_codex_and_proxy_env(self):
        script = (Path(__file__).resolve().parents[1]
                  / "scripts" / "run_poller.sh").read_text()
        self.assertIn("--live --codex", script)
        self.assertIn("JARVIS_PROXY_ENV_FILE", script)
        self.assertNotIn("proxy-secret", script)
