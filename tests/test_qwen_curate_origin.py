import ipaddress
import os
import re
import sys
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts import qwen_curate


class QwenCurateOriginUrlTests(unittest.TestCase):
    def setUp(self):
        self._saved_origin = os.environ.pop(qwen_curate.ENV_ORIGIN_HOST, None)
        self.curated = {
            "count": 0,
            "raw_count": 0,
            "weekly_overview": "",
            "candidates": [],
        }

    def tearDown(self):
        if self._saved_origin is None:
            os.environ.pop(qwen_curate.ENV_ORIGIN_HOST, None)
        else:
            os.environ[qwen_curate.ENV_ORIGIN_HOST] = self._saved_origin

    def _last_nonempty_line(self, text):
        self.assertIsInstance(text, str)
        lines = [line.rstrip() for line in text.splitlines() if line.strip()]
        self.assertTrue(lines, "render_wechat_digest returned no non-empty lines")
        return lines[-1]

    def test_unset_env_returns_none(self):
        self.assertIsNone(qwen_curate.dashboard_url(env={}))

    def test_blank_env_returns_none(self):
        for value in ("", "   ", "\t\n"):
            with self.subTest(value=repr(value)):
                env = {qwen_curate.ENV_ORIGIN_HOST: value}
                self.assertIsNone(qwen_curate.dashboard_url(env=env))

    def test_valid_values(self):
        cases = {
            "dash.example.com": "https://dash.example.com/ai-hub/dashboard.html",
            "192.0.2.10": "https://192.0.2.10/ai-hub/dashboard.html",
            "192.0.2.10:8443": "https://192.0.2.10:8443/ai-hub/dashboard.html",
        }

        for value, expected in cases.items():
            with self.subTest(value=value):
                env = {qwen_curate.ENV_ORIGIN_HOST: value}
                self.assertEqual(qwen_curate.dashboard_url(env=env), expected)

    def test_default_environ_reads_os_environ(self):
        with mock.patch.dict(
            os.environ,
            {qwen_curate.ENV_ORIGIN_HOST: "192.0.2.10"},
            clear=False,
        ):
            self.assertEqual(
                qwen_curate.dashboard_url(),
                "https://192.0.2.10/ai-hub/dashboard.html",
            )

    def test_default_environ_unset_returns_none(self):
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop(qwen_curate.ENV_ORIGIN_HOST, None)
            self.assertIsNone(qwen_curate.dashboard_url())

    def test_invalid_values_return_none(self):
        invalid_values = (
            "https://example.com",
            "example.com/x",
            "example.com?x=1",
            "user@example.com",
            "example .com",
            "example.com:0",
            "example.com:70000",
            "example.com:port",
            "example.com" + chr(92) + "foo",
            "a" * 64 + ".example.com",
            "-example.com",
            ".example.com",
            "example.com.",
            ("a." * 127) + "a",
        )

        for value in invalid_values:
            with self.subTest(value=repr(value)):
                env = {qwen_curate.ENV_ORIGIN_HOST: value}
                self.assertIsNone(qwen_curate.dashboard_url(env=env))

    def test_render_last_line_with_url(self):
        with mock.patch.dict(
            os.environ,
            {qwen_curate.ENV_ORIGIN_HOST: "dash.example.com"},
            clear=False,
        ):
            text = qwen_curate.render_wechat_digest(self.curated)

        expected = (
            "📊 完整 0 条桌面决策看板："
            "https://dash.example.com/ai-hub/dashboard.html"
        )
        self.assertEqual(self._last_nonempty_line(text), expected)

    def test_render_last_line_without_url(self):
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop(qwen_curate.ENV_ORIGIN_HOST, None)
            text = qwen_curate.render_wechat_digest(self.curated)

        expected = (
            "📊 完整 0 条桌面决策看板："
            "地址未配置（在 Vault .env 设置 AI_HUB_ORIGIN_HOST）"
        )
        self.assertEqual(self._last_nonempty_line(text), expected)

    def test_render_last_line_with_invalid_value(self):
        with mock.patch.dict(
            os.environ,
            {qwen_curate.ENV_ORIGIN_HOST: "https://example.com"},
            clear=False,
        ):
            text = qwen_curate.render_wechat_digest(self.curated)

        expected = (
            "📊 完整 0 条桌面决策看板："
            "地址未配置（在 Vault .env 设置 AI_HUB_ORIGIN_HOST）"
        )
        self.assertEqual(self._last_nonempty_line(text), expected)


class QwenCurateSourceGuardTests(unittest.TestCase):
    def test_no_global_ipv4_literals_in_source(self):
        source_path = ROOT / "scripts" / "qwen_curate.py"
        self.assertTrue(source_path.is_file(), f"missing source file: {source_path}")

        text = source_path.read_text(encoding="utf-8")
        ipv4_re = re.compile(
            r"(?<![0-9.])(?:[0-9]{1,3}\.){3}[0-9]{1,3}(?![0-9.])"
        )

        excluded_networks = (
            ipaddress.ip_network("192.0.2.0/24"),
            ipaddress.ip_network("198.51.100.0/24"),
            ipaddress.ip_network("203.0.113.0/24"),
        )

        bad = []
        for match in ipv4_re.finditer(text):
            candidate = match.group(0)
            try:
                addr = ipaddress.IPv4Address(candidate)
            except ValueError:
                continue

            if any(addr in network for network in excluded_networks):
                continue

            if addr.is_global:
                bad.append(str(addr))

        self.assertEqual(bad, [], f"found global IPv4 literals in source: {bad}")


if __name__ == "__main__":
    unittest.main()
