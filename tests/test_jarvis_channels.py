"""Offline dry-run: python -m unittest -v tests.test_jarvis_channels tests.test_jarvis_bus_ack"""
import sqlite3
import tempfile
from pathlib import Path
import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import Mock, patch

from scripts import jarvis_bus_ack as bus
from scripts import jarvis_channels as ch
from tests.test_jarvis_bus_ack import delivery, REPO, URL, ORDER


class ChannelTest(unittest.TestCase):
    def setUp(self):
        db = sqlite3.connect(":memory:")
        self.addCleanup(db.close)
        self.rows = []
        self.timeline = []
        self.posts = []
        self.messages = []
        self.channels = ch.Channels(db, self.api, ecs=True, codex=True)
        self.bridge = bus.Bridge(db, Mock(return_value=[]), Mock(return_value=URL),
                                 self.messages.append, self.channels)

    def api(self, path, payload=None):
        if payload is not None:
            self.assertEqual(path, ch.ISSUES)
            self.posts.append(payload)
            row = dict(number=7, html_url=URL, created_at=datetime.now(timezone.utc).isoformat(),
                       labels=[{"name": name} for name in payload["labels"]])
            self.rows.append(row)
            return row
        if path == ch.ISSUES + "/7/timeline?per_page=100&page=1":
            return self.timeline
        if path == REPO + "/pulls/9":
            return {"draft": True}
        self.assertEqual(path, ch.ISSUES + "?state=open&labels=runner%3Acodex&per_page=100&page=1")
        return self.rows

    def handle(self, fields, subject=ch.ECS, **kwargs):
        self.bridge.handle(*delivery(subject=subject, body="Order-ID：demo\n" + fields, **kwargs))

    def test_ecs_allow_and_redact(self):
        with (patch.object(ch, "status", return_value="active NRestarts=1"),
              patch.object(ch, "health", return_value="8765 alive=True\n8766 alive=True"),
              patch.object(ch, "run", return_value="ok user@example.invalid\nAuthorization: Bearer sample\napi_key: sample") as run):
            for action, expected in (("status", "NRestarts=1"), ("health", "8766 alive=True"),
                                     ("queue", "open=0"), ("logs", "ok [email]")):
                self.handle("Action: " + action + ("\nService: ai-hub-dashboard-api" if action == "logs" else ""))
                msg = self.messages[-1]
                body = msg.get_content()
                self.assertEqual(msg["Subject"], "[Jarvis-Feedback] ECS｜回执")
                for value in ("Order-ID: demo", action, "耗时", expected):
                    self.assertIn(value, body)
                self.assertNotRegex(body, "sample|example.invalid")
                print(msg["Subject"], body)
            run.assert_called_once_with("journalctl", "--no-pager", "-o", "cat", "-n", "50",
                                        "-u", "ai-hub-dashboard-api")

    def test_poller_status(self):
        with tempfile.TemporaryDirectory() as home, patch.object(Path, "home", return_value=Path(home)):
            proc = Path(home) / "proc"
            for pid, args in enumerate((
                ["scripts/jarvis_bus_ack.py", "--live"],
                [home + "/ai-hub/scripts/jarvis_bus_ack.py", "--live", "--ecs"],
                ["scripts/jarvis_bus_ack.py", "--live-extra"],
                ["-c", "scripts/jarvis_bus_ack.py", "--live"],
                ["scripts/other.py", "--live"],
            ), 1):
                folder = proc / str(pid)
                folder.mkdir(parents=True)
                argv = [home + "/ai-hub/.venv/bin/python", *args, ""]
                (folder / "cmdline").write_bytes("\0".join(argv).encode())
                (folder / "stat").write_text(f"{pid} (python) S 1")
            with (patch.object(ch, "run", return_value="active") as run,
                  patch.object(Path, "glob", side_effect=proc.glob)):
                result = ch.status()
            run.assert_called_once()
            self.assertEqual(result.count("run_poller.sh"), 2)
            for pid in (1, 2):
                self.assertIn(f"run_poller.sh pid={pid} state=S NRestarts=unknown", result)

    def test_poller_logs(self):
        with tempfile.TemporaryDirectory() as home, patch.object(Path, "home", return_value=Path(home)):
            root = Path(home) / "vault/jarvis_bus_ack"
            root.mkdir(parents=True)
            path = root / "bridge.log"
            with patch.dict(ch.os.environ, JARVIS_BUS_ACK_DIR=str(root)), patch.object(ch, "run") as run:
                self.assertIn("不可用", ch.logs(ch.POLLER, 50))
                path.write_text("old\nrecent\ntoken=sample\n")
                self.handle("Action: logs\nService: run_poller.sh\nLines: 2")
                body = self.messages[-1].get_content()
                self.assertIn("recent\n[redacted]", body)
                self.assertNotRegex(body, "old|sample")
                path.rename(root / "other")
                path.symlink_to(root / "other")
                self.assertIn("不可用", ch.logs(ch.POLLER, 200))
                run.assert_not_called()

    def test_reject(self):
        with patch.object(ch, "run") as run:
            for fields in ("logs\nService: run_poller.sh\nPath: /tmp/x", "restart", "status; id", "logs\nService: --file=/tmp/x",
                           "status\nAction: health", "health\nExtra: bad",
                           "logs\nService: run_poller.sh\nLines: 201",
                           "logs\nService: run_poller.sh\nLines: 0", "queue\n目标仓库: other"):
                self.handle("Action: " + fields)
                self.assertIn("[Jarvis-Alert]", self.messages[-1]["Subject"])
            run.assert_not_called()
            print("restart", self.messages[0]["Subject"], self.messages[0].get_content())

    def test_auth_and_default_off(self):
        self.assertEqual(ch.Channels(self.bridge.db, self.api).prefixes, ())
        for prefix in (ch.ECS, ch.CODEX):
            for kwargs in ({"labels": ()}, {"sender": "other@example.invalid"}):
                self.handle("", prefix, **kwargs)
                self.assertIn("防伪", self.messages[-1]["Subject"])
        self.assertFalse(self.posts)

    def test_create_block_and_inspect(self):
        self.handle("脱敏任务：add tests", ch.CODEX)
        self.assertEqual(self.posts, [dict(title="demo", body="@codex\nOrder-ID: demo\nadd tests",
                                         labels=["runner:codex"])])
        print("fake POST", self.posts)
        self.bridge.handle(*delivery("2", subject=ch.CODEX, body="Order-ID: next"))
        self.assertEqual(len(self.posts), 1)
        self.assertIn("排队阻塞", self.messages[-1]["Subject"])
        self.assertIn(URL, self.messages[-1].get_content())
        print(self.messages[-1]["Subject"], self.messages[-1].get_content())
        self.rows[0]["created_at"] = (datetime.now(timezone.utc) - timedelta(minutes=31)).isoformat()
        self.handle("Action: queue")
        self.assertIn("open=1\n#7 timeout=True", self.messages[-1].get_content())
        self.bridge.poll()
        self.bridge.poll()
        self.assertEqual(len(self.messages), 3)
        self.assertIn("[Jarvis-Alert]", self.messages[-1]["Subject"])
        print(self.messages[-1]["Subject"], self.messages[-1].get_content())

    def test_closed_order_survives_restart(self):
        with tempfile.TemporaryDirectory() as root:
            path = Path(root) / "state.sqlite"
            db = sqlite3.connect(path)
            try:
                ch.Channels(db, self.api, codex=True).submit("demo", "add tests", self.fail)
            finally:
                db.close()
            self.rows.clear()
            db = sqlite3.connect(path)
            self.addCleanup(db.close)
            channels = ch.Channels(db, self.api, codex=True)
            channels.submit("demo", "retry", self.fail)
            self.assertEqual(len(self.posts), 1)
            self.assertEqual(db.execute("SELECT order_id, number FROM codex_orders").fetchall(),
                             [("demo", 7)])

    def test_lost_post_response_blocks_replay(self):
        def lost_response(path, payload=None):
            result = self.api(path, payload)
            if payload is not None:
                raise ConnectionError
            return result

        self.channels.api = lost_response
        with self.assertRaises(ConnectionError):
            self.handle("", ch.CODEX)
        self.rows.clear()
        self.bridge.handle(*delivery("2", subject=ch.CODEX, body="Order-ID: demo"))
        self.assertEqual(len(self.posts), 1)
        self.assertIn("人工核查", self.messages[-1].get_content())

    def test_outbound_rejection_never_publishes_or_echoes(self):
        private = "/workspace/life-private/example"
        self.channels.api = Mock(side_effect=AssertionError)
        self.handle("脱敏任务：" + private, ch.CODEX)
        self.channels.api.assert_not_called()
        self.assertIn("工单拒绝", self.messages[-1]["Subject"])
        self.assertNotIn(private, self.messages[-1].get_content())

    def test_boundary_and_draft(self):
        self.channels.mention = False
        self.rows.append({"pull_request": {}})
        self.handle("", ch.CODEX)
        self.assertEqual(self.posts[0]["body"], "Order-ID: demo")
        row = self.rows[-1]
        now = datetime.now(timezone.utc)
        row["created_at"] = (now - timedelta(minutes=30)).isoformat()
        with patch.object(ch, "datetime", wraps=datetime) as clock:
            clock.now.return_value = now
            self.assertFalse(self.channels.overdue(row))
            clock.now.return_value = now + timedelta(seconds=1)
            self.assertTrue(self.channels.overdue(row))
            self.timeline.append(dict(event="cross-referenced", source={"issue": dict(
                number=9, pull_request={}, repository={"full_name": REPO})}))
            self.assertFalse(self.channels.overdue(row))

    def test_grok_with_both_enabled(self):
        self.bridge.receive.return_value = [delivery(), delivery("2")]
        self.bridge.poll()
        self.bridge.issue.assert_called_once_with(REPO, ORDER)
        self.assertEqual(len(self.messages), 1)
        self.assertEqual(self.messages[0]["Subject"], f"[Jarvis-Feedback] Grok｜ACK {ORDER}")
        self.assertFalse(self.posts)
        print(self.messages[0]["Subject"])

    @patch.object(bus.imaplib, "IMAP4_SSL")
    @patch.dict(bus.os.environ, GMAIL_APP_PASSWORD="offline")
    def test_opt_in_search(self, imap):
        client = imap.return_value.__enter__.return_value
        client.login.return_value = client.select.return_value = ("OK", [])
        client.uid.return_value = ("OK", [b""])
        for prefixes in ((), (ch.ECS,), (ch.CODEX,), self.channels.prefixes):
            self.assertEqual(list(bus.inbox(prefixes=prefixes)), [])
            query = client.uid.call_args.args[-1]
            self.assertIn('SUBJECT "Jarvis-Task-Grok"', query)
            for prefix in (ch.ECS, ch.CODEX):
                self.assertEqual(prefix[1:-1] in query, prefix in prefixes)

    def test_failed_check_never_posts(self):
        self.channels.api = Mock(side_effect=ConnectionError)
        with self.assertRaises(ConnectionError):
            self.handle("", ch.CODEX)
        self.channels.api.assert_called_once_with(ch.ISSUES + "?state=open&labels=runner%3Acodex&per_page=100&page=1")

    def test_log_failure_and_private_block(self):
        with patch.object(ch, "run", side_effect=PermissionError("private detail")):
            self.handle("Action: logs\nService: ai-hub-webhook-deploy")
        body = self.messages[-1].get_content()
        self.assertIn("检查失败", body)
        self.assertNotIn("private detail", body)
        self.assertEqual(ch.redact("-----BEGIN TEST PRIVATE KEY-----\nsample\n-----END TEST PRIVATE KEY-----"),
                         "[redacted]")

    def test_fixed_host_probes(self):
        with (patch.object(ch, "run", return_value="NRestarts=2") as run,
              patch.object(ch.Path, "glob", return_value=[])):
            self.assertIn("run_poller.sh absent", ch.status())
            run.assert_called_once_with("systemctl", "show", "--property=Id,ActiveState,SubState,NRestarts",
                                        "ai-hub-webhook-deploy", "ai-hub-dashboard-api")
        with (patch.object(ch.socket, "socket") as socket,
              patch.object(ch.shutil, "disk_usage", return_value="disk"),
              patch.object(ch.os, "getloadavg", return_value=(1, 2, 3)),
              patch.object(ch.Path, "read_text", return_value="MemAvailable: 123")):
            probe = socket.return_value.__enter__.return_value.connect_ex
            probe.side_effect = [0, 1]
            self.assertIn("8765 alive=True\n8766 alive=False", ch.health())
            self.assertEqual([call.args[0] for call in probe.call_args_list],
                             [("127.0.0.1", 8765), ("127.0.0.1", 8766)])
