import contextlib
import io
import json
import math
import os
import stat
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

import scripts.quota_ledger as ql


class QuotaLedgerTestCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.dir = Path(self.tmp.name)

        try:
            patcher = mock.patch(
                "scripts.quota_observer._OPENER.open",
                side_effect=AssertionError,
            )
            patcher.start()
        except (AttributeError, ImportError):
            patcher = mock.patch(
                "urllib.request.OpenerDirector.open",
                side_effect=AssertionError,
            )
            patcher.start()
        self.addCleanup(patcher.stop)

        self.now = datetime.fromisoformat("2026-12-04T19:00:00+08:00")

    def _record(self, provider="muse", **kwargs):
        kwargs.setdefault("source", "manual")
        kwargs.setdefault("observed_at", self.now)
        kwargs.setdefault("now", self.now)
        if "used_percent" not in kwargs and "balance" not in kwargs:
            kwargs["used_percent"] = 10
        return ql.record_observation(self.dir, provider, **kwargs)

    def _project_entry(self, provider, project=None):
        project = project or ql.project_ledger(self.dir, now=self.now)
        return next(entry for entry in project["entries"] if entry["provider"] == provider)

    def test_empty_ledger_all_missing(self):
        ledger = ql.load_ledger(self.dir)
        self.assertEqual(ledger["schema"], ql.SCHEMA)
        self.assertEqual([entry["provider"] for entry in ledger["entries"]], list(ql.PROVIDER_IDS))

        project = ql.project_ledger(self.dir, now=self.now)
        self.assertEqual(len(project["entries"]), 7)

        names = dict(ql.PROVIDERS)
        for entry in project["entries"]:
            self.assertEqual(entry["name"], names[entry["provider"]])
            self.assertEqual(entry["freshness"], "missing")
            self.assertEqual(entry["level"], "unknown")
            self.assertEqual(entry["status_label"], "缺测")
            for key in (
                "plan",
                "used_percent",
                "balance",
                "unit",
                "reset_at",
                "observed_at",
                "source_label",
                "remaining_percent",
            ):
                self.assertIsNone(entry[key], key)

    def test_qwen_first_record_fresh_ok(self):
        ql.record_observation(
            self.dir,
            "qwen_token_plan",
            plan="Lite",
            used_percent=16.45,
            reset_at="2026-12-17T00:00:00+08:00",
            observed_at="2026-12-04T18:45:00+08:00",
            source="web_snapshot",
            now=self.now,
        )
        entry = self._project_entry("qwen_token_plan")
        self.assertEqual(entry["freshness"], "fresh")
        self.assertEqual(entry["level"], "ok")
        self.assertEqual(entry["remaining_percent"], 83.55)
        self.assertEqual(entry["status_label"], "正常")
        self.assertEqual(entry["source_label"], "网页快照")

    def test_used_85_is_warn(self):
        self._record("muse", used_percent=85)
        entry = self._project_entry("muse")
        self.assertEqual(entry["level"], "warn")
        self.assertEqual(entry["status_label"], "余量低于20%")
        self.assertEqual(entry["remaining_percent"], 15.0)

    def test_used_100_is_critical(self):
        self._record("muse", used_percent=100)
        entry = self._project_entry("muse")
        self.assertEqual(entry["level"], "critical")
        self.assertEqual(entry["status_label"], "已用完")
        self.assertEqual(entry["remaining_percent"], 0.0)

    def test_deepseek_zero_balance_without_percent_is_critical(self):
        self._record("deepseek", balance=0, unit="CNY")
        entry = self._project_entry("deepseek")
        self.assertEqual(entry["level"], "critical")
        self.assertEqual(entry["status_label"], "已用完")
        self.assertIsNone(entry["remaining_percent"])

    def test_observation_older_than_seven_days_is_stale(self):
        observed = self.now - timedelta(days=8)
        self._record("muse", used_percent=10, observed_at=observed)
        entry = self._project_entry("muse")
        self.assertEqual(entry["freshness"], "stale")
        self.assertEqual(entry["status_label"], "过期")

    def test_reset_at_past_is_stale(self):
        reset_at = self.now - timedelta(hours=1)
        self._record("muse", used_percent=10, reset_at=reset_at)
        entry = self._project_entry("muse")
        self.assertEqual(entry["freshness"], "stale")
        self.assertEqual(entry["status_label"], "过期")

    def test_future_observation_over_five_minutes_rejected(self):
        future = self.now + timedelta(minutes=6)
        with self.assertRaises(ValueError):
            ql.record_observation(
                self.dir,
                "muse",
                used_percent=10,
                source="manual",
                observed_at=future,
                now=self.now,
            )

    def test_invalid_used_percent_rejected(self):
        bad_values = [-1, 101, True, math.nan, "5"]
        for bad in bad_values:
            with self.assertRaises(ValueError):
                ql.record_observation(
                    self.dir,
                    "muse",
                    used_percent=bad,
                    source="manual",
                    observed_at=self.now,
                    now=self.now,
                )

    def test_invalid_source_rejected(self):
        with self.assertRaises(ValueError):
            ql.record_observation(
                self.dir,
                "muse",
                used_percent=10,
                source="bad",
                observed_at=self.now,
                now=self.now,
            )

    def test_unknown_provider_rejected(self):
        with self.assertRaises(ValueError):
            ql.record_observation(
                self.dir,
                "unknown",
                used_percent=10,
                source="manual",
                observed_at=self.now,
                now=self.now,
            )

    def test_requires_used_percent_or_balance(self):
        with self.assertRaises(ValueError):
            ql.record_observation(
                self.dir,
                "muse",
                source="manual",
                observed_at=self.now,
                now=self.now,
            )

    def test_secret_like_plan_rejected(self):
        bad_plans = [
            "sk-abc",
            "Bearer token",
            "cookie",
            "api_key",
            "api key",
            "api-key",
            "traceback",
            "a/b",
            "x" * 33,
        ]
        for plan in bad_plans:
            with self.assertRaises(ValueError):
                self._record("muse", plan=plan)

    def test_record_deepseek_success_prefers_cny(self):
        def query(api_key):
            return {
                "balance_infos": [
                    {"currency": "USD", "total_balance": 5},
                    {"currency": "CNY", "total_balance": "12.34"},
                ]
            }

        entry = ql.record_deepseek(self.dir, "test-key", query=query, now=self.now)
        self.assertEqual(entry["balance"], 12.34)
        self.assertEqual(entry["unit"], "CNY")
        self.assertEqual(entry["source"], "official_api")
        self.assertEqual(entry["plan"], "API 余额")

        text = (self.dir / ql.LEDGER_FILENAME).read_text(encoding="utf-8")
        self.assertNotIn("test-key", text)

    def test_record_deepseek_failure_keeps_ledger(self):
        self._record("muse", used_percent=10)
        path = self.dir / ql.LEDGER_FILENAME
        before = path.read_bytes()

        def query(api_key):
            raise Exception("network failure")

        with self.assertRaises(RuntimeError) as ctx:
            ql.record_deepseek(self.dir, "test-key", query=query, now=self.now)

        self.assertEqual(str(ctx.exception), "unavailable")
        self.assertNotIn("test-key", str(ctx.exception))
        self.assertEqual(path.read_bytes(), before)

        ledger = ql.load_ledger(self.dir)
        deepseek = next(entry for entry in ledger["entries"] if entry["provider"] == "deepseek")
        self.assertIsNone(deepseek["observed_at"])

    def test_corrupted_file_returns_empty_ledger(self):
        path = self.dir / ql.LEDGER_FILENAME
        path.write_text("{invalid", encoding="utf-8")
        ledger = ql.load_ledger(self.dir)
        self.assertEqual(len(ledger["entries"]), 7)
        self.assertIsNone(ledger["entries"][0]["used_percent"])

    def test_oversized_file_returns_empty_ledger(self):
        path = self.dir / ql.LEDGER_FILENAME
        path.write_text("x" * (ql.MAX_FILE_BYTES + 1), encoding="ascii")
        ledger = ql.load_ledger(self.dir)
        self.assertEqual(len(ledger["entries"]), 7)

    def test_symlink_ledger_returns_empty(self):
        target_tmp = tempfile.TemporaryDirectory()
        self.addCleanup(target_tmp.cleanup)
        target = Path(target_tmp.name) / "real.json"
        target.write_text(json.dumps({"schema": ql.SCHEMA, "entries": []}), encoding="utf-8")

        link = self.dir / ql.LEDGER_FILENAME
        try:
            os.symlink(target, link)
        except (OSError, NotImplementedError):
            self.skipTest("symlink unsupported")

        ledger = ql.load_ledger(self.dir)
        self.assertEqual(len(ledger["entries"]), 7)

    def test_file_permission_is_0600(self):
        if os.name != "posix":
            self.skipTest("POSIX-only permission check")
        self._record("muse")
        mode = stat.S_IMODE((self.dir / ql.LEDGER_FILENAME).stat().st_mode)
        self.assertEqual(mode, 0o600)

    def test_cli_record_and_show(self):
        rc = ql.main(
            [
                "record",
                "--dir",
                str(self.dir),
                "--provider",
                "muse",
                "--used-percent",
                "10",
                "--source",
                "manual",
                "--observed-at",
                self.now.isoformat(),
            ]
        )
        self.assertEqual(rc, 0)

        buffer = io.StringIO()
        with contextlib.redirect_stdout(buffer):
            rc = ql.main(["show", "--dir", str(self.dir)])
        self.assertEqual(rc, 0)

        payload = json.loads(buffer.getvalue())
        muse = next(entry for entry in payload["entries"] if entry["provider"] == "muse")
        self.assertEqual(muse["used_percent"], 10.0)

    def test_record_does_not_overwrite_other_entries(self):
        self._record("muse", used_percent=10)
        self._record("chatgpt", balance=5, unit="USD")

        ledger = ql.load_ledger(self.dir)
        muse = next(entry for entry in ledger["entries"] if entry["provider"] == "muse")
        chatgpt = next(entry for entry in ledger["entries"] if entry["provider"] == "chatgpt")
        qwen = next(entry for entry in ledger["entries"] if entry["provider"] == "qwen_token_plan")

        self.assertEqual(muse["used_percent"], 10.0)
        self.assertEqual(chatgpt["balance"], 5.0)
        self.assertIsNone(qwen["used_percent"])


if __name__ == "__main__":
    unittest.main()
