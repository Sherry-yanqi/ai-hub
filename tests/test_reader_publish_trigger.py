import io
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from scripts import reader_publish_trigger as trigger


class TriggerTests(unittest.TestCase):
    def setUp(self):
        def start(patcher):
            self.addCleanup(patcher.stop)
            return patcher.start()

        folder = tempfile.TemporaryDirectory(dir=Path(__file__).resolve().parents[1])
        self.addCleanup(folder.cleanup)
        self.state = Path(folder.name) / "reader_publish_trigger.json"
        start(patch.dict(trigger.os.environ, {
            "VAULT_DIR": folder.name, "READER_WORKFLOW": "publish.yml",
            "GMAIL_APP_PASSWORD": "fake", "GITHUB_TOKEN": "fake",
        }, clear=True))
        self.env = trigger.os.environ
        self.out = start(patch("sys.stdout", new_callable=io.StringIO))
        self.direct = start(patch.object(trigger.imaplib, "IMAP4_SSL"))
        self.proxy = start(patch.object(trigger.bus, "ProxyIMAP4_SSL"))
        self.client = self.direct.return_value
        self.proxy.return_value = self.client
        self.client.login.return_value = self.client.select.return_value = ("OK", [])
        self.matches(trigger.SUBJECT)
        self.builder = start(patch.object(trigger, "build_opener"))
        self.post = self.builder.return_value.open
        self.response = self.post.return_value.__enter__.return_value
        self.response.status = 204
        self.clock = start(patch.object(trigger.time, "time", return_value=1000))

    def matches(self, *subjects, sender=trigger.bus.OWNER, labels=r"\Sent", start=1):
        ids = b" ".join(str(i+1).encode() for i in range(len(subjects)))
        self.client.uid.side_effect = [("OK", [ids])] + [
            ("OK", [(f"1 (X-GM-MSGID {i} X-GM-LABELS ({labels})".encode(),
                     f"Subject: {s}\r\nFrom: {sender}\r\n\r\n".encode())])
            for i, s in enumerate(subjects, start)
        ]

    def test_dispatch(self):
        self.assertEqual(trigger.main(["--workflow", "custom.yaml"]), 0)
        self.client.select.assert_called_once_with("INBOX", readonly=True)
        self.client.uid.assert_any_call("SEARCH", None, "UNSEEN", "SUBJECT", '"[Jarvis-Reader-v2.1]"')
        self.client.uid.assert_called_with("FETCH", b"1", trigger.FETCH)
        req = self.post.call_args[0][0]
        self.assertEqual(req.full_url, "https://api.github.com/repos/Sherry-yanqi/jarvis-reader/actions/workflows/custom.yaml/dispatches")
        self.assertEqual(req.get_method(), "POST")
        self.assertEqual(json.loads(req.data), {"ref": "main"})
        self.assertEqual(json.loads(self.state.read_text()), {"last_trigger": 1000, "ids": ["1"], "pending": False})

    def test_proxy(self):
        self.env["HTTP_PROXY"] = "http://localhost:8000"
        self.assertEqual(trigger.main([]), 0)
        self.proxy.assert_called_once()
        self.assertEqual(self.builder.call_args[0][1].proxies["https"], self.env["HTTP_PROXY"])

    def test_no_exact_match(self):
        for subjects in ((), ("Re: " + trigger.SUBJECT, trigger.SUBJECT + " ", trigger.SUBJECT.lower())):
            self.matches(*subjects)
            self.assertEqual(trigger.main([]), 0)
        self.post.assert_not_called()
        self.assertFalse(self.state.exists())

    def test_dry_run(self):
        del self.env["GITHUB_TOKEN"]
        self.matches("other", trigger.SUBJECT)
        self.assertEqual(trigger.main(["--dry-run"]), 0)
        self.assertIn("DRY-RUN", self.out.getvalue())
        self.assertFalse(list(self.state.parent.iterdir()))
        self.post.assert_not_called()

    def test_cooldown(self):
        self.state.write_text('{"last_trigger":400}')
        for now in (999, 1000, 1001):
            self.matches(trigger.SUBJECT)
            self.clock.return_value = now
            self.assertEqual(trigger.main([]), 0)
            self.assertEqual(self.post.call_count, int(now > 1000))

    def test_bad_state(self):
        for value in ("{", "{}", '{"last_trigger":NaN}', '{"last_trigger":true}'):
            self.state.write_text(value)
            self.matches(trigger.SUBJECT)
            self.assertEqual(trigger.main([]), 1)
        self.post.assert_not_called()

    def test_provider_failures(self):
        self.response.status = 403
        self.assertEqual(trigger.main([]), 1)
        self.assertTrue(json.loads(self.state.read_text())["pending"])
        self.client.uid.side_effect = TimeoutError("private")
        self.assertEqual(trigger.main([]), 1)
        self.assertNotIn("private", self.out.getvalue())
        self.client.select.return_value = ("NO", [])
        self.assertEqual(trigger.main([]), 1)
        self.post.assert_called_once()

    def test_missing_credentials(self):
        del self.env["GITHUB_TOKEN"]
        self.assertEqual(trigger.main([]), 1)
        del self.env["GMAIL_APP_PASSWORD"]
        self.assertEqual(trigger.main([]), 1)
        self.post.assert_not_called()

    def test_invalid_options(self):
        with patch("sys.stderr", io.StringIO()):
            for args in (["--workflow", "../x.yml"], ["--cooldown", "-1"]):
                with self.assertRaises(SystemExit):
                    trigger.main(args)
        self.direct.assert_not_called()

    def test_timeout_blocks_ambiguous_replay(self):
        self.post.side_effect = TimeoutError("private")
        self.assertEqual(trigger.main([]), 1)
        self.assertTrue(json.loads(self.state.read_text())["pending"])
        self.clock.return_value = 9000
        self.matches(trigger.SUBJECT)
        self.assertEqual(trigger.main([]), 1)
        self.assertEqual(self.post.call_count, 1)
        self.assertNotIn("private", self.out.getvalue())

    def test_same_id_after_cooldown_and_new_arrival(self):
        self.assertEqual(trigger.main([]), 0)
        self.clock.return_value = 1011
        self.matches(trigger.SUBJECT)
        self.assertEqual(trigger.main(["--cooldown", "10"]), 0)
        self.assertEqual(self.post.call_count, 1)
        self.matches(trigger.SUBJECT, trigger.SUBJECT)
        self.assertEqual(trigger.main(["--cooldown", "10"]), 0)
        self.assertEqual(self.post.call_count, 2)
        self.assertEqual(json.loads(self.state.read_text())["ids"], ["1", "2"])

    def test_forged_or_missing_sent(self):
        for kw in ({"sender": "other@example.invalid"}, {"labels": "Inbox"}):
            self.matches(trigger.SUBJECT, **kw)
            self.assertEqual(trigger.main([]), 0)
        self.post.assert_not_called()
