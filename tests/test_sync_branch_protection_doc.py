import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import sync_branch_protection_doc as sync

NOW = "2026-12-04 08:30"
LATER = "2026-12-05 08:30"


def ruleset(enforcement="active", checks=("validate",), strict=True, bypass=(), include=("refs/heads/main",),
            with_bypass=True, rid=28545018):
    rules = [{"type": "deletion"}, {"type": "non_fast_forward"}, {"type": "pull_request", "parameters": {}}]
    if checks is not None:
        rules.append({"type": "required_status_checks", "parameters": {
            "strict_required_status_checks_policy": strict,
            "required_status_checks": [{"context": c, "integration_id": 15368} for c in checks]}})
    data = {"id": rid, "name": "Protect main", "target": "branch", "enforcement": enforcement,
            "conditions": {"ref_name": {"include": list(include), "exclude": []}}, "rules": rules}
    if with_bypass:
        data["bypass_actors"] = list(bypass)
    return data


CLASSIC = {"required_status_checks": {"strict": True, "contexts": ["validate"],
                                       "checks": [{"context": "validate", "app_id": 15368}]},
           "enforce_admins": {"enabled": True}, "required_pull_request_reviews": {},
           "allow_deletions": {"enabled": False}, "allow_force_pushes": {"enabled": False}}

DOC = f"intro\n\n### P0\n\n{sync.START}\nold\n{sync.END}\n\ntail\n"


class StateParsingTests(unittest.TestCase):
    def test_active_ruleset_with_validate_is_effective(self):
        state = sync.parse_state({"rulesets": [ruleset()], "classic": None})
        self.assertEqual(state["mechanism"], "ruleset")
        self.assertEqual(state["ruleset_id"], 28545018)
        self.assertEqual(state["enforcement"], "active")
        self.assertEqual(state["checks"], ["validate"])
        self.assertIs(state["strict"], True)
        self.assertEqual(state["bypass"], "bypass_actors: []")
        self.assertTrue(state["pr_required"] and state["no_delete"] and state["no_force_push"])
        self.assertTrue(sync.is_effective(state))

    def test_classic_protection_scenario(self):
        state = sync.parse_state({"rulesets": [], "classic": CLASSIC})
        self.assertEqual(state["mechanism"], "classic")
        self.assertEqual(state["checks"], ["validate"])
        self.assertTrue(sync.is_effective(state))
        self.assertIn("enforce_admins=true", state["bypass"])

    def test_not_enabled_scenario(self):
        state = sync.parse_state({"rulesets": [], "classic": None})
        self.assertEqual(state["mechanism"], "none")
        self.assertFalse(sync.is_effective(state))

    def test_disabled_ruleset_is_not_effective(self):
        state = sync.parse_state({"rulesets": [ruleset(enforcement="disabled")], "classic": None})
        self.assertEqual(state["enforcement"], "disabled")
        self.assertFalse(sync.is_effective(state))

    def test_active_ruleset_without_validate_is_not_effective(self):
        state = sync.parse_state({"rulesets": [ruleset(checks=("lint",))], "classic": None})
        self.assertFalse(sync.is_effective(state))

    def test_ruleset_for_other_branch_is_ignored(self):
        state = sync.parse_state({"rulesets": [ruleset(include=("refs/heads/dev",))], "classic": None})
        self.assertEqual(state["mechanism"], "none")

    def test_bypass_unknown_when_token_cannot_read_it(self):
        state = sync.parse_state({"rulesets": [ruleset(with_bypass=False)], "classic": None})
        self.assertIsNone(state["bypass"])

    def test_bypass_actors_are_counted(self):
        state = sync.parse_state({"rulesets": [ruleset(bypass=[{"actor_id": 1}])], "classic": None})
        self.assertEqual(state["bypass"], "bypass_actors: 1 个")

    def test_ruleset_wins_over_classic(self):
        state = sync.parse_state({"rulesets": [ruleset()], "classic": CLASSIC})
        self.assertEqual(state["mechanism"], "ruleset")


class DocSyncTests(unittest.TestCase):
    def synced(self, data, text=DOC, now=NOW):
        return sync.sync_text(text, sync.parse_state(data), now)

    def test_renders_completed_status_and_facts(self):
        text, changed = self.synced({"rulesets": [ruleset()], "classic": None})
        self.assertTrue(changed)
        for expected in ("状态：已完成", "#28545018", "`active`", "`validate`（strict=true）",
                         "bypass_actors: []", NOW, "intro", "tail"):
            self.assertIn(expected, text)

    def test_renders_not_effective_status(self):
        text, _ = self.synced({"rulesets": [], "classic": None})
        self.assertIn("状态：未生效", text)
        self.assertNotIn("状态：已完成", text)

    def test_idempotent_and_timestamp_alone_is_not_drift(self):
        data = {"rulesets": [ruleset()], "classic": None}
        first, _ = self.synced(data)
        second, changed = self.synced(data, first)
        self.assertFalse(changed)
        self.assertEqual(first, second)
        third, changed = self.synced(data, first, now=LATER)
        self.assertFalse(changed)
        self.assertIn(NOW, third)
        self.assertNotIn(LATER, third)

    def test_unreadable_bypass_keeps_previous_admin_record(self):
        full, _ = self.synced({"rulesets": [ruleset()], "classic": None})
        limited, changed = self.synced({"rulesets": [ruleset(with_bypass=False)], "classic": None}, full)
        self.assertFalse(changed)
        self.assertIn("bypass_actors: []", limited)

    def test_unreadable_bypass_without_history_says_unknown(self):
        text, _ = self.synced({"rulesets": [ruleset(with_bypass=False)], "classic": None})
        self.assertIn("未读取", text)

    def test_live_change_marks_drift(self):
        done, _ = self.synced({"rulesets": [ruleset()], "classic": None})
        _, changed = self.synced({"rulesets": [ruleset(enforcement="disabled")], "classic": None}, done)
        self.assertTrue(changed)

    def test_missing_or_duplicate_markers_raise(self):
        state = sync.parse_state({"rulesets": [ruleset()], "classic": None})
        for bad in ("no markers", f"{sync.START}\nonly start", f"{sync.END}\n{sync.START}\n",
                    DOC + f"\n{sync.START}\n{sync.END}\n"):
            with self.assertRaises(sync.SyncError):
                sync.sync_text(bad, state, NOW)


class CliTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)
        self.doc = self.dir / "plan.md"
        self.doc.write_text(DOC, encoding="utf-8")
        self.fixture = self.dir / "live.json"

    def put(self, data):
        self.fixture.write_text(json.dumps(data), encoding="utf-8")

    def run_cli(self, mode, *extra):
        return sync.main([mode, "--doc", str(self.doc), "--input", str(self.fixture), "--now", NOW, *extra])

    def test_check_detects_drift_then_write_fixes_then_check_passes(self):
        self.put({"rulesets": [ruleset()], "classic": None})
        self.assertEqual(self.run_cli("--check"), 1)
        self.assertEqual(self.doc.read_text(encoding="utf-8"), DOC, "--check must not modify the doc")
        self.assertEqual(self.run_cli("--write"), 0)
        self.assertEqual(self.run_cli("--check"), 0)

    def test_write_twice_has_no_diff(self):
        self.put({"rulesets": [ruleset()], "classic": None})
        self.run_cli("--write")
        once = self.doc.read_text(encoding="utf-8")
        self.run_cli("--write")
        self.assertEqual(self.doc.read_text(encoding="utf-8"), once)

    def test_live_state_change_after_sync_fails_check(self):
        self.put({"rulesets": [ruleset()], "classic": None})
        self.run_cli("--write")
        self.put({"rulesets": [], "classic": None})
        self.assertEqual(self.run_cli("--check"), 1)

    def test_missing_markers_returns_error_code(self):
        self.doc.write_text("no markers here", encoding="utf-8")
        self.put({"rulesets": [ruleset()], "classic": None})
        self.assertEqual(self.run_cli("--check"), 2)
        self.assertEqual(self.run_cli("--write"), 2)

    def test_bad_fixture_returns_error_code(self):
        self.fixture.write_text("{not json", encoding="utf-8")
        self.assertEqual(self.run_cli("--check"), 2)

    def test_api_failure_returns_error_code(self):
        with patch.object(sync, "fetch_live", side_effect=sync.SyncError("HTTP 403")):
            code = sync.main(["--check", "--doc", str(self.doc)])
        self.assertEqual(code, 2)


class RepoDocTests(unittest.TestCase):
    def test_repository_doc_has_exactly_one_marker_pair_and_pending_items_remain(self):
        text = (sync.DEFAULT_DOC).read_text(encoding="utf-8")
        sync._split(text)
        # 路线节 P1/P2/P3 只作索引，不应再写状态行；待实施状态保留在仍未开工的明细项。
        for heading in ("### P1 ", "### P2 ", "### P3 "):
            rest = text.split(heading, 1)[1]
            cut = len(rest)
            for token in ("\n### ", "\n## "):
                idx = rest.find(token)
                if idx != -1:
                    cut = min(cut, idx)
            section = rest[:cut]
            self.assertIn("路线索引", section)
            self.assertNotIn("状态：", section)
        detail = text.split("## 已纳入更新计划（待实施）", 1)[1].split("\n## ", 1)[0]
        # 第 3 项仍待实施；第 4、7、8 项为进行中；第 1、2、5、6 项已完成。
        self.assertEqual(detail.count("状态：已纳入更新计划（待实施）"), 1)
        self.assertEqual(detail.count("状态：进行中"), 3)
        self.assertIn("可视化证据回传验收", detail)
        self.assertIn("### 2. 系统操作地图", detail)
        self.assertGreaterEqual(detail.count("状态：已完成"), 2)
        self.assertIn("PR #46", detail)
        self.assertIn("PR #47", detail)
        self.assertIn("### 4. 机器硬锁持续下沉", detail)
        self.assertIn("### 7. 订阅余量统一账本", detail)
        self.assertIn("### 8. 驾驶舱全景规划页签", detail)

    def test_workflow_does_not_touch_validate_and_has_minimal_permissions(self):
        workflow = (sync.ROOT / ".github/workflows/sync-branch-protection-doc.yml").read_text(encoding="utf-8")
        self.assertIn("schedule:", workflow)
        self.assertIn("workflow_dispatch:", workflow)
        self.assertIn("contents: write", workflow)
        self.assertIn("pull-requests: write", workflow)
        self.assertNotIn("administration", workflow.split("permissions:", 1)[1].split("jobs:", 1)[0])
        self.assertNotIn("git add .github", workflow)
        self.assertIn("docs/system-upgrade-plan.md", workflow)


if __name__ == "__main__":
    unittest.main()
