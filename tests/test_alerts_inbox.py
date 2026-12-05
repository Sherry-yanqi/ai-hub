"""Tests for scripts.alerts_inbox – fully self-contained, no host deps."""

import json
import os
import sys
import tempfile
import unittest
from pathlib import Path

# Ensure scripts package is importable
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))

import alerts_inbox  # noqa: E402


class TestValidateInbox(unittest.TestCase):
    def test_valid_minimal(self):
        alerts_inbox.validate_inbox({"schema": 1, "alerts": []})

    def test_missing_schema(self):
        with self.assertRaises(alerts_inbox.AlertsInboxError):
            alerts_inbox.validate_inbox({"alerts": []})

    def test_bad_status(self):
        data = {"schema": 1, "alerts": [{"status": "bogus"}]}
        with self.assertRaises(alerts_inbox.AlertsInboxError):
            alerts_inbox.validate_inbox(data)

    def test_resolved_needs_resolution(self):
        data = {"schema": 1, "alerts": [{"status": "resolved"}]}
        with self.assertRaises(alerts_inbox.AlertsInboxError):
            alerts_inbox.validate_inbox(data)

    def test_resolved_valid(self):
        data = {
            "schema": 1,
            "alerts": [
                {
                    "status": "resolved",
                    "resolution": {"record_id": "R1", "reviewed": True},
                }
            ],
        }
        alerts_inbox.validate_inbox(data)

    def test_exempted_needs_exemption(self):
        data = {"schema": 1, "alerts": [{"status": "exempted"}]}
        with self.assertRaises(alerts_inbox.AlertsInboxError):
            alerts_inbox.validate_inbox(data)

    def test_exempted_valid(self):
        data = {
            "schema": 1,
            "alerts": [
                {
                    "status": "exempted",
                    "exemption": {
                        "approved_by": "admin",
                        "scope": "global",
                        "expires_at": "2099-01-01T00:00:00Z",
                    },
                }
            ],
        }
        alerts_inbox.validate_inbox(data)


class TestLoadInbox(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        self.inbox_path = Path(self.tmpdir.name) / "inbox.json"

    def tearDown(self):
        self.tmpdir.cleanup()

    def test_missing_returns_default(self):
        data = alerts_inbox.load_inbox(self.inbox_path)
        self.assertEqual(data, {"schema": 1, "alerts": []})

    def test_corrupted_raises(self):
        self.inbox_path.write_text("{bad json", encoding="utf-8")
        with self.assertRaises(alerts_inbox.AlertsInboxError):
            alerts_inbox.load_inbox(self.inbox_path)

    def test_env_override(self):
        custom = Path(self.tmpdir.name) / "custom.json"
        custom.write_text(json.dumps({"schema": 1, "alerts": []}), encoding="utf-8")
        old = os.environ.get(alerts_inbox.ENV_KEY)
        try:
            os.environ[alerts_inbox.ENV_KEY] = str(custom)
            data = alerts_inbox.load_inbox()
            self.assertEqual(data["schema"], 1)
        finally:
            if old is None:
                os.environ.pop(alerts_inbox.ENV_KEY, None)
            else:
                os.environ[alerts_inbox.ENV_KEY] = old


class TestUnresolvedAlerts(unittest.TestCase):
    def test_filters_correctly(self):
        inbox = {
            "schema": 1,
            "alerts": [
                {"status": "unacknowledged", "id": 1},
                {"status": "acknowledged", "id": 2},
                {"status": "resolved", "resolution": {"record_id": "R", "reviewed": True}, "id": 3},
                {"status": "resolved", "id": 4},  # missing resolution → unresolved
                {"status": "exempted", "exemption": {"approved_by": "a", "scope": "s", "expires_at": "e"}, "id": 5},
                {"status": "exempted", "id": 6},  # missing exemption → unresolved
            ],
        }
        result = alerts_inbox.unresolved_alerts(inbox)
        ids = [a["id"] for a in result]
        self.assertEqual(ids, [1, 2, 4, 6])


class TestAppendAlert(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        self.inbox_path = Path(self.tmpdir.name) / "sub" / "inbox.json"

    def tearDown(self):
        self.tmpdir.cleanup()

    def test_append_creates_file(self):
        alert = {"status": "unacknowledged", "msg": "test"}
        returned = alerts_inbox.append_alert(alert, self.inbox_path)
        self.assertTrue(returned.exists())
        data = json.loads(returned.read_text(encoding="utf-8"))
        self.assertEqual(len(data["alerts"]), 1)
        self.assertEqual(data["alerts"][0]["msg"], "test")

    def test_append_preserves_existing(self):
        self.inbox_path.parent.mkdir(parents=True, exist_ok=True)
        self.inbox_path.write_text(
            json.dumps({"schema": 1, "alerts": [{"status": "acknowledged"}]}),
            encoding="utf-8",
        )
        alerts_inbox.append_alert({"status": "unacknowledged"}, self.inbox_path)
        data = json.loads(self.inbox_path.read_text(encoding="utf-8"))
        self.assertEqual(len(data["alerts"]), 2)


if __name__ == "__main__":
    unittest.main()
