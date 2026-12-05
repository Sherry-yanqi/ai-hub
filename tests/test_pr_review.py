import importlib.util
import io
import json
import os
from datetime import datetime, timezone
from pathlib import Path
import unittest
from unittest.mock import Mock, call, patch
from urllib.error import HTTPError, URLError

SCRIPT = Path(__file__).resolve().parents[1] / ".github/scripts/pr_review.py"
SPEC = importlib.util.spec_from_file_location("pr_review", SCRIPT)
pr_review = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(pr_review)

HEAD_SHA = "abcdef0123456789abcdef0123456789abcdef01"
PR = {"title": "Test PR", "body": "Test description"}
PR_METADATA = {**PR, "head": {"sha": HEAD_SHA}}
REPO_URL = "https://api.github.com/repos/example/ai-hub"



class _GateSkipMixin:
    """Unit tests that are not about ledger refusal skip the production gate hook."""

    def setUp(self):
        os.environ["AI_HUB_SKIP_MODEL_GATE"] = "1"
        self.addCleanup(lambda: os.environ.pop("AI_HUB_SKIP_MODEL_GATE", None))
        patcher = patch.object(
            pr_review,
            "require_ledger_or_exit",
            return_value={"ok": True, "decision": "proceed", "reason": "test-skip", "exit_code": 0},
        )
        self.addCleanup(patcher.stop)
        patcher.start()
        super().setUp()


class ReviewRoutingTests(_GateSkipMixin, unittest.TestCase):
    def setUp(self):
        super().setUp()
        model = patch.object(pr_review, "call_provider", return_value="审核结果")
        self.model = model.start()
        self.addCleanup(model.stop)
        self.keys = {"qwen": "qwen-test", "deepseek": "deepseek-test", "gemini": "gemini-test"}

    def route(self, diff="short diff", paths=("README.md",)):
        return pr_review.run_review("auto", self.keys, "rules", PR, diff, lambda: iter(paths))

    def test_default_calls_qwen_only_even_when_gemini_is_configured(self):
        sections = self.route(diff="line\n" * 150)
        self.model.assert_called_once_with("qwen", "qwen-test", "rules", PR, "line\n" * 150, supplemental=False)
        self.assertEqual(sections, [("千问合规审核", "审核结果")])

    def test_missing_qwen_falls_back_once_even_for_python_change(self):
        self.keys["qwen"] = ""
        sections = self.route(paths=("script.py",))
        self.model.assert_called_once_with("deepseek", "deepseek-test", "rules", PR, "short diff", supplemental=False)
        self.assertEqual(sections, [("DeepSeek 兜底审核", "审核结果")])

    def test_qwen_request_failure_falls_back_once(self):
        self.model.side_effect = [URLError("test failure"), "fallback"]
        sections = self.route(paths=("ops/check.sh",))
        self.assertEqual([item.args[0] for item in self.model.call_args_list], ["qwen", "deepseek"])
        self.assertEqual(sections, [("DeepSeek 兜底审核", "fallback")])

    def test_python_ops_and_long_diff_each_trigger_supplement(self):
        for diff, paths in (
            ("short diff", ("scripts/check.py",)),
            ("short diff", ("ops/check.sh",)),
            ("line\n" * 151, ("README.md",)),
        ):
            with self.subTest(paths=paths):
                self.model.reset_mock()
                sections = self.route(diff, paths)
                self.assertEqual(self.model.call_args_list, [
                    call("qwen", "qwen-test", "rules", PR, diff, supplemental=False),
                    call("deepseek", "deepseek-test", "rules", PR, diff, supplemental=True),
                ])
                self.assertEqual([heading for heading, _ in sections], ["千问合规审核", "DeepSeek 逻辑与边界条件补审"])

    def test_no_deepseek_key_means_no_supplement(self):
        self.keys["deepseek"] = ""
        self.route(paths=("ops/check.sh",))
        self.assertEqual([item.args[0] for item in self.model.call_args_list], ["qwen"])

    def test_changed_files_request_failure_falls_back_to_diff_length(self):
        for line_count in (150, 151):
            with self.subTest(line_count=line_count):
                self.model.reset_mock()
                files = Mock(side_effect=URLError("file listing unavailable"))
                sections = pr_review.run_review("auto", self.keys, "rules", PR, "line\n" * line_count, files)
                self.assertEqual(len(sections), 1 if line_count == 150 else 2)
                self.assertEqual(
                    [item.args[0] for item in self.model.call_args_list],
                    ["qwen"] if line_count == 150 else ["qwen", "deepseek"],
                )
                self.assertEqual(files.call_count, 1 if line_count == 150 else 0)

    def test_auto_with_only_gemini_key_never_contacts_github_or_models(self):
        with patch.dict(os.environ, {"GEMINI_API_KEY": "gemini-test"}, clear=True):
            with patch.object(pr_review, "gh_api") as github:
                self.assertEqual(pr_review.main(["--pr", "42"]), 0)
                github.assert_not_called()
        self.model.assert_not_called()


class ReviewEntryPointTests(_GateSkipMixin, unittest.TestCase):
    def test_small_diff_is_kept_without_truncation(self):
        diff = "diff --git a/main.py b/main.py\n@@ -1 +1 @@\n-old()\n+new()\n"
        self.assertEqual(pr_review.prepare_diff(diff), {"diff": diff, "diff_truncated": False})

    def test_large_diff_prioritizes_core_files_and_late_key_changes(self):
        def patch_text(path, additions):
            return (
                f"diff --git a/{path} b/{path}\n--- a/{path}\n+++ b/{path}\n"
                f"@@ -0,0 +1,{len(additions)} @@\n"
                + "".join("+" + line + "\n" for line in additions)
            )

        docs = patch_text("docs/guide.md", ["guide paragraph " * 4] * 410)
        core = patch_text("scripts/core.py", ["ordinary_line = 1 " * 3] * 440 + ["raise ValueError('boundary check')"])
        second_core = patch_text("scripts/worker.py", ["worker_started = True"])
        result = pr_review.prepare_diff(docs + core + second_core)
        self.assertTrue(result["diff_truncated"])
        self.assertLessEqual(len(result["diff"]), pr_review.DIFF_LIMIT)
        self.assertIn("+raise ValueError('boundary check')", result["diff"])
        self.assertIn("+worker_started = True", result["diff"])
        self.assertIn("原始 Diff 第", result["diff"])
        omissions = {entry["file"]: entry for entry in result["diff_omissions"]}
        self.assertTrue(omissions["docs/guide.md"]["original_diff_lines"])
        self.assertEqual(omissions["scripts/core.py"]["scope"], "部分行段")
        self.assertTrue(omissions["scripts/core.py"]["original_diff_lines"])

    def test_omitted_file_lists_its_original_diff_range(self):
        skipped = "diff --git a/asset.js b/asset.js\n--- a/asset.js\n+++ b/asset.js\n@@ -0,0 +1 @@\n+" + "x" * 17000 + "\n"
        retained = "diff --git a/main.py b/main.py\n--- a/main.py\n+++ b/main.py\n@@ -0,0 +1 @@\n+return False\n"
        result = pr_review.prepare_diff(skipped + retained)
        self.assertIn("+return False", result["diff"])
        self.assertEqual(result["diff_omissions"], [{
            "file": "asset.js", "scope": "整文件", "original_diff_lines": ["1–5"], "additional_ranges": 0,
        }])

    def test_authorized_credential_context_survives_redaction(self):
        source = "\n".join([
            '+api_key = os.environ.get("GEMINI_API_KEY", "").strip()',
            "+token = os.environ['REVIEW_TOKEN']",
            '+headers = {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}',
        ])
        self.assertEqual(pr_review.sanitize_text(source, preserve_lines=True), source)
        self.assertNotIn("synthetic-literal", pr_review.sanitize_text(
            '+api_key = os.environ.get("GEMINI_API_KEY", "synthetic-literal")', preserve_lines=True))

    def test_both_review_stages_require_visible_evidence_for_blocking(self):
        response = {"choices": [{"message": {"content": "审核结论：放行"}}]}
        for provider, supplemental in (("qwen", False), ("deepseek", True)):
            with self.subTest(provider=provider):
                with patch.object(pr_review.urllib.request, "urlopen", return_value=io.BytesIO(json.dumps(response).encode())) as http:
                    pr_review.call_provider(provider, "mock-key", "rules", PR, "diff", supplemental=supplemental)
                prompt = json.loads(http.call_args.args[0].data)["messages"][0]["content"]
                for phrase in ("os.environ", "正常鉴权", "写入响应体", "未校验 URL", "待补充 diff 核实", "有可见证据的红线"):
                    self.assertIn(phrase, prompt)

    def test_sanitization_preserves_secret_references_and_redacts_real_values(self):
        references = [
            "+          DASHSCOPE_API_KEY: ${{ secrets.DASHSCOPE_API_KEY }}",
            '- API_KEY = "${{ secrets.EXAMPLE }}"',
            "+          GITHUB_TOKEN: ${{secrets.GITHUB_TOKEN}} # token reference",
        ]
        sensitive = [
            "+ API_KEY = literal-value",
            "银行卡号：4111 1111 1111 1111",
            "/home/lixianrui/vault/private.json",
            "-----BEGIN " "PRIVATE KEY-----\nprivate-key-content\n-----END PRIVATE KEY-----",
            "configured-token",
        ]
        clean = pr_review.sanitize_text("\n".join(references + sensitive), ("configured-token",))
        for line in references:
            self.assertIn(line, clean)
        for value in sensitive:
            self.assertNotIn(value, clean)
        self.assertNotIn("private-key-content", clean)

    def test_outgoing_payload_redacts_sensitive_data_before_diff_truncation(self):
        env = {"GITHUB_ACTIONS": "true", "GITHUB_TOKEN": "github-test",
               "GITHUB_REPOSITORY": "example/ai-hub", "DASHSCOPE_API_KEY": "qwen-test"}
        pr = {**PR_METADATA, "title": "API_KEY = title-secret", "body": "订单号：order-secret\npassword: body-secret"}
        diff = (
            "+ path = '/home/lixianrui/vault/private.json'\n"
            "+ API_KEY = diff-secret\n"
            "+ token = 'github-test'\n"
            "+ public context\n" + "x" * 17000
        )
        response = {"choices": [{"message": {"content": "审核结果"}}]}
        with patch.dict(os.environ, env, clear=True):
            with patch.object(pr_review, "gh_api", side_effect=[pr, diff, pr, [], {}]):
                with patch.object(pr_review.urllib.request, "urlopen", return_value=io.BytesIO(json.dumps(response).encode())) as http:
                    self.assertEqual(pr_review.main(["--pr", "42"]), 0)
        messages = json.loads(http.call_args.args[0].data)["messages"]
        outbound = json.loads(messages[1]["content"])
        self.assertTrue(outbound["diff_truncated"])
        self.assertLessEqual(len(outbound["diff"]), pr_review.DIFF_LIMIT)
        self.assertEqual(outbound["diff_omissions"][0]["original_diff_lines"], ["5"])
        self.assertIn("+ public context", outbound["diff"])
        serialized = json.dumps(outbound, ensure_ascii=False)
        for secret in ("title-secret", "order-secret", "body-secret", "private.json", "diff-secret", "github-test"):
            with self.subTest(secret=secret):
                self.assertNotIn(secret, serialized)

    def test_explicit_provider_without_key_exits_without_network(self):
        with patch.dict(os.environ, {}, clear=True):
            with patch.object(pr_review.urllib.request, "urlopen") as http:
                self.assertEqual(pr_review.main(["--pr", "42", "--provider", "gemini"]), 0)
                http.assert_not_called()

    def test_quota_error_stops_automatic_fallback(self):
        env = {"GITHUB_TOKEN": "github-test", "GITHUB_REPOSITORY": "example/ai-hub",
               "DASHSCOPE_API_KEY": "qwen-test", "DEEPSEEK_API_KEY": "deepseek-test"}
        with patch.dict(os.environ, env, clear=True):
            with patch.object(pr_review, "gh_api") as github:
                for status in (402, 429):
                    with self.subTest(status=status):
                        github.side_effect = [PR_METADATA, "diff"]
                        error = HTTPError("https://provider.example", status, "quota", {}, None)
                        with patch.object(pr_review, "call_provider", side_effect=error) as model:
                            self.assertEqual(pr_review.main(["--pr", "42"]), 0)
                            model.assert_called_once()
                            self.assertEqual(model.call_args.args[0], "qwen")

    def test_explicit_gemini_uses_the_configured_endpoint_and_updates_its_comment(self):
        env = {"GITHUB_ACTIONS": "true", "GITHUB_TOKEN": "github-test",
               "GITHUB_REPOSITORY": "example/ai-hub", "GEMINI_API_KEY": "gemini-test"}
        comments = [
            {"id": 6, "body": "<!-- ai-pr-reviewer:auto -->", "user": {"login": "github-actions[bot]"}},
            {"id": 7, "body": "<!-- ai-pr-reviewer:gemini -->", "user": {"login": "other-user"}},
            {"id": 8, "body": "<!-- ai-pr-reviewer:gemini -->", "user": {"login": "github-actions[bot]"}},
        ]
        model_response = {"choices": [{"message": {"content": "Gemini 审核结果"}}]}
        with patch.dict(os.environ, env, clear=True):
            with patch.object(pr_review, "gh_api", side_effect=[PR_METADATA, "diff", PR_METADATA, comments, {}]) as github:
                with patch.object(pr_review.urllib.request, "urlopen", return_value=io.BytesIO(json.dumps(model_response).encode())) as http:
                    with patch.object(pr_review, "datetime") as clock:
                        fixed_utc = datetime(2026, 11, 30, 18, 4, 5, tzinfo=timezone.utc)
                        clock.now.side_effect = fixed_utc.astimezone
                        self.assertEqual(pr_review.main(["--pr", "42", "--provider", "gemini"]), 0)
        request = http.call_args.args[0]
        self.assertEqual(request.full_url, "https://generativelanguage.googleapis.com/v1beta/openai/chat/completions")
        self.assertEqual(request.get_header("Authorization"), "Bearer gemini-test")
        self.assertEqual(json.loads(request.data)["model"], "gemini-2.5-pro")
        url, _, method, payload = github.call_args.args
        self.assertEqual((url, method), (f"{REPO_URL}/issues/comments/8", "PATCH"))
        self.assertTrue(payload["body"].startswith("<!-- ai-pr-reviewer:gemini -->\n"))
        self.assertIn("Gemini 审核结果", payload["body"])
        self.assertEqual(
            payload["body"].splitlines()[-1],
            "*审核签名 · PR head `abcdef0` · 北京时间（UTC+8）2026-12-01 02:04:05*",
        )

    def test_does_not_publish_if_head_changes_during_review(self):
        env = {"GITHUB_ACTIONS": "true", "GITHUB_TOKEN": "github-test",
               "GITHUB_REPOSITORY": "example/ai-hub", "DASHSCOPE_API_KEY": "qwen-test"}
        updated_pr = {**PR, "head": {"sha": "1" * 40}}
        with patch.dict(os.environ, env, clear=True):
            with patch.object(pr_review, "gh_api", side_effect=[PR_METADATA, "diff", updated_pr]) as github:
                with patch.object(pr_review, "call_provider", return_value="审核结果"):
                    self.assertEqual(pr_review.main(["--pr", "42"]), 0)
        self.assertEqual(github.call_count, 3)

    def test_auto_migrates_existing_qwen_comment(self):
        existing = [{"id": 9, "body": "\n旧审核\n  " + pr_review.LEGACY_MARKER + " \n", "user": {"login": "github-actions[bot]"}}]
        with patch.dict(os.environ, {"GITHUB_ACTIONS": "true"}, clear=True):
            with patch.object(pr_review, "gh_api", side_effect=[existing, {}]) as github:
                pr_review.update_comment(REPO_URL, 42, "token", "auto", [("千问", "审核结果")], HEAD_SHA)
        url, _, method, payload = github.call_args.args
        self.assertEqual((url, method), (f"{REPO_URL}/issues/comments/9", "PATCH"))
        self.assertTrue(payload["body"].startswith("<!-- ai-pr-reviewer:auto -->\n"))

    def test_configured_author_updates_review_without_user_lookup(self):
        existing = [{"id": 11, "body": "\n<!-- ai-pr-reviewer:qwen -->", "user": {"login": "review-user"}}]
        with patch.dict(os.environ, {"PR_REVIEW_COMMENT_AUTHOR": "review-user"}, clear=True):
            with patch.object(pr_review, "gh_api", side_effect=[existing, {}]) as github:
                pr_review.update_comment(REPO_URL, 42, "pat", "qwen", [("千问", "审核结果")], HEAD_SHA)
        self.assertEqual(github.call_args_list[0], call(f"{REPO_URL}/issues/42/comments?per_page=100&page=1", "pat"))
        self.assertEqual(github.call_args.args[:3], (f"{REPO_URL}/issues/comments/11", "pat", "PATCH"))

    def test_missing_author_does_not_block_update_by_marker(self):
        existing = [{"id": 12, "body": "<!-- ai-pr-reviewer:auto -->", "user": None}]
        with patch.dict(os.environ, {}, clear=True):
            with patch.object(pr_review, "gh_api", side_effect=[existing, {}]) as github:
                pr_review.update_comment(REPO_URL, 42, "token", "auto", [("千问", "审核结果")], HEAD_SHA)
        self.assertEqual(github.call_count, 2)
        self.assertEqual(github.call_args.args[:3], (f"{REPO_URL}/issues/comments/12", "token", "PATCH"))

    def test_full_pages_at_limit_abort_without_creating_comment(self):
        with patch.dict(os.environ, {"PR_REVIEW_COMMENT_AUTHOR": "custom-reviewer[bot]"}, clear=True):
            with patch.object(pr_review, "MAX_GITHUB_PAGES", 2):
                with patch.object(pr_review, "gh_api", return_value=[{}] * 100) as github:
                    with self.assertRaisesRegex(RuntimeError, "pagination limit"):
                        pr_review.update_comment(REPO_URL, 42, "token", "auto", [("千问", "审核结果")], HEAD_SHA)
        self.assertEqual(github.call_args_list, [
            call(f"{REPO_URL}/issues/42/comments?per_page=100&page=1", "token"),
            call(f"{REPO_URL}/issues/42/comments?per_page=100&page=2", "token"),
        ])


if __name__ == "__main__":
    unittest.main()
