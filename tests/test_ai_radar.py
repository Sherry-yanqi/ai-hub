import subprocess
import sys
import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import ai_radar


class AiRadarTests(unittest.TestCase):
    def test_deduplicates_sorts_and_limits_candidates(self):
        rows = [
            {"title": "low", "url": "https://x/low", "source": "GitHub", "score": 2, "summary": "low"},
            {"title": "high", "url": "https://x/high", "source": "Hacker News", "score": 9, "summary": "high"},
            {"title": "duplicate", "url": "https://x/high", "source": "GitHub", "score": 3, "summary": "duplicate"},
        ]
        with mock.patch.object(ai_radar, "fetch_github", return_value=rows), mock.patch.object(ai_radar, "fetch_hn", return_value=[]):
            report, code, warnings = ai_radar.run_radar(["github", "hn"], 2)
        self.assertEqual(code, 0)
        self.assertEqual(warnings, [])
        self.assertIn("# 每周 AI 进化简报", report)
        self.assertLess(report.index("high"), report.index("low"))
        self.assertEqual(report.count("https://x/high"), 1)

    def test_summarize_command_receives_candidates(self):
        row = {"title": "candidate", "url": "https://x/candidate", "source": "GitHub", "score": 4, "summary": "summary"}
        completed = subprocess.CompletedProcess([], 0, stdout="吸收建议：待 Gemini 复核", stderr="")
        with mock.patch.object(ai_radar, "fetch_github", return_value=[row]), mock.patch.object(ai_radar, "fetch_hn", return_value=[]), mock.patch.object(ai_radar.subprocess, "run", return_value=completed) as run:
            report, code, _ = ai_radar.run_radar(["github"], 5, "bl --config token-plan")
        self.assertEqual(code, 0)
        self.assertIn("## 千问 CLI 初筛摘要", report)
        self.assertIn("吸收建议", report)
        self.assertEqual(run.call_args.kwargs["input"].split(" | ")[0], "- candidate")

    def test_all_sources_failed_is_fail_closed(self):
        with mock.patch.object(ai_radar, "fetch_github", side_effect=TimeoutError), mock.patch.object(ai_radar, "fetch_hn", side_effect=OSError):
            report, code, warnings = ai_radar.run_radar(["github", "hn"], 5)
        self.assertNotEqual(code, 0)
        self.assertEqual(report, "")
        self.assertTrue(any("github failed" in item for item in warnings))

    def test_multiple_queries_merge_and_pass_time_window(self):
        calls = []

        def github(query, days):
            calls.append((query, days))
            return [{"title": query, "url": f"https://x/{query}", "source": "GitHub", "score": 1, "summary": query}]

        with mock.patch.object(ai_radar, "fetch_github", side_effect=github), mock.patch.object(ai_radar, "fetch_hn", return_value=[]):
            report, code, _ = ai_radar.run_radar(["github"], 5, queries=["agents", "local tools"], days=7)
        self.assertEqual(code, 0)
        self.assertEqual(calls, [("agents", 7), ("local tools", 7)])
        self.assertIn("local tools", report)

    def test_archive_keeps_candidates_beyond_top(self):
        rows = [
            {"title": "first", "url": "https://x/first", "source": "GitHub", "score": 10, "summary": "one"},
            {"title": "second", "url": "https://x/second", "source": "GitHub", "score": 2, "summary": "two"},
        ]
        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(ai_radar, "fetch_github", return_value=rows), mock.patch.object(ai_radar, "fetch_hn", return_value=[]):
            archive = Path(tmp) / "radar.json"
            report, code, _ = ai_radar.run_radar(["github"], 1, queries=["agents"], archive_out=archive)
            payload = json.loads(archive.read_text(encoding="utf-8"))
        self.assertEqual(code, 0)
        self.assertIn("first", report)
        self.assertEqual(payload["count"], 2)
        self.assertEqual([item["title"] for item in payload["candidates"]], ["first", "second"])


if __name__ == "__main__":
    unittest.main()
