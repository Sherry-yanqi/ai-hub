"""服务器与运维页的只读入口：日备、周归档、硬锁告警、额度观测。"""

import json
import os
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

import cockpit_v2  # noqa: E402

UTC = timezone.utc
NOW = datetime(2026, 12, 7, 1, 0, tzinfo=UTC)


def iso(moment: datetime) -> str:
    return moment.astimezone(UTC).isoformat(timespec="seconds")


def make_dash(case, read_map=None):
    tmp = Path(tempfile.mkdtemp(prefix="ops_entry_"))
    case.addCleanup(__import__("shutil").rmtree, tmp, ignore_errors=True)
    root = tmp / "repo"
    vault = tmp / "vault"
    (root / "outputs").mkdir(parents=True)
    vault.mkdir()
    reads = dict(read_map or {})

    def read(source):
        if source in reads:
            return reads[source]
        raise FileNotFoundError(source)

    return __import__("types").SimpleNamespace(root=root, vault=vault, read=read, ledger_path=None, github=None, startup_identity={})


def swap(case, name, value):
    old = getattr(cockpit_v2, name)
    setattr(cockpit_v2, name, value)
    case.addCleanup(setattr, cockpit_v2, name, old)


class BackupTimeTests(unittest.TestCase):
    def test_times_come_from_manifest_or_archive_and_paths_stay_out(self):
        root = Path(tempfile.mkdtemp(prefix="backup_obs_"))
        self.addCleanup(__import__("shutil").rmtree, root, ignore_errors=True)
        daily = root / "SENTINEL_BACKUP_DIR"
        weekly = root / "SENTINEL_WEEKLY_DIR"
        stamp = daily / "20261207T010000Z"
        stamp.mkdir(parents=True)
        created = NOW - timedelta(hours=2)
        (stamp / "manifest.json").write_text(json.dumps({
            "tool": "vault_backup",
            "created_at": iso(created),
            "vault": "/home/lixianrui/vault",
            "files": [{"path": "ledger/work.sqlite"}],
        }), encoding="utf-8")
        enc = daily / "20261207T020000Z.tar.gz.enc"
        enc.write_bytes(b"not-a-real-archive")
        enc_time = NOW - timedelta(hours=1)
        os.utime(enc, (enc_time.timestamp(), enc_time.timestamp()))
        weekly.mkdir()
        weekly_enc = weekly / "20261206T040000Z.tar.gz.enc"
        weekly_enc.write_bytes(b"weekly")
        weekly_time = NOW - timedelta(days=1)
        os.utime(weekly_enc, (weekly_time.timestamp(), weekly_time.timestamp()))
        (weekly / "notes.txt").write_text("ignore", encoding="utf-8")

        daily_at = cockpit_v2._latest_daily_success(daily)
        weekly_at = cockpit_v2._latest_weekly_archive(weekly)
        self.assertIsNotNone(daily_at)
        self.assertIsNotNone(weekly_at)
        self.assertAlmostEqual(daily_at.timestamp(), enc_time.timestamp(), delta=1)
        self.assertAlmostEqual(weekly_at.timestamp(), weekly_time.timestamp(), delta=1)
        self.assertIsNone(cockpit_v2._latest_daily_success(root / "missing"))
        self.assertIsNone(cockpit_v2._latest_weekly_archive(root / "missing"))

        dash = make_dash(self)
        swap(self, "BACKUP_OBSERVATION", lambda: {
            "daily_success_at": enc_time,
            "weekly_archive_at": weekly_time,
        })
        swap(self, "HARD_LOCK_SUMMARY", lambda: {"mode": "alert", "counts": {"findings": 2, "outbound": 2, "boundary": 0, "product": 1}})
        payload = cockpit_v2.build("ops", dash, NOW)
        text = json.dumps(payload, ensure_ascii=False)
        self.assertNotIn("SENTINEL_BACKUP_DIR", text)
        self.assertNotIn("/home/", text)
        self.assertNotIn("work.sqlite", text)
        daily_block = payload["entry_checks"]["daily_backup"]
        weekly_block = payload["entry_checks"]["weekly_archive"]
        self.assertEqual(daily_block["state"], "已观测")
        self.assertEqual(daily_block["at"], iso(enc_time))
        self.assertEqual(weekly_block["state"], "已观测")
        self.assertNotIn("count", daily_block)
        self.assertNotIn("path", daily_block)

    def test_missing_observation_is_unmeasured(self):
        dash = make_dash(self)
        swap(self, "BACKUP_OBSERVATION", lambda: {"daily_success_at": None, "weekly_archive_at": None})
        def explode():
            raise RuntimeError("/home/lixianrui/secret")

        swap(self, "HARD_LOCK_SUMMARY", explode)
        payload = cockpit_v2.build("ops", dash, NOW)
        checks = payload["entry_checks"]
        self.assertEqual(checks["daily_backup"]["state"], "缺测")
        self.assertIsNone(checks["daily_backup"]["at"])
        self.assertEqual(checks["weekly_archive"]["state"], "缺测")
        lock = checks["hard_lock"]
        self.assertIsNone(lock["counts"])
        self.assertEqual(lock["mode_label"], "缺测")
        self.assertNotIn("blocked", lock)
        text = json.dumps(payload, ensure_ascii=False)
        self.assertNotIn("/home/", text)
        self.assertNotIn("已阻断", text)


class HardLockDisplayTests(unittest.TestCase):
    def test_alert_is_not_reported_as_blocked(self):
        dash = make_dash(self)
        swap(self, "BACKUP_OBSERVATION", lambda: {})
        swap(self, "HARD_LOCK_SUMMARY", lambda: {
            "mode": "alert",
            "blocked": True,
            "counts": {"findings": 3, "outbound": 1, "boundary": 0, "product": 1, "tests": True},
        })
        lock = cockpit_v2.build("ops", dash, NOW)["entry_checks"]["hard_lock"]
        self.assertEqual(lock["mode"], "alert")
        self.assertEqual(lock["mode_label"], "只读告警（不拦住合并）")
        self.assertNotIn("blocked", lock)
        self.assertEqual(lock["counts"]["findings"], 3)
        self.assertNotIn("tests", lock["counts"])
        self.assertIn("不等于已经阻断", lock["note"])

    def test_enforce_switch_is_named_without_calling_the_alert_blocked(self):
        dash = make_dash(self)
        swap(self, "BACKUP_OBSERVATION", lambda: {})
        swap(self, "HARD_LOCK_SUMMARY", lambda: {"mode": "enforce", "counts": {"findings": 0}})
        lock = cockpit_v2.build("ops", dash, NOW)["entry_checks"]["hard_lock"]
        self.assertEqual(lock["mode_label"], "阻断开关已打开")
        self.assertNotIn("已阻断", json.dumps(lock, ensure_ascii=False))
        self.assertEqual(lock["counts"], {"findings": 0})

    def test_live_summary_does_not_change_the_switch(self):
        before = os.environ.get("HARD_LOCK_ENFORCE"), os.environ.get("HARD_LOCK_MODE")
        cockpit_v2._HARD_LOCK_CACHE["value"] = None
        summary = cockpit_v2._default_hard_lock_summary()
        after = os.environ.get("HARD_LOCK_ENFORCE"), os.environ.get("HARD_LOCK_MODE")
        self.assertEqual(after, before)
        self.assertIn(summary["mode"], {"alert", "enforce"})
        self.assertIsInstance(summary["counts"]["findings"], int)
        self.assertNotIsInstance(summary["counts"]["findings"], bool)


class QuotaObservationTests(unittest.TestCase):
    def test_whitelist_keeps_evidence_and_time_only(self):
        collected = NOW - timedelta(minutes=30)
        dash = make_dash(self, {
            "quota_status": {
                "providers": [
                    {
                        "provider": "deepseek",
                        "status": "ok",
                        "collected_at": iso(collected),
                        "remaining_display": "REMAINING-SENTINEL-88.5",
                        "used_percent": 40,
                        "balance": 12,
                    },
                    {
                        "provider": "qwen_token_plan",
                        "status": "unconfigured",
                        "remaining_display": "SHOULD-NOT-APPEAR",
                    },
                ]
            }
        })
        swap(self, "BACKUP_OBSERVATION", lambda: {})
        swap(self, "HARD_LOCK_SUMMARY", lambda: {"mode": "alert", "counts": {}})
        payload = cockpit_v2.build("ops", dash, NOW)
        quota = payload["entry_checks"]["quota"]
        self.assertEqual(set(quota), {"evidence", "observed_at", "observed_at_cn", "note"})
        self.assertEqual(quota["evidence"], "已核到")
        self.assertEqual(quota["observed_at"], iso(collected))
        self.assertIn("不是正式验收通过", quota["note"])
        text = json.dumps(payload, ensure_ascii=False)
        self.assertNotIn("REMAINING-SENTINEL", text)
        self.assertNotIn("SHOULD-NOT-APPEAR", text)
        self.assertNotIn("remaining_display", text)
        self.assertNotIn("used_percent", text)
        self.assertNotIn("balance", text)

    def test_unconfigured_board_is_unmeasured(self):
        dash = make_dash(self, {"quota_status": {"litellm": {"status": "unconfigured", "remaining_display": "9"}}})
        swap(self, "BACKUP_OBSERVATION", lambda: {})
        swap(self, "HARD_LOCK_SUMMARY", lambda: {"mode": "nope"})
        quota = cockpit_v2.build("ops", dash, NOW)["entry_checks"]["quota"]
        self.assertEqual(quota["evidence"], "缺测")
        self.assertIsNone(quota["observed_at"])
        self.assertNotIn("9", json.dumps(quota, ensure_ascii=False))

    def test_observation_without_time_stays_without_a_time(self):
        dash = make_dash(self, {"quota_status": {"providers": [{"status": "stale", "collected_at": "REMAINING-SENTINEL"}]}})
        swap(self, "BACKUP_OBSERVATION", lambda: {})
        swap(self, "HARD_LOCK_SUMMARY", lambda: {"mode": "alert", "counts": {"findings": 1}})
        quota = cockpit_v2.build("ops", dash, NOW)["entry_checks"]["quota"]
        self.assertEqual(quota["evidence"], "已核到")
        self.assertIsNone(quota["observed_at"])
        self.assertIsNone(quota["observed_at_cn"])


if __name__ == "__main__":
    unittest.main()