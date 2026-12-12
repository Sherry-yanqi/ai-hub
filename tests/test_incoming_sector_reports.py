import os
import tempfile
import unittest
from datetime import date
from pathlib import Path
from unittest.mock import patch

from scripts.incoming_sector_reports import SECTORS, parse_report, scan_reports


class IncomingSectorReportsTests(unittest.TestCase):
    def setUp(self):
        self.tmp_path = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.today = date(2026, 12, 12)

    def write_report(self, filename, published_on, sector, title):
        path = self.tmp_path / filename
        path.write_text(
            f"# {title}\n板块: {sector}\n发布日期: {published_on}\n\n## 正文\n样例",
            encoding="utf-8",
        )
        return path

    def test_parse_markdown_header_and_sources(self):
        report = parse_report(
            "# 黄金研报\n"
            "- **板块**：黄金\n"
            "- **发布日期：**2026-12-12\n"
            "- 评分: 0\n"
            "- 核心结论：样例结论\n"
            "- 失效红线：样例红线\n"
            "- 一手来源链接：[公告](https://example.org/report) <https://example.org/source> "
            "[无效](javascript:alert(1))\n\n"
            "## 正文\n核心结论：保留在正文"
        )
        self.assertEqual(report["title"], "黄金研报")
        self.assertEqual(report["sector"], "黄金")
        self.assertEqual(report["published_on"], "2026-12-12")
        self.assertEqual(report["score"], "0")
        self.assertEqual(report["conclusion"], "样例结论")
        self.assertEqual(report["red_line"], "样例红线")
        self.assertEqual(report["sources"], [
            {"label": "公告", "url": "https://example.org/report"},
            {"label": "https://example.org/source", "url": "https://example.org/source"},
        ])
        self.assertEqual(report["body"], "## 正文\n核心结论：保留在正文")

    def test_latest_by_published_date_and_revision_in_fixed_order(self):
        self.write_report("2026-12-12-黄金.md", "2026-12-01", "黄金", "较早发布")
        self.write_report("2026-12-11-黄金.md", "2026-12-11", "黄金", "初稿")
        revised = self.write_report("2026-12-11-黄金-2.md", "2026-12-11", "黄金", "修订稿")
        os.utime(revised, (1_800_000_000, 1_800_000_000))
        self.write_report("2026-12-12-券商.md", "2026-12-12", "机器人", "板块不匹配")
        (self.tmp_path / "2026-12-12-半导体.md").symlink_to(revised)
        with patch.dict(os.environ, {"IRS_INCOMING_DIR": str(self.tmp_path)}):
            result = scan_reports(today=self.today)
        self.assertEqual([item["sector"] for item in result["items"]], list(SECTORS))
        self.assertEqual(result["items"][5]["report"]["title"], "修订稿")
        self.assertEqual(result["counts"], {"齐全": 1, "过期": 0, "空窗": 10})
        self.assertIsNotNone(result["latest_file_at"])

    def test_14_day_boundary(self):
        self.write_report("2026-11-28-黄金.md", "2026-11-28", "黄金", "14 天")
        self.write_report("2026-11-27-券商.md", "2026-11-27", "券商", "15 天")
        result = scan_reports(self.tmp_path, today=self.today)
        self.assertEqual(result["counts"], {"齐全": 1, "过期": 1, "空窗": 9})

    def test_missing_and_empty_directory(self):
        for directory in (self.tmp_path, self.tmp_path / "missing"):
            with self.subTest(directory=directory):
                result = scan_reports(directory, today=self.today)
                self.assertEqual(result["counts"], {"齐全": 0, "过期": 0, "空窗": 11})
                self.assertIsNone(result["latest_file_at"])
                self.assertTrue(all(item["report"] is None for item in result["items"]))
