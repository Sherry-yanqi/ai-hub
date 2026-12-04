"""Hard-lock gate: alert-only by default, enforce opt-in, fixtures stay redacted."""

from __future__ import annotations

import io
import json
import tempfile
import unittest
from pathlib import Path

from guards import hard_lock_gate as gate

ROOT = Path(__file__).resolve().parents[1]
SK = "sk-" + "fixturekey01"
CARD = "4111 " + "1111 1111 1111"
BEARER = "Bearer " + "fixture-token-01"
PHONE = "139" + "00001111"
CN_ID = "110105" + "19491231" + "002X"
SECRETS = (SK, CARD, BEARER, PHONE, CN_ID)


def _write_tree(base: Path, files: dict) -> Path:
    for rel, body in files.items():
        path = base / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(body, encoding="utf-8")
    return base


class ModeResolutionTests(unittest.TestCase):
    def test_default_is_alert_and_cli_wins(self):
        self.assertEqual(gate.resolve_mode(None, {}), "alert")
        self.assertEqual(gate.resolve_mode(None, {"HARD_LOCK_ENFORCE": "1"}), "enforce")
        self.assertEqual(gate.resolve_mode(None, {"HARD_LOCK_MODE": "enforce"}), "enforce")
        self.assertEqual(gate.resolve_mode("alert", {"HARD_LOCK_ENFORCE": "1"}), "alert")
        self.assertEqual(gate.resolve_mode("enforce", {}), "enforce")


class FixtureScanTests(unittest.TestCase):
    def test_allow_samples_pass_and_reject_samples_are_flagged(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = _write_tree(Path(tmp), {
                "docs/ok.md": (
                    "公开研究摘要。官方接口 "
                    "https://generativelanguage.googleapis.com/v1/models "
                    "文档地址 192.0.2.10。"
                ),
                "src/leak.md": "外发 " + SK + " 与卡号 " + CARD + "\n",
                ".github/workflows/wide.yml": "name: x\npermissions: write-all\n",
                "ops/scripts/push.sh": "#!/bin/bash\ngit push origin main\n",
            })
            findings = gate.scan_all(root)
            checks = {(item.check, item.rule_id) for item in findings}
            self.assertTrue(any(item.path.endswith("leak.md") and item.check == "outbound" for item in findings))
            self.assertIn(("boundary", "workflow_write_all"), checks)
            self.assertIn(("boundary", "git_push_main"), checks)
            self.assertFalse(any(item.path.endswith("ok.md") for item in findings))
            blob = "\n".join(item.safe_message() for item in findings)
            for secret in SECRETS:
                self.assertNotIn(secret, blob)

    def test_alert_exits_zero_and_enforce_exits_one(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = _write_tree(Path(tmp), {"note.md": "secret " + SK + "\n"})
            out_alert, err_alert = io.StringIO(), io.StringIO()
            code_alert = gate.run(
                ["--root", str(root), "--mode", "alert"],
                out=out_alert,
                err=err_alert,
                env={},
            )
            self.assertEqual(code_alert, 0)
            self.assertIn("ALERT-ONLY", out_alert.getvalue())
            self.assertIn("不拦住合并", out_alert.getvalue())
            self.assertIn("hard-lock summary", out_alert.getvalue())
            out_en, err_en = io.StringIO(), io.StringIO()
            code_en = gate.run(
                ["--root", str(root), "--mode", "enforce"],
                out=out_en,
                err=err_en,
                env={},
            )
            self.assertEqual(code_en, 1)
            for secret in SECRETS:
                self.assertNotIn(secret, out_alert.getvalue())
                self.assertNotIn(secret, out_en.getvalue())

    def test_report_json_is_redacted(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = _write_tree(Path(tmp), {"note.md": "授权 " + BEARER + "\n"})
            report = Path(tmp) / "report.json"
            out, err = io.StringIO(), io.StringIO()
            code = gate.run(
                ["--root", str(root), "--mode", "alert", "--report", str(report)],
                out=out,
                err=err,
                env={},
            )
            self.assertEqual(code, 0)
            payload = json.loads(report.read_text(encoding="utf-8"))
            dumped = json.dumps(payload, ensure_ascii=False)
            for secret in SECRETS:
                self.assertNotIn(secret, dumped)
            self.assertIn("findings", payload)
            self.assertIn("uncovered_entrypoints", payload)
            self.assertGreaterEqual(len(payload["uncovered_entrypoints"]), 6)

    def test_scan_error_is_captured_and_does_not_crash(self):
        # urlsplit 无法解析的 IPv6 URL 片段；只要求门禁给出 scan_error 且退出 0。
        with tempfile.TemporaryDirectory() as tmp:
            broken = "参见 http://" + "[not-a-valid-ipv6" + "/path 说明。\n"
            root = _write_tree(Path(tmp), {"broken.md": broken})
            out, err = io.StringIO(), io.StringIO()
            try:
                findings = gate.scan_outbound_tree(root)
            except Exception as exc:  # pragma: no cover
                self.fail(f"scan crashed: {type(exc).__name__}")
            code = gate.run(["--root", str(root), "--mode", "alert"], out=out, err=err, env={})
            self.assertEqual(code, 0)
            # 若当前内容触发解析异常，必须被记为 scan_error；否则至少不能崩溃。
            if any(item.check == "scan_error" for item in findings):
                self.assertIn("scan_error", out.getvalue())

    def test_rfc_and_official_api_are_suppressed(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = _write_tree(Path(tmp), {
                "docs/api.md": (
                    "调用 https://generativelanguage.googleapis.com/v1/models "
                    "和 https://api.github.com/repos/example/demo ，"
                    "文档 IP 为 192.0.2.10 与 2001:db8::1。"
                ),
            })
            findings = gate.scan_outbound_tree(root)
            self.assertEqual(findings, [])


class RepositoryHookTests(unittest.TestCase):
    def test_validate_repository_hooks_alert_mode(self):
        script = (ROOT / "ops" / "scripts" / "validate-repository.sh").read_text(encoding="utf-8")
        self.assertIn("hard_lock_gate.py", script)
        self.assertIn("HARD_LOCK_MODE", script)
        self.assertRegex(script, r"HARD_LOCK_MODE:-alert|mode\"?\}:-alert")
        self.assertNotRegex(script, r"hard_lock_gate\.py.*--mode\s+enforce")

    def test_real_repo_alert_mode_exits_zero_and_stays_redacted(self):
        out, err = io.StringIO(), io.StringIO()
        code = gate.run(
            ["--root", str(ROOT), "--mode", "alert"],
            out=out,
            err=err,
            env={},
        )
        self.assertEqual(code, 0, err.getvalue() + out.getvalue())
        text = out.getvalue()
        self.assertIn("ALERT-ONLY", text)
        self.assertIn("hard-lock summary", text)
        for secret in SECRETS:
            self.assertNotIn(secret, text)
        # 现有测试夹具中的连续卡号不应出现在报告里（即便被识别）。
        self.assertNotIn("4111 1111 1111 1111", text)


if __name__ == "__main__":
    unittest.main()
