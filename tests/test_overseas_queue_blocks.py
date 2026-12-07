"""海外情报五分项：缺目录不得填 0；不得用通用队列或 Muse 交卷冒充。"""

import json
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

import overseas_queue_blocks as oq  # noqa: E402

LABELS = ["收件", "待审", "获批", "正式发布", "超时留档"]


class OverseasQueueTests(unittest.TestCase):
    def test_missing_snapshot_and_dirs_are_unverified_not_zero(self):
        tmp = Path(tempfile.mkdtemp(prefix="oq_miss_"))
        self.addCleanup(__import__("shutil").rmtree, tmp, ignore_errors=True)
        res = oq.build_overseas_blocks([str(tmp)])
        for label in LABELS:
            self.assertEqual(res[label]["state"], "unverified")
            self.assertIsNone(res[label]["count"])

    def test_snapshot_null_and_observed_zero(self):
        tmp = Path(tempfile.mkdtemp(prefix="oq_snap_"))
        self.addCleanup(__import__("shutil").rmtree, tmp, ignore_errors=True)
        out = tmp / "outputs"
        out.mkdir()
        (out / "overseas_queue_snapshot.json").write_text(json.dumps({
            "schema": "overseas_queue_snapshot_v1",
            "收件": {"count": None, "state": "unverified", "observed_at": "2026-12-07T00:00:00Z"},
            "待审": {"count": 5, "state": "observed", "observed_at": "2026-12-07T00:00:00Z"},
            "获批": None,
            "正式发布": {"count": 0, "state": "observed", "observed_at": "2026-12-07T00:00:00Z"},
            "超时留档": {"count": 2, "state": "observed", "observed_at": "2026-12-07T00:00:00Z"},
        }, ensure_ascii=False), encoding="utf-8")
        res = oq.build_overseas_blocks([str(tmp)])
        self.assertEqual(res["收件"]["state"], "unverified")
        self.assertEqual(res["待审"]["count"], 5)
        self.assertEqual(res["待审"]["state"], "observed")
        self.assertEqual(res["获批"]["state"], "unverified")
        self.assertEqual(res["正式发布"]["count"], 0)
        self.assertEqual(res["正式发布"]["state"], "observed")

    def test_staging_dir_counts_received_only(self):
        tmp = Path(tempfile.mkdtemp(prefix="oq_dir_"))
        self.addCleanup(__import__("shutil").rmtree, tmp, ignore_errors=True)
        staging = tmp / "inbox" / "muse" / "staging"
        staging.mkdir(parents=True)
        (staging / "a.json").write_text("{}", encoding="utf-8")
        (staging / "b.json").write_text("{}", encoding="utf-8")
        pending = tmp / "inbox" / "review" / "pending"
        pending.mkdir(parents=True)
        (pending / "x.json").write_text("{}", encoding="utf-8")
        res = oq.build_overseas_blocks([str(tmp)])
        self.assertEqual(res["收件"]["state"], "observed")
        self.assertEqual(res["收件"]["count"], 2)
        self.assertEqual(res["待审"]["state"], "unverified")
        self.assertIsNone(res["待审"]["count"])

    def test_no_impersonation_from_overview_or_urls(self):
        tmp = Path(tempfile.mkdtemp(prefix="oq_noimp_"))
        self.addCleanup(__import__("shutil").rmtree, tmp, ignore_errors=True)
        out = tmp / "outputs"
        out.mkdir()
        (out / "overview.json").write_text(json.dumps({"review_backlog": {"count": 99}}), encoding="utf-8")
        (out / "overseas_queue_snapshot.json").write_text(json.dumps({
            "schema": "overseas_queue_snapshot_v1",
            "收件": {"count": 1, "state": "observed", "observed_at": "2026-12-07T00:00:00Z", "url": "https://example.invalid", "content": "secret"},
            "待审": {"count": None, "state": "unverified"},
            "获批": {"count": None, "state": "unverified"},
            "正式发布": {"count": None, "state": "unverified"},
            "超时留档": {"count": None, "state": "unverified"},
        }, ensure_ascii=False), encoding="utf-8")
        res = oq.build_overseas_blocks([str(tmp)])
        self.assertNotEqual(res["待审"].get("count"), 99)
        self.assertNotIn("url", res["收件"])
        self.assertNotIn("content", res["收件"])


if __name__ == "__main__":
    unittest.main()
