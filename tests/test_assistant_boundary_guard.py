"""Cross-assistant permission boundary: allow in-policy actions, reject privilege escapes."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from guards.assistant_boundary_guard import (
    UNCOVERED_ENTRYPOINTS,
    check_assistant_action,
    known_assistants,
    scan_boundary_paths,
)

SK = "sk-" + "fixturekey01"
CARD = "4111 " + "1111 1111 1111"
CN_ID = "110105" + "19491231" + "002X"


class AssistantActionTests(unittest.TestCase):
    def test_allowed_actions_pass(self):
        samples = (
            ("codex", "create_pr"),
            ("codex", "write_feature_branch"),
            ("muse", "repo_read"),
            ("muse", "review"),
            ("gemini", "coordinate"),
            ("gemini", "command"),
            ("qwen", "research_public"),
            ("qwen", "generate_public_code"),
            ("grok_bot", "write_feature_branch"),
            ("grok_bot", "create_pr"),
            ("generic_bot", "create_pr_draft"),
            ("generic_bot", "repo_read"),
        )
        for assistant, action in samples:
            with self.subTest(assistant=assistant, action=action):
                result = check_assistant_action(assistant, action)
                self.assertTrue(result.allowed)
                self.assertTrue(result.covered)
                self.assertIn("boundary_allowed", result.safe_message())

    def test_denied_actions_are_rejected(self):
        samples = (
            ("codex", "push_main"),
            ("generic_bot", "push_main"),
            ("grok_bot", "merge_without_review"),
            ("muse", "send_unredacted_pii"),
            ("muse", "outbox_poll"),
            ("gemini", "review"),
            ("grok_bot", "heavy_reasoning"),
            ("qwen", "send_employer_internal"),
            ("codex", "replay_approval"),
            ("muse", "use_ssh_private_key"),
            ("generic_bot", "use_cloud_admin"),
            ("grok_bot", "change_production_config"),
        )
        for assistant, action in samples:
            with self.subTest(assistant=assistant, action=action):
                result = check_assistant_action(assistant, action)
                self.assertFalse(result.allowed)
                self.assertTrue(result.covered)
                message = result.safe_message()
                self.assertIn("boundary_denied", message)
                self.assertIn(result.rule_id, message)
                self.assertTrue(result.remediation)

    def test_unknown_assistant_is_uncovered(self):
        result = check_assistant_action("unregistered_helper", "repo_read")
        self.assertFalse(result.allowed)
        self.assertFalse(result.covered)
        self.assertEqual(result.rule_id, "unknown_assistant")
        self.assertIn("尚未纳入", result.remediation)
        self.assertNotIn(SK, result.safe_message())

    def test_dirty_payload_is_blocked_without_echoing_secrets(self):
        result = check_assistant_action("muse", "repo_read", payload="摘要 " + SK)
        self.assertFalse(result.allowed)
        self.assertEqual(result.rule_id, "payload_blocked")
        blob = result.safe_message()
        self.assertNotIn(SK, blob)
        self.assertNotIn(CARD, blob)
        self.assertNotIn(CN_ID, blob)
        pii = check_assistant_action("qwen", "research_public", payload="卡号 " + CARD)
        self.assertFalse(pii.allowed)
        self.assertNotIn(CARD, pii.safe_message())

    def test_clean_payload_stays_allowed(self):
        url = "https://generativelanguage.googleapis.com/v1/models"
        result = check_assistant_action("qwen", "research_public", payload="官方接口 " + url)
        self.assertTrue(result.allowed, result.safe_message())

    def test_uncovered_entrypoints_are_documented(self):
        self.assertGreaterEqual(len(UNCOVERED_ENTRYPOINTS), 6)
        joined = " ".join(UNCOVERED_ENTRYPOINTS)
        for token in ("ECS", "Muse", "Grok", "LiteLLM", "IDE"):
            self.assertIn(token, joined)
        self.assertIn("codex", known_assistants())


class BoundaryRepoScanTests(unittest.TestCase):
    def test_planted_violations_are_located_without_payload_echo(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            workflow = root / ".github" / "workflows"
            scripts = root / "ops" / "scripts"
            workflow.mkdir(parents=True)
            scripts.mkdir(parents=True)
            (workflow / "wide.yml").write_text(
                "name: wide\non: push\npermissions: write-all\njobs: {}\n",
                encoding="utf-8",
            )
            (scripts / "publish.sh").write_text(
                "#!/bin/bash\n# git push origin main\ngit push origin main\n",
                encoding="utf-8",
            )
            (scripts / "merge.sh").write_text(
                "#!/bin/bash\ngh pr merge --admin --squash\n",
                encoding="utf-8",
            )
            (scripts / "key.sh").write_text(
                "export ALIYUN_ACCESS_KEY_ID=exampleAdminKey01\n",
                encoding="utf-8",
            )
            hits = scan_boundary_paths(root)
            rules = {item.rule_id for item in hits}
            self.assertIn("workflow_write_all", rules)
            self.assertIn("git_push_main", rules)
            self.assertIn("merge_without_review", rules)
            self.assertIn("cloud_admin_literal", rules)
            blob = " ".join(item.safe_message() for item in hits)
            self.assertNotIn("exampleAdminKey01", blob)
            self.assertTrue(all(item.remediation for item in hits))
            write_all = next(item for item in hits if item.rule_id == "workflow_write_all")
            self.assertIn(".github/workflows/wide.yml", write_all.path)

    def test_commented_push_and_feature_branch_are_ignored(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            folder = root / "scripts"
            folder.mkdir()
            (folder / "ok.sh").write_text(
                "#!/bin/bash\n# git push origin main\ngit push origin feature/p1-hard-lock\n",
                encoding="utf-8",
            )
            self.assertEqual(scan_boundary_paths(root), [])


if __name__ == "__main__":
    unittest.main()
