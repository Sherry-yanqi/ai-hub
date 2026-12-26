import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path


SCRIPT = Path(__file__).resolve().parents[1] / "scripts/reader_batch_preflight.py"
SUBJECT = "[Jarvis-Reader-v2.1]"


class ReaderPreflightTests(unittest.TestCase):
    def setUp(self):
        self.batch = {
            "as_of": "2026-12-22T00:00:00Z",
            "batch_id": "sync-20261222-0000-v2",
            "ai_feed": [{"id": "a", "category": "商业模式", "date": "2026-12-22"}],
            "research": [{"id": "r", "date": "2026-12-22", "title": "样例",
                          "fact": "数据", "meaning": "分析", "condition": "增长",
                          "source": "https://example.org", "companies": []}],
            "items": [{"id": "i", "source": "https://example.org"}],
            "highlights": ["i", {"id": "r"}],
        }

    def check_cli(self, code, *extra, subject=SUBJECT, raw=None):
        with tempfile.TemporaryDirectory(dir=SCRIPT.parents[1]) as folder:
            path = Path(folder) / "batch.json"
            path.write_text(json.dumps(self.batch) if raw is None else raw, encoding="utf8")
            result = subprocess.run(
                [sys.executable, str(SCRIPT), str(path), "--subject", subject, *extra],
                stdout=subprocess.PIPE, stderr=subprocess.PIPE, universal_newlines=True,
            )
        self.assertEqual(result.returncode, code, result.stderr + result.stdout)
        self.assertIn("FAIL" if code else "PASS", result.stdout)
        return result.stdout

    def test_valid(self):
        self.assertEqual(self.check_cli(0).strip(), "PASS sync-20261222-0000-v2")

    def test_suffix(self):
        self.assertIn("subject", self.check_cli(1, subject=SUBJECT + " "))

    def test_invalid_json(self):
        for raw in ("{", "[]"):
            self.assertIn("JSON", self.check_cli(1, raw=raw))

    def test_nonstandard_json_constant(self):
        self.batch["value"] = float("nan")
        self.assertIn("JSON", self.check_cli(1))

    def test_metadata(self):
        self.batch["batch_id"] = "sync-20261222-000"
        for stamp in ("2026-02-30T00:00:00Z", "2026-12-22T00:00:00+08:00",
                      "2026-12-22T00:00:00"):
            self.batch["as_of"] = stamp
            out = self.check_cli(1)
            for marker in ("as_of", "batch_id", "错误数 2"):
                self.assertIn(marker, out)

    def test_extend(self):
        self.batch["ai_feed"].append({"category": "工具"})
        self.assertIn("category", self.check_cli(1))
        self.check_cli(0, "--allow-category", "工具")

    def test_banned_even_with_override(self):
        self.batch["ai_feed"][0]["category"] = "商机"
        self.assertIn("商业模式", self.check_cli(1, "--allow-category", "商机"))

    def test_future_dates(self):
        self.batch["as_of"] = "2026-12-22T23:59:59.99+00:00"
        for section in ("ai_feed", "research", "items"):
            self.batch[section][0]["date"] = "2026-12-23"
        self.assertIn("错误数 3", self.check_cli(1))

    def test_research(self):
        self.batch["research"][0].update(condition="  ", companies="x")
        out = self.check_cli(1)
        self.assertIn("condition", out)
        self.assertIn("companies", out)

    def test_missing_and_null_ids(self):
        self.batch["items"].extend([{}, {}, {"id": None}, {"id": None}])
        self.check_cli(0)

    def test_duplicate_across_sections(self):
        self.batch["items"].append({"id": "a"})
        self.assertIn("id 重复", self.check_cli(1))

    def test_warnings(self):
        self.batch["items"][0]["source"] = "local"
        out = self.check_cli(0)
        self.assertEqual(out.count("WARN"), 1)
        self.assertIn("source", out)

    def test_dangling(self):
        for ref in ("missing", {"id": "missing"}, {}, []):
            self.batch["highlights"] = [ref]
            self.assertIn("FAIL highlights", self.check_cli(1))

    def test_daily(self):
        self.batch["batch_id"] = "ai-daily-20261222-1210.extra"
        for category in ("系统优化", "内容选题"):
            self.batch["ai_feed"][0]["category"] = category
            self.check_cli(0)

    def test_closed_schema(self):
        row = self.batch["research"][0]
        self.batch["highlights"] = []
        for field in list(row):
            value = row.pop(field)
            self.assertIn("research[0]." + field, self.check_cli(1))
            row[field] = value
        row["extra"] = None
        self.assertIn("非法字段", self.check_cli(1))
