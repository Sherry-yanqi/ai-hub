"""Outbound sensitive-data guard: block synthetic secrets, keep public research."""

import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
from urllib.request import Request

from guards.outbound_guard import (
    OutboundBlocked,
    guard_outbound,
    scan_outbound_payload,
    write_audit,
)

ROOT = Path(__file__).resolve().parents[1]

# Runtime-only fixtures. The source file must not contain a contiguous secret literal
# that ops/scripts/validate-repository.sh would flag.
SK = "sk-" + "fixturekey01"
GITHUB = "ghp_" + "fixturetoken1234"
GOOGLE = "AIza" + ("A" * 20)
AWS = "AKIA" + "TESTKEY123456789"
BEARER = "Bearer " + "fixture-token-01"
DOTENV = "DASHSCOPE_" + "API_KEY" + "=" + SK
PEM = (
    "-----BEGIN " + "RSA PRIVATE KEY-----\n"
    + "FAKEKEYMATERIALONLY\n"
    + "-----END " + "RSA PRIVATE KEY-----"
)
CARD = "4111 1111 1111 1111"
PHONE = "13900001111"
CN_ID = "11010519491231002X"
PRIVATE_IP = "10.8.0.4"
PUBLIC_IP = "8.8.4.4"
IPV6 = "2606:4700:4700::1111"


def _audit_text(result) -> str:
    stream = io.StringIO()
    write_audit(result.to_audit(), stream)
    return stream.getvalue() + result.safe_message()


class OutboundGuardTests(unittest.TestCase):
    def setUp(self):
        import os
        os.environ["AI_HUB_SKIP_MODEL_GATE"] = "1"
        self.addCleanup(lambda: os.environ.pop("AI_HUB_SKIP_MODEL_GATE", None))

    def assert_blocked(self, payload, category, rule_id=None, *, channel="model_egress"):
        secrets = (SK, GITHUB, GOOGLE, AWS, BEARER, DOTENV, PEM, CARD, PHONE, CN_ID, PRIVATE_IP, PUBLIC_IP, IPV6)
        result = scan_outbound_payload(payload, channel=channel)
        self.assertFalse(result.allowed)
        self.assertEqual(result.action, "block")
        categories = {hit.category for hit in result.hits}
        self.assertIn(category, categories)
        if rule_id is not None:
            self.assertIn(rule_id, {hit.rule_id for hit in result.hits})
        blob = _audit_text(result)
        for secret in secrets:
            self.assertNotIn(secret, blob)
            self.assertNotIn(secret, result.safe_message())
        sink = []
        with self.assertRaises(OutboundBlocked) as caught:
            guard_outbound(payload, channel=channel, audit_sink=sink)
        self.assertEqual(caught.exception.safe_message, result.safe_message())
        self.assertEqual(sink[0]["action"], "block")
        for secret in secrets:
            self.assertNotIn(secret, json.dumps(sink, ensure_ascii=False))
            self.assertNotIn(secret, str(caught.exception))
        return result

    def test_credentials_are_blocked_and_audits_omit_plaintext(self):
        samples = (
            (f"摘录里出现 {SK}", "token_sk"),
            (f"头里有 {GITHUB}", "token_github"),
            (f"谷歌 {GOOGLE}", "token_google"),
            (f"云 {AWS}", "token_aws"),
            (f"授权 {BEARER}", "token_bearer"),
            (DOTENV + "\n", "dotenv_secret"),
            (PEM, "private_key"),
            ("api_key=" + "localpacktest", "assigned_secret"),
            ("https://user:secret-value@example.com/post", "url_userinfo"),
            ("https://example.com/post?token=abc123", "url_query"),
        )
        for text, rule_id in samples:
            with self.subTest(rule_id=rule_id):
                self.assert_blocked(text, "credential", rule_id)

    def test_infrastructure_and_privacy_patterns_are_blocked(self):
        samples = (
            (f"服务器 {PRIVATE_IP}", "infrastructure", "ipv4_private"),
            (f"公网 {PUBLIC_IP}", "infrastructure", "ipv4_public"),
            (f"地址 {IPV6}", "infrastructure", "ipv6"),
            ("ssh ops@" + PRIVATE_IP, "infrastructure", "ssh_target"),
            ("git@git.internal.example:secret/repo.git", "infrastructure", "ssh_target"),
            ("配置在 /workspace/secrets/api.env", "infrastructure", "sensitive_path"),
            ("笔记在 /workspace/life-private/notes.md", "infrastructure", "sensitive_path"),
            (
                "Traceback (most recent call last):\n  File \"/home/person/app.py\", line 3, in <module>\n    boom",
                "infrastructure",
                "raw_stack",
            ),
            ("debug snapshot of locals", "infrastructure", "debug_snapshot"),
            (f"手机 {PHONE}", "personal_privacy", "cn_mobile"),
            (f"证件 {CN_ID}", "personal_privacy", "cn_id"),
            (f"卡号 {CARD}", "personal_privacy", "bank_card"),
            ("银行卡号：8899", "personal_privacy", "sensitive_field"),
            ("伴侣档案：/tmp/demo", "personal_privacy", "partner_field"),
            ("人保寿险内部干部任免说明", "employer_internal", "employer_picc_internal"),
            ("请查组织人事档案", "employer_internal", "employer_org"),
            ("内网资料不要外发", "employer_internal", "employer_intranet"),
        )
        for text, category, rule_id in samples:
            with self.subTest(rule_id=rule_id):
                self.assert_blocked(text, category, rule_id)

    def test_public_research_links_tickers_dates_and_versions_pass(self):
        text = "\n".join((
            "2026-12-02 公开投研：贵州茅台 600519.SH、平安银行 000001.SZ、腾讯 00700.HK。",
            "版本 v4.8.1，依赖 requests==1.2.3.4，日期 20261202。",
            "回环 127.0.0.1 与 0.0.0.0 是绑定地址，不是服务器清单。",
            "文档地址 2001:db8::1 与 ::1。",
            "仓库 git@github.com:example/research.git",
            "https://arxiv.org/abs/2401.00001",
            "https://github.com/Sherry-yanqi/ai-hub",
            "https://generativelanguage.googleapis.com/v1beta/models/gemini-2.5-flash:generateContent",
            "https://dashscope.aliyuncs.com/compatible-mode/v1/chat/completions",
            "https://api.deepseek.com/chat/completions",
            "讨论银行卡渗透率、保单结构和人保寿险 601319.SH 的公开年报，不附号码。",
            "Python 3.11。Traceback 这个词本身不是堆栈。",
        ))
        result = scan_outbound_payload(text, channel="model_egress")
        self.assertTrue(result.allowed, result.safe_message())
        self.assertIs(guard_outbound(text, channel="model_egress"), text)

    def test_policy_documents_are_not_blocked_on_model_egress(self):
        for relative in ("AGENTS.md", "skills/muse-last30days-research/SKILL.md"):
            text = (ROOT / relative).read_text(encoding="utf-8")
            with self.subTest(relative=relative):
                result = scan_outbound_payload(text, channel="model_egress")
                self.assertTrue(result.allowed, result.safe_message())

    def test_muse_handoff_still_blocks_topic_keywords_without_echo(self):
        result = self.assert_blocked("不要写入银行卡信息", "personal_privacy", "muse_bank_card", channel="muse_handoff")
        self.assertNotIn("银行卡", result.safe_message())
        internal = scan_outbound_payload("这是公司内部纪要", channel="muse_handoff")
        self.assertFalse(internal.allowed)
        self.assertTrue(scan_outbound_payload("不要写入银行卡信息", channel="model_egress").allowed)

    def test_readonly_summary_allows_closed_shape_and_still_scans_poison(self):
        summary = {
            "module_code": "ai-hub",
            "collected_at": "2026-12-02T08:00:00+00:00",
            "freshness": "fresh",
            "consistency": "unknown",
            "reason_code": "running_version_unverified",
            "stale_count": 0,
            "unresolved_count": 1,
            "disk_used_pct": 12.5,
            "mem_avail_mib": 512,
        }
        allowed = scan_outbound_payload(summary, channel="readonly_summary")
        self.assertTrue(allowed.allowed)
        self.assertEqual(allowed.bypass, "readonly_summary")
        inbox = {"count": 2, "newest_at": "2026-12-02T08:00:00+00:00", "oldest_at": None}
        self.assertTrue(scan_outbound_payload(inbox, channel="readonly_summary").allowed)
        poisoned = dict(summary, reason_code="running_version_unverified", note=SK)
        blocked = scan_outbound_payload(poisoned, channel="readonly_summary")
        self.assertFalse(blocked.allowed)
        self.assertNotIn(SK, blocked.safe_message())

    def test_allow_patterns_do_not_suppress_credentials(self):
        version_like = "build " + PUBLIC_IP
        self.assertFalse(scan_outbound_payload(version_like).allowed)
        allowed = scan_outbound_payload(version_like, allow_patterns=[r"8\.8\.4\.4"])
        self.assertTrue(allowed.allowed)
        mixed = version_like + " " + SK
        blocked = scan_outbound_payload(mixed, allow_patterns=[r"8\.8\.4\.4"])
        self.assertFalse(blocked.allowed)
        self.assertIn("token_sk", {hit.rule_id for hit in blocked.hits})
        self.assertNotIn(SK, blocked.safe_message())

    def test_secret_dict_key_is_not_copied_into_the_audit_field(self):
        payload = {SK: "公开说明", "note": "ok"}
        result = self.assert_blocked(payload, "credential", "token_sk")
        self.assertTrue(all(SK not in hit.field for hit in result.hits))

    def test_non_luhn_long_number_is_not_a_card_until_labeled(self):
        digits = "1234567890123456"
        self.assertTrue(scan_outbound_payload(f"序号 {digits}", channel="archive_export").allowed)
        self.assert_blocked(f"银行卡号：{digits}", "personal_privacy", "sensitive_field")

    def test_safe_public_url_path_ids_are_not_treated_as_cards(self):
        # 19 位 Luhn 合法合成号，仅作热榜路径 ID 夹具，不是真实卡号或证件号。
        luhn_19_a = "1800000000000000002"
        luhn_19_b = "1900000000000000000"
        toutiao_url = f"https://www.toutiao.com/trending/{luhn_19_a}/"
        zhihu_url = f"https://www.zhihu.com/question/{luhn_19_b}"
        for channel in ("model_egress", "muse_handoff"):
            with self.subTest(channel=channel):
                for url in (toutiao_url, zhihu_url):
                    result = scan_outbound_payload(url, channel=channel)
                    self.assertTrue(result.allowed, result.safe_message())
                    self.assertNotIn(luhn_19_a, result.safe_message())
                    self.assertNotIn(luhn_19_b, result.safe_message())

    def test_free_text_still_blocks_card_phone_and_cn_id(self):
        samples = (
            (f"正文 {CARD}", "bank_card"),
            (f"正文 {PHONE}", "cn_mobile"),
            (f"正文 {CN_ID}", "cn_id"),
        )
        for text, rule in samples:
            with self.subTest(rule=rule):
                result = self.assert_blocked(text, "personal_privacy", rule, channel="model_egress")
                self.assertNotIn(CARD, result.safe_message())
                self.assertNotIn(PHONE, result.safe_message())
                self.assertNotIn(CN_ID, result.safe_message())

    def test_query_digits_are_not_suppressed_as_path_ids(self):
        # query 中的公开 Luhn 测试卡号不得被 path 抑制。
        url = "https://www.example.com/n?ref=4111111111111111"
        result = self.assert_blocked(url, "personal_privacy", "bank_card", channel="model_egress")
        self.assertNotIn("4111111111111111", result.safe_message())
        self.assertNotIn(CARD, result.safe_message())

    def test_model_call_does_not_leave_the_process_when_blocked(self):
        from scripts import qwen_curate

        with patch.object(qwen_curate, "urlopen") as http:
            with self.assertRaises(OutboundBlocked):
                qwen_curate.call_llm_json(
                    [{"role": "user", "content": "摘录 " + SK}],
                    "synthetic-key",
                    "https://dashscope.aliyuncs.com/compatible-mode/v1",
                    "qwen-plus",
                )
            http.assert_not_called()

        class _Response:
            def __enter__(self):
                return self

            def __exit__(self, *_args):
                return False

            def read(self, size):
                return json.dumps({"choices": [{"message": {"content": "{\"ok\": true}"}}]}).encode()[:size]

        with patch.object(qwen_curate, "urlopen", return_value=_Response()) as http:
            body = qwen_curate.call_llm_json(
                [{"role": "user", "content": "公开候选 https://github.com/example/radar v4.8.1"}],
                "synthetic-key",
                "https://dashscope.aliyuncs.com/compatible-mode/v1",
                "qwen-plus",
            )
        self.assertEqual(body, {"ok": True})
        request = http.call_args.args[0]
        self.assertIsInstance(request, Request)
        self.assertNotIn(SK, request.data.decode())

    def test_archive_write_and_provider_call_stop_before_side_effects(self):
        from scripts import ai_radar
        import importlib.util

        directory = Path(self.enterContext(tempfile.TemporaryDirectory()))
        blocked_path = directory / "blocked.json"
        with self.assertRaises(OutboundBlocked):
            ai_radar.write_archive(blocked_path, ["ai"], ["github"], [{
                "title": "leak", "url": "https://example.com/a", "summary": SK,
            }])
        self.assertFalse(blocked_path.exists())
        clean_path = directory / "clean.json"
        ai_radar.write_archive(clean_path, ["ai"], ["github"], [{
            "title": "radar", "url": "https://github.com/example/radar", "summary": "公开摘要 600519.SH",
        }])
        self.assertTrue(clean_path.is_file())
        self.assertNotIn(SK, clean_path.read_text(encoding="utf-8"))

        spec = importlib.util.spec_from_file_location("pr_review_guard", ROOT / ".github/scripts/pr_review.py")
        pr_review = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(pr_review)
        with patch.object(pr_review.urllib.request, "urlopen") as http:
            with self.assertRaises(OutboundBlocked):
                pr_review.call_provider("qwen", "mock-key", "rules", {"title": "t", "body": "b"}, "diff " + SK)
            http.assert_not_called()

        audit_spec = importlib.util.spec_from_file_location(
            "gemini_guard", ROOT / "ops/scripts/gemini_repo_audit.py"
        )
        audit = importlib.util.module_from_spec(audit_spec)
        audit_spec.loader.exec_module(audit)
        with patch.object(audit, "build_opener") as opener:
            with self.assertRaises(OutboundBlocked):
                audit.request_audit("context " + PEM, "synthetic-key", "gemini-2.5-flash")
            opener.assert_not_called()


if __name__ == "__main__":
    unittest.main()
