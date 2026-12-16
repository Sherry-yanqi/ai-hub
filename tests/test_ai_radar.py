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
        self.assertEqual(run.call_args.kwargs["timeout"], 180)

    def test_summary_timeout_fails_without_exposing_command_or_input(self):
        with (
            mock.patch.object(ai_radar, "fetch_github", return_value=[{"url": "https://example.org"}]),
            mock.patch.object(ai_radar.subprocess, "run", side_effect=subprocess.TimeoutExpired("private", 180)),
        ):
            report, code, warnings = ai_radar.run_radar(["github"], 1, "summary")
        self.assertEqual((report, code), ("", 1))
        self.assertEqual(warnings, ["summarize command timed out after 180s"])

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

    # ---- 阶段 3 新增测试 ----

    def test_no_config_flag_uses_default_queries_even_if_config_files_exist(self):
        """未传 --config 时必须使用 DEFAULT_QUERIES，不因文件存在而自动加载。"""
        captured = {}

        def fake_run_radar(source_names, top, summarize_cmd=None, dry_run=False, queries=None, days=14, archive_out=None):
            captured["queries"] = queries
            return "# dummy", 0, []

        with tempfile.TemporaryDirectory() as tmp:
            # 在临时目录伪造一个可能被误读的配置文件
            fake_cfg = Path(tmp) / "source_registry.json"
            fake_cfg.write_text(json.dumps({"queries": ["should_not_load"]}), encoding="utf-8")
            with mock.patch.object(ai_radar, "run_radar", side_effect=fake_run_radar):
                with mock.patch.object(ai_radar.Path, "cwd", return_value=Path(tmp)):
                    rc = ai_radar.main([])
        self.assertEqual(rc, 0)
        self.assertEqual(captured["queries"], list(ai_radar.DEFAULT_QUERIES))

    def test_cron_simulation_uses_default_queries_and_days_eight(self):
        """模拟现网 cron 参数（--days 8、--out、--archive-out，不传 --queries 和 --config）。"""
        captured = {}

        def fake_run_radar(source_names, top, summarize_cmd=None, dry_run=False, queries=None, days=14, archive_out=None):
            captured["queries"] = queries
            captured["days"] = days
            return "# dummy", 0, []

        with tempfile.TemporaryDirectory() as tmp:
            out_path = Path(tmp) / "report.md"
            archive_path = Path(tmp) / "archive.json"
            with mock.patch.object(ai_radar, "run_radar", side_effect=fake_run_radar):
                rc = ai_radar.main(["--days", "8", "--out", str(out_path), "--archive-out", str(archive_path)])
        self.assertEqual(rc, 0)
        self.assertEqual(captured["queries"], list(ai_radar.DEFAULT_QUERIES))
        self.assertEqual(captured["days"], 8)

    def test_explicit_config_overrides_default_queries(self):
        """显式传入 --config 且文件含自定义 queries 时应使用配置中的查询词。"""
        captured = {}

        def fake_run_radar(source_names, top, summarize_cmd=None, dry_run=False, queries=None, days=14, archive_out=None):
            captured["queries"] = queries
            return "# dummy", 0, []

        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = Path(tmp) / "custom.json"
            cfg_path.write_text(json.dumps({"queries": ["custom_q1", "custom_q2"]}), encoding="utf-8")
            with mock.patch.object(ai_radar, "run_radar", side_effect=fake_run_radar):
                rc = ai_radar.main(["--config", str(cfg_path)])
        self.assertEqual(rc, 0)
        self.assertEqual(captured["queries"], ["custom_q1", "custom_q2"])

    def test_cli_queries_override_config_queries(self):
        """--config 与 --queries 同时显式传入时，命令行 --queries 优先。"""
        captured = {}

        def fake_run_radar(source_names, top, summarize_cmd=None, dry_run=False, queries=None, days=14, archive_out=None):
            captured["queries"] = queries
            return "# dummy", 0, []

        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = Path(tmp) / "custom.json"
            cfg_path.write_text(json.dumps({"queries": ["from_config"]}), encoding="utf-8")
            with mock.patch.object(ai_radar, "run_radar", side_effect=fake_run_radar):
                rc = ai_radar.main(["--config", str(cfg_path), "--queries", "from_cli"])
        self.assertEqual(rc, 0)
        self.assertEqual(captured["queries"], ["from_cli"])


    def test_repo_source_registry_is_not_auto_loaded(self):
        """仓库内即使已有 config/source_registry.json，未传 --config 也不得读取其中内容。"""
        repo_registry = Path(__file__).resolve().parents[1] / "config" / "source_registry.json"
        self.assertTrue(repo_registry.is_file(), "本 PR 应新增 config/source_registry.json")
        captured = {}

        def fake_run_radar(source_names, top, summarize_cmd=None, dry_run=False, queries=None, days=14, archive_out=None):
            captured["queries"] = queries
            return "# dummy", 0, []

        with mock.patch.object(ai_radar, "run_radar", side_effect=fake_run_radar):
            rc = ai_radar.main([])
        self.assertEqual(rc, 0)
        self.assertEqual(captured["queries"], list(ai_radar.DEFAULT_QUERIES))

    def test_missing_config_file_exits_nonzero(self):
        """--config 指向不存在的文件时应非 0 退出。"""
        with self.assertRaises(SystemExit) as ctx:
            ai_radar.main(["--config", "/nonexistent/path/config.json"])
        self.assertNotEqual(ctx.exception.code, 0)


if __name__ == "__main__":
    unittest.main()
