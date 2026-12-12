"""dashboard_api 接入 cockpit:* 来源的胶水测试。"""

import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

import cockpit_v2  # noqa: E402
import dashboard_api  # noqa: E402


class _Github:
    def latest(self):
        return {"pulls": [], "validate.yml": None}


class CockpitRouteTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        vault = Path(self.tmp.name) / "vault"
        (vault / "outputs").mkdir(parents=True)
        self.dash = dashboard_api.DashboardData(ROOT, vault, _Github(), ledger_path=Path(self.tmp.name) / "none.sqlite")
        self.dash._cached_pulls = lambda: {"status": "unavailable", "items": []}
        patches = [
            mock.patch.object(cockpit_v2, "RUNNER", side_effect=OSError("no subprocess in tests")),
            mock.patch.object(cockpit_v2, "TCP_PROBE", return_value=False),
            mock.patch.object(cockpit_v2, "TLS_PROBE", return_value=None),
        ]
        for patcher in patches:
            patcher.start()
            self.addCleanup(patcher.stop)

    def test_all_sections_route_and_serialize(self):
        for section in ("overview", "decision", "tasks", "architecture", "ops", "panorama", "commander"):
            payload = self.dash.read("cockpit:" + section)
            self.assertEqual(payload["schema"], "cockpit_v2")
            self.assertEqual(payload["section"], section)
            text = json.dumps(payload, ensure_ascii=False)
            self.assertNotIn(str(self.dash.vault), text)
            self.assertNotIn("/home/", text)

    def test_missing_sector_reports_directory_is_empty(self):
        missing = Path(self.tmp.name) / "incoming"
        handler = mock.Mock(path="/api/dashboard?source=cockpit:sector_reports")
        handler.server.dashboard = self.dash
        with mock.patch.dict("os.environ", {"IRS_INCOMING_DIR": str(missing)}):
            dashboard_api.Handler.do_GET(handler)
        handler.reply.assert_called_once()
        status, envelope = handler.reply.call_args.args
        self.assertEqual(status, 200)
        payload = envelope["data"]
        self.assertEqual(len(payload["items"]), 11)
        self.assertEqual(payload["counts"]["空窗"], 11)
        self.assertIsNone(payload["latest_file_at"])

    def test_review_queue_not_unavailable(self):
        review = self.dash.read("cockpit:decision")["review_queue"]
        self.assertNotEqual(review.get("error"), "source_unavailable")
        self.assertIn("items", review)

    def test_roadmap_parses_repository_plan(self):
        roadmap = self.dash.read("cockpit:tasks")["roadmap"]
        self.assertGreaterEqual(roadmap["counts"]["done"], 1)

    def test_unknown_section_is_missing(self):
        with self.assertRaises(FileNotFoundError):
            self.dash.read("cockpit:nope")

    def test_muse_access_counter_hook(self):
        before = self.dash.read("cockpit:ops")["security"]["muse_access_log"]["count_since_start"]
        from datetime import datetime, timezone
        cockpit_v2.record_muse_access(200, datetime.now(timezone.utc))
        after = self.dash.read("cockpit:ops")["security"]["muse_access_log"]["count_since_start"]
        self.assertEqual(after, before + 1)


if __name__ == "__main__":
    unittest.main()
