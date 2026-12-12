"""可视化证据回传验收：夹具服务、预期对照、记录门禁与敏感信息扫描。"""

from __future__ import annotations

import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
import sys

sys.path.insert(0, str(ROOT / "scripts"))
sys.path.insert(0, str(ROOT / "scripts" / "guards"))

import visual_acceptance  # noqa: E402
import visual_acceptance_guard  # noqa: E402

FIXTURES = ROOT / "tests" / "fixtures" / "visual-acceptance"
def _live_chrome():
    """CI 不启动浏览器：validate 只核对已提交的记录与哈希。本机/box 有 Chrome 时才跑实点验收。"""
    if os.environ.get("GITHUB_ACTIONS") == "true" or os.environ.get("VISUAL_ACCEPT_SKIP_BROWSER") == "1":
        return None
    return visual_acceptance.find_chrome()


CHROME = _live_chrome()


def _minimal_step(tab: str, ok: bool = True, clicked: bool = True) -> dict:
    return {
        "id": tab,
        "label": tab,
        "action": "点击页签",
        "selector": f'button.tab-btn[data-tab="{tab}"]',
        "clicked": clicked,
        "screenshot": f"screenshots/{tab}.png",
        "sha256": "abc",
        "bytes": 9000,
        "checks": [
            {"kind": "text", "expected": "ok", "ok": ok, "actual": "present" if ok else "missing"}
        ],
        "failures": [] if ok and clicked else ["failed"],
        "result": "pass" if ok and clicked else "fail",
    }


def _record(**overrides) -> dict:
    record = {
        "schema": "visual_acceptance_v1",
        "generated_at": "2026-12-04T11:00:00+08:00",
        "generated_at_cn": "2026-12-04 11:00 (UTC+8)",
        "page_scope": "测试范围",
        "html_files": visual_acceptance.list_watched_hashes(ROOT),
        "fixture_dir": "tests/fixtures/visual-acceptance",
        "machine_result": "pass",
        "human_review": visual_acceptance.empty_human_review(),
        "display_change_accepted": False,
        "steps": [
            _minimal_step("decision"),
            _minimal_step("tasks"),
            _minimal_step("architecture"),
            _minimal_step("ops"),
        ],
        "failures": [],
    }
    record.update(overrides)
    return record


PNG_HEADER = b"\x89PNG\r\n\x1a\n" + b"\x00" * 16


class FixtureServerTests(unittest.TestCase):
    def test_dashboard_envelope_and_loopback_only(self):
        server, base = visual_acceptance.start_fixture_server(
            ROOT / "dashboard.html",
            FIXTURES,
            root=ROOT,
        )
        self.assertTrue(base.startswith("http://127.0.0.1:"))
        try:
            import urllib.request

            with urllib.request.urlopen(base + "/api/dashboard?source=cockpit:decision") as resp:
                body = json.loads(resp.read().decode())
            self.assertIn("data", body)
            self.assertEqual(body["data"]["section"], "decision")
            self.assertIn("VISACCEPT-QUANT-SENTINEL", json.dumps(body, ensure_ascii=False))
            with urllib.request.urlopen(base + "/dashboard.html") as resp:
                html = resp.read().decode()
            self.assertIn("data-tab=\"decision\"", html)
            self.assertIn("sticky-chrome", html)
        finally:
            server.shutdown()
            server.server_close()

    def test_unknown_section_is_404(self):
        server, base = visual_acceptance.start_fixture_server(
            ROOT / "dashboard.html", FIXTURES, root=ROOT
        )
        try:
            import urllib.error
            import urllib.request

            with self.assertRaises(urllib.error.HTTPError) as ctx:
                urllib.request.urlopen(base + "/api/dashboard?source=cockpit:unknown")
            self.assertEqual(ctx.exception.code, 404)
        finally:
            server.shutdown()
            server.server_close()

    def test_refuses_non_loopback_bind(self):
        with self.assertRaises(ValueError):
            visual_acceptance.start_fixture_server(
                ROOT / "dashboard.html", FIXTURES, root=ROOT, host="0.0.0.0"
            )


class CompareAndRecordTests(unittest.TestCase):
    def test_mismatch_and_missing_click_fail(self):
        step = visual_acceptance.CORE_STEPS[0]
        actual = {
            "activeTab": "decision",
            "tabAriaSelected": "true",
            "panelActive": True,
            "topbarVisible": True,
            "sticky": {"exists": True, "position": "sticky", "visible": True, "y": 0},
            "panelText": "业务决策 量化信号总览",
            "bodyText": "业务决策",
        }
        compared = visual_acceptance.compare_step(step, actual, clicked=True, screenshot_ok=True)
        self.assertEqual(compared["result"], "fail")
        self.assertTrue(any("VISACCEPT-QUANT-SENTINEL" in item for item in compared["failures"]))

        actual["panelText"] = " ".join(step["expected_texts"])
        actual["bodyText"] = actual["panelText"]
        ok = visual_acceptance.compare_step(step, actual, clicked=True, screenshot_ok=True)
        self.assertEqual(ok["result"], "pass")

        missing_click = visual_acceptance.compare_step(step, actual, clicked=False, screenshot_ok=True)
        self.assertEqual(missing_click["result"], "fail")
        self.assertTrue(any("关键点击" in item for item in missing_click["failures"]))

        missing_shot = visual_acceptance.compare_step(step, actual, clicked=True, screenshot_ok=False)
        self.assertEqual(missing_shot["result"], "fail")
        self.assertTrue(any("真实截图" in item for item in missing_shot["failures"]))

    def test_human_review_required_to_accept_display_change(self):
        record = _record()
        self.assertFalse(visual_acceptance.display_change_accepted(record))
        record["display_change_accepted"] = True
        issues = visual_acceptance.validate_record(record, require_current_hashes=False)
        self.assertTrue(any("已验收" in item or "人工" in item for item in issues))

        record["human_review"] = {
            "status": "pass",
            "reviewer": "测试抽检人",
            "conclusion": "四张截图与预期一致",
            "reviewed_at": "2026-12-04 12:00 (UTC+8)",
            "note": "",
        }
        record["display_change_accepted"] = True
        # 无真实截图文件时仍会报缺图；这里不传 record_dir
        issues = visual_acceptance.validate_record(record, require_current_hashes=False)
        self.assertFalse(any("人工抽检" in item or "已验收" in item for item in issues))
        self.assertTrue(visual_acceptance.display_change_accepted(record))

    def test_stale_hash_is_rejected(self):
        record = _record()
        record["html_files"]["dashboard.html"] = {"sha256": "0" * 64, "size": 1}
        issues = visual_acceptance.validate_record(record, require_current_hashes=True)
        self.assertTrue(any("dashboard.html" in item for item in issues))

    def test_fixtures_have_no_public_ip_or_secrets(self):
        for path in sorted(FIXTURES.glob("*.json")):
            issues = visual_acceptance.scan_text_for_leaks(path.read_text(encoding="utf-8"))
            self.assertEqual(issues, [], path)


class GuardCliTests(unittest.TestCase):
    def test_missing_record_fails(self):
        with tempfile.TemporaryDirectory() as tmp:
            missing = Path(tmp) / "record.json"
            code = visual_acceptance_guard.run(["--record", str(missing)], out=mock.Mock(), err=mock.Mock())
            self.assertEqual(code, 1)

    def test_failed_machine_result_fails(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "record.json"
            record = _record(machine_result="fail", failures=["nope"])
            path.write_text(json.dumps(record), encoding="utf-8")
            code = visual_acceptance_guard.run(["--record", str(path)], out=mock.Mock(), err=mock.Mock())
            self.assertEqual(code, 1)

    def test_passing_record_with_matching_screenshots(self):
        with tempfile.TemporaryDirectory() as tmp:
            record_dir = Path(tmp)
            shot_dir = record_dir / "screenshots"
            shot_dir.mkdir()
            record = _record()
            for step in record["steps"]:
                png = PNG_HEADER + step["id"].encode()
                (record_dir / step["screenshot"]).write_bytes(png)
                step["sha256"] = visual_acceptance.sha256_bytes(png)
                step["bytes"] = len(png)
            path = record_dir / "record.json"
            path.write_text(json.dumps(record), encoding="utf-8")
            code = visual_acceptance_guard.run(["--record", str(path)], out=mock.Mock(), err=mock.Mock())
            self.assertEqual(code, 0)

    def test_require_human_review_blocks_pending(self):
        with tempfile.TemporaryDirectory() as tmp:
            record_dir = Path(tmp)
            (record_dir / "screenshots").mkdir()
            record = _record()
            for step in record["steps"]:
                png = PNG_HEADER + step["id"].encode()
                (record_dir / step["screenshot"]).write_bytes(png)
                step["sha256"] = visual_acceptance.sha256_bytes(png)
            path = record_dir / "record.json"
            path.write_text(json.dumps(record), encoding="utf-8")
            code = visual_acceptance_guard.run(
                ["--record", str(path), "--require-human-review"],
                out=mock.Mock(),
                err=mock.Mock(),
            )
            self.assertEqual(code, 1)


class MarkdownAndCliHelpTests(unittest.TestCase):
    def test_record_markdown_lists_expected_and_actual(self):
        record = _record()
        text = visual_acceptance.render_record_markdown(record)
        self.assertIn("预期", text)
        self.assertIn("实际", text)
        self.assertIn("人工抽检", text)
        self.assertIn("decision", text)

    def test_check_only_missing_file_returns_one(self):
        code = visual_acceptance.main(["--check-only", "--record", "/tmp/does-not-exist-visual-accept.json"])
        self.assertEqual(code, 1)


@unittest.skipUnless(CHROME, "需要本机 Chrome / Chromium，且非 GitHub Actions，才能跑真实无头验收")
class LiveHeadlessAcceptanceTests(unittest.TestCase):
    def test_reports_and_nested_system_tabs_live_run(self):
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "latest"
            record = visual_acceptance.run_acceptance(
                html_path=ROOT / "dashboard.html",
                fixture_dir=FIXTURES,
                out_dir=out,
                chrome_bin=CHROME,
            )
            self.assertEqual(record["machine_result"], "pass", record.get("failures"))
            self.assertEqual(len(record["steps"]), 7)
            self.assertEqual([step["id"] for step in record["steps"]], [
                "decision", "tasks", "architecture", "ops", "panorama", "commander", "sector_reports",
            ])
            for step in record["steps"]:
                self.assertTrue(step["clicked"], step)
                self.assertEqual(step["result"], "pass", step.get("failures"))
                shot = out / step["screenshot"]
                self.assertTrue(shot.is_file())
                self.assertGreater(shot.stat().st_size, 8000)
                self.assertEqual(shot.read_bytes()[:8], b"\x89PNG\r\n\x1a\n")
            self.assertFalse(record["display_change_accepted"])
            self.assertEqual(record["human_review"]["status"], "pending")
            issues = visual_acceptance.validate_record(
                record, record_dir=out, require_current_hashes=True
            )
            self.assertEqual(issues, [])


if __name__ == "__main__":
    unittest.main()
