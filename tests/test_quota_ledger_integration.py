"""Ledger wiring into the quota API and the cockpit card. Local only, no network."""

import json
from io import StringIO
import shutil
import subprocess
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import Mock, patch

from scripts import dashboard_api, quota_ledger, quota_observer

ROOT = Path(__file__).resolve().parents[1]
NODE = shutil.which("node")
ORDER = ["muse", "antigravity", "gemini_web", "gemini_subscription", "deepseek", "qwen_token_plan", "chatgpt"]


class LedgerApiTests(unittest.TestCase):
    def setUp(self):
        self.opener = Mock(side_effect=AssertionError("network"))
        self.enterContext(patch.object(quota_observer._OPENER, "open", self.opener))
        self.workspace = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.root = self.workspace / "repo"
        self.vault = self.workspace / "vault"
        self.root.mkdir()
        self.vault.mkdir()
        self.dir = self.vault / "outputs" / "quota"
        self.dir.mkdir(parents=True)
        self.enterContext(patch.dict("os.environ", {}, clear=True))
        self.data = dashboard_api.DashboardData(self.root, self.vault, Mock())
        self.data.quota_gate = quota_observer.RefreshGate(min_interval=0, clock=lambda: 0.0)

    def test_quota_status_carries_seven_missing_entries_by_default(self):
        board = self.data.read_quota()
        entries = board["ledger"]["entries"]
        self.assertEqual([item["provider"] for item in entries], ORDER)
        for item in entries:
            self.assertEqual(item["freshness"], "missing")
            self.assertEqual(item["status_label"], "缺测")
            self.assertIsNone(item["used_percent"])
            self.assertIsNone(item["balance"])
        self.opener.assert_not_called()

    def test_ledger_read_errors_leave_status_and_refresh_available_without_leaks(self):
        with (
            patch.object(self.data, "read_quota_ledger", side_effect=ImportError("private\ncredential")),
            patch("sys.stderr", new_callable=StringIO) as log,
        ):
            boards = [self.data.read_quota(), self.data.refresh_quota(quota_observer.OPERATOR_CLICK)]
        for board in boards:
            self.assertIn("providers", board)
            self.assertNotIn("ledger", board)
        self.assertEqual(log.getvalue().splitlines(), ["quota ledger read: ImportError"] * 2)

    def test_ledger_write_error_is_redacted_and_refresh_continues(self):
        self.data.deepseek_query = lambda key: {"balance_infos": [{"currency": "CNY", "total_balance": "21.50"}]}
        with (
            patch.dict("os.environ", {"DEEPSEEK_API_KEY": "synthetic"}),
            patch.object(quota_ledger, "record_observation", side_effect=OSError("private\ncredential")),
            patch("sys.stderr", new_callable=StringIO) as log,
        ):
            board = self.data.refresh_quota(quota_observer.OPERATOR_CLICK)
        self.assertIn("ledger", board)
        self.assertEqual(log.getvalue(), "quota ledger sync: OSError\n")

    def test_quota_status_without_snapshot_dir_still_has_ledger(self):
        shutil.rmtree(self.dir)
        board = self.data.read_quota()
        self.assertEqual(len(board["ledger"]["entries"]), 7)

    def test_first_real_qwen_observation_is_shown(self):
        quota_ledger.record_observation(
            self.dir, "qwen_token_plan", plan="Lite", used_percent=16.45,
            reset_at="2026-12-17T00:00:00+08:00", source="web_snapshot",
            observed_at="2026-12-04T18:45:00+08:00",
            now=datetime(2026, 12, 4, 11, 0, tzinfo=timezone.utc),
        )
        entries = {i["provider"]: i for i in quota_ledger.project_ledger(
            self.dir, now=datetime(2026, 12, 4, 11, 0, tzinfo=timezone.utc))["entries"]}
        qwen = entries["qwen_token_plan"]
        self.assertEqual((qwen["plan"], qwen["used_percent"], qwen["level"], qwen["freshness"]), ("Lite", 16.45, "ok", "fresh"))
        self.assertEqual(entries["muse"]["status_label"], "缺测")

    def test_operator_refresh_copies_deepseek_balance_into_ledger(self):
        self.data.deepseek_query = lambda key: {"balance_infos": [{"currency": "CNY", "total_balance": "21.50"}]}
        with patch.dict("os.environ", {"DEEPSEEK_API_KEY": "sk-testkey1"}):
            board = self.data.refresh_quota(quota_observer.OPERATOR_CLICK)
        deepseek = next(i for i in board["ledger"]["entries"] if i["provider"] == "deepseek")
        self.assertEqual((deepseek["balance"], deepseek["unit"], deepseek["source"]), (21.5, "CNY", "official_api"))
        self.assertNotIn("sk-testkey1", (self.dir / "quota_ledger.json").read_text(encoding="utf-8"))

    def test_failed_deepseek_refresh_leaves_ledger_missing(self):
        def boom(key):
            raise RuntimeError("x")
        self.data.deepseek_query = boom
        with patch.dict("os.environ", {"DEEPSEEK_API_KEY": "sk-testkey1"}):
            board = self.data.refresh_quota(quota_observer.OPERATOR_CLICK)
        deepseek = next(i for i in board["ledger"]["entries"] if i["provider"] == "deepseek")
        self.assertEqual(deepseek["freshness"], "missing")
        self.assertFalse((self.dir / "quota_ledger.json").exists())


@unittest.skipUnless(NODE, "Node is needed to evaluate the dashboard script")
class LedgerCardTests(unittest.TestCase):
    @classmethod
    def block(cls):
        html = (ROOT / "dashboard-legacy.html").read_text(encoding="utf-8")
        start = html.index("/* --- Quota ledger (tested) --- */")
        end = html.index("/* --- End quota ledger --- */", start)
        head = html.index("function renderQuotaLedger()", start)
        return html[start:head]

    def project(self, payload):
        program = (
            "const object = v => v !== null && typeof v === 'object' && !Array.isArray(v);\n"
            + self.block()
            + "\nconst fs=require('node:fs');const input=JSON.parse(fs.readFileSync(0,'utf8')||'null');"
            + "console.log(JSON.stringify(projectQuotaLedger(input)));"
        )
        done = subprocess.run([NODE, "-e", program], input=json.dumps(payload), capture_output=True,
                              text=True, encoding="utf-8", timeout=20)
        self.assertEqual(done.returncode, 0, done.stderr)
        return json.loads(done.stdout)

    def test_empty_payload_gives_seven_missing_cards_without_zero(self):
        for payload in (None, "x", {"entries": "x"}):
            rows = self.project(payload)
            self.assertEqual([r["provider"] for r in rows], ORDER)
            for row in rows:
                self.assertIsNone(row["used_percent"])
                self.assertEqual(row["status_label"], "缺测")

    def test_levels_stale_and_secret_filtering(self):
        now = datetime.now(timezone.utc).replace(microsecond=0)
        fresh = now.isoformat()
        old = (now.replace(year=now.year - 1)).isoformat()
        rows = self.project({"entries": [
            {"provider": "muse", "used_percent": 85, "observed_at": fresh, "source": "manual", "plan": "sk-abc12345"},
            {"provider": "chatgpt", "used_percent": 100, "observed_at": fresh},
            {"provider": "gemini_subscription", "used_percent": 10, "observed_at": old},
            {"provider": "deepseek", "balance": 0, "unit": "CNY", "observed_at": fresh},
            {"provider": "cursor", "used_percent": 1},
            {"provider": "antigravity", "used_percent": -5, "name": "/etc/passwd"},
        ]})
        by = {r["provider"]: r for r in rows}
        self.assertEqual(by["muse"]["level"], "warn")
        self.assertIsNone(by["muse"]["plan"])
        self.assertEqual(by["chatgpt"]["level"], "critical")
        self.assertEqual(by["gemini_subscription"]["freshness"], "stale")
        self.assertEqual(by["gemini_subscription"]["status_label"], "过期")
        self.assertEqual(by["deepseek"]["level"], "critical")
        self.assertIsNone(by["antigravity"]["used_percent"])
        self.assertNotEqual(by["antigravity"]["name"], "/etc/passwd")
        self.assertEqual(len(rows), 7)


if __name__ == "__main__":
    unittest.main()
