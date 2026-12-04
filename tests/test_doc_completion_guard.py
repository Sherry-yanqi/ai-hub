import io
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts" / "guards"))

import doc_completion_guard as guard  # noqa: E402

REAL_DOC = ROOT / "docs" / "system-upgrade-plan.md"
GATE_SH = ROOT / "ops" / "scripts" / "check_completion_gate.sh"

GOOD_ITEM = """### 任务甲

状态：已完成

- CI 绿 / PR：PR #37（`validate` CI 通过）。
- 线上验活：Ruleset `Protect main`（#28545018）实查 2026-12-04 00:34。
- 文档同步：本文档与线上规则集核对后落盘。
"""
NO_PR = """### 任务乙

状态：已完成

- `validate` CI 通过。
- 线上验活：服务健康检查实查 2026-12-04 00:34。
- 文档同步：已核对落盘。
"""
NO_LIVE = """### 任务丙

状态：已完成

- PR #40，`validate` CI 通过。
- 线上验活：以文档快照为准（历史记录）。
- 文档同步：已核对落盘。
"""
PENDING = """### 任务丁

状态：已纳入更新计划（待实施）

没有任何证据，也不该被拦。

### 任务戊

状态：进行中（PR 待合入）

### 任务己

状态：未完成
"""


def doc(*parts):
    return "# 计划\n\n" + "\n".join(parts)


def run_cli(text, *extra, ci_runner=None):
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "plan.md"
        path.write_text(text, encoding="utf-8")
        out, err = io.StringIO(), io.StringIO()
        kwargs = {"ci_runner": ci_runner} if ci_runner else {}
        code = guard.run(["--doc", str(path), *extra], out=out, err=err, **kwargs)
        return code, out.getvalue(), err.getvalue()


class RepoModeTests(unittest.TestCase):
    def test_real_plan_document_passes(self):
        violations, passed = guard.check_text(REAL_DOC.read_text(encoding="utf-8"))
        self.assertEqual(violations, [], [v.render() for v in violations])
        self.assertEqual(passed, [
            "P0 前置硬锁",
            "P0 完成声明门禁（「已完成」三处对账铁律）",
            "1. 可视化证据回传验收",
            "2. 系统操作地图（Feature / Ops Map）",
            "5. 决策页四格回测与改版",
            "6. Muse 交卷卡片摘要完整与链接内联",
        ])
        # 门禁只核验「已完成」权威条目，与驾驶舱唯一真值边界一致；路线索引无状态行，不进入检查。
        sections = [s for s in guard.parse_sections(REAL_DOC.read_text(encoding="utf-8")) if s.completed]
        self.assertEqual(len(sections), 6)

    def test_complete_item_with_all_evidence_passes(self):
        code, out, err = run_cli(doc(GOOD_ITEM))
        self.assertEqual(code, 0, err)
        self.assertIn("任务甲", out)

    def test_pending_and_in_progress_items_are_not_blocked(self):
        code, out, err = run_cli(doc(PENDING))
        self.assertEqual(code, 0, err)

    def test_completed_without_pr_number_is_blocked(self):
        code, _, err = run_cli(doc(NO_PR))
        self.assertEqual(code, 1)
        self.assertIn("任务乙", err)
        self.assertIn("PR 号", err)
        self.assertNotIn("线上/部署验活记录", err)

    def test_ruleset_id_is_not_mistaken_for_pr_number(self):
        text = NO_PR.replace("`validate` CI 通过。", "Ruleset（#28545018），`validate` CI 通过。")
        code, _, err = run_cli(doc(text))
        self.assertEqual(code, 1)
        self.assertIn("PR 号", err)

    def test_completed_without_live_verification_is_blocked(self):
        code, _, err = run_cli(doc(NO_LIVE))
        self.assertEqual(code, 1)
        self.assertIn("任务丙", err)
        self.assertIn("线上/部署验活记录", err)

    def test_live_keyword_without_timestamp_is_blocked(self):
        text = GOOD_ITEM.replace("实查 2026-12-04 00:34", "已验活")
        code, _, err = run_cli(doc(text))
        self.assertEqual(code, 1)
        self.assertIn("线上/部署验活记录", err)

    def test_completed_without_ci_statement_is_blocked(self):
        text = GOOD_ITEM.replace("（`validate` CI 通过）", "")
        code, _, err = run_cli(doc(text))
        self.assertEqual(code, 1)
        self.assertIn("CI 通过说明", err)

    def test_completed_without_doc_sync_is_blocked(self):
        text = GOOD_ITEM.replace("文档同步：本文档与线上规则集核对后落盘。", "")
        code, _, err = run_cli(doc(text))
        self.assertEqual(code, 1)
        self.assertIn("文档同步记录", err)

    def test_one_bad_item_among_many_blocks_and_names_it(self):
        code, out, err = run_cli(doc(GOOD_ITEM, NO_LIVE, PENDING))
        self.assertEqual(code, 1)
        self.assertIn("任务丙", err)
        self.assertNotIn("任务甲", err)
        self.assertEqual(out, "")

    def test_status_line_in_code_fence_is_ignored(self):
        text = "### 说明\n\n```\n状态：已完成\n```\n"
        code, _, err = run_cli(doc(text))
        self.assertEqual(code, 0, err)

    def test_missing_doc_is_usage_error(self):
        out, err = io.StringIO(), io.StringIO()
        self.assertEqual(guard.run(["--doc", "/nonexistent/plan.md"], out=out, err=err), 2)

    def test_task_options_without_task_are_usage_error(self):
        code, _, _ = run_cli(doc(GOOD_ITEM), "--pr", "37")
        self.assertEqual(code, 2)


def fake_gh(rollup=None, returncode=0, stdout=None):
    import json

    def runner(cmd, **kwargs):
        body = stdout if stdout is not None else json.dumps({"statusCheckRollup": rollup})
        return SimpleNamespace(returncode=returncode, stdout=body, stderr="")
    return runner


VERIFY = "线上验活：Ruleset #28545018 实查 2026-12-04 00:34"


class TaskModeTests(unittest.TestCase):
    def test_all_three_pass(self):
        code, out, err = run_cli(doc(GOOD_ITEM), "--task", "任务甲", "--pr", "37",
                                 "--verify-record", VERIFY, "--ci-status", "pass")
        self.assertEqual(code, 0, err)
        self.assertIn("通过", out)

    def test_ci_fail_blocks(self):
        code, _, err = run_cli(doc(GOOD_ITEM), "--task", "任务甲", "--pr", "37",
                               "--verify-record", VERIFY, "--ci-status", "fail")
        self.assertEqual(code, 1)
        self.assertIn("①CI 全绿", err)

    def test_missing_verify_record_blocks(self):
        code, _, err = run_cli(doc(GOOD_ITEM), "--task", "任务甲", "--pr", "37",
                               "--verify-record", "/nonexistent/record.md", "--ci-status", "pass")
        self.assertEqual(code, 1)
        self.assertIn("验活记录不成立", err)

    def test_verify_record_file_is_accepted(self):
        with tempfile.TemporaryDirectory() as tmp:
            record = Path(tmp) / "verify.md"
            record.write_text("实查 2026-12-04 00:34 ok\n", encoding="utf-8")
            code, _, err = run_cli(doc(GOOD_ITEM), "--task", "任务甲", "--pr", "37",
                                   "--verify-record", str(record), "--ci-status", "pass")
            self.assertEqual(code, 0, err)
            record.write_text("", encoding="utf-8")
            code, _, err = run_cli(doc(GOOD_ITEM), "--task", "任务甲", "--pr", "37",
                                   "--verify-record", str(record), "--ci-status", "pass")
            self.assertEqual(code, 1)

    def test_doc_status_not_completed_blocks(self):
        code, _, err = run_cli(doc(PENDING), "--task", "任务戊", "--pr", "37",
                               "--verify-record", VERIFY, "--ci-status", "pass")
        self.assertEqual(code, 1)
        self.assertIn("文档状态与完成声明不一致", err)

    def test_doc_cites_different_pr_blocks(self):
        code, _, err = run_cli(doc(GOOD_ITEM), "--task", "任务甲", "--pr", "99",
                               "--verify-record", VERIFY, "--ci-status", "pass")
        self.assertEqual(code, 1)
        self.assertIn("PR #99", err)

    def test_unknown_task_blocks(self):
        code, _, err = run_cli(doc(GOOD_ITEM), "--task", "不存在", "--pr", "37",
                               "--verify-record", VERIFY, "--ci-status", "pass")
        self.assertEqual(code, 1)
        self.assertIn("找不到", err)

    def test_missing_pr_or_record_is_usage_error(self):
        code, _, _ = run_cli(doc(GOOD_ITEM), "--task", "任务甲", "--ci-status", "pass")
        self.assertEqual(code, 2)

    def test_gh_green_rollup_passes(self):
        runner = fake_gh([{"name": "validate", "conclusion": "SUCCESS"}])
        code, _, err = run_cli(doc(GOOD_ITEM), "--task", "任务甲", "--pr", "37",
                               "--verify-record", VERIFY, ci_runner=runner)
        self.assertEqual(code, 0, err)

    def test_gh_red_pending_empty_or_failing_gh_all_block(self):
        cases = [
            fake_gh([{"name": "validate", "conclusion": "FAILURE"}]),
            fake_gh([{"name": "validate", "status": "IN_PROGRESS", "conclusion": ""}]),
            fake_gh([]),
            fake_gh([{"name": "lint", "conclusion": "SUCCESS"}]),
            fake_gh(returncode=1, stdout=""),
            fake_gh(stdout="not json"),
        ]
        for runner in cases:
            code, _, err = run_cli(doc(GOOD_ITEM), "--task", "任务甲", "--pr", "37",
                                   "--verify-record", VERIFY, ci_runner=runner)
            self.assertEqual(code, 1, err)

    def test_gh_not_installed_blocks(self):
        def runner(cmd, **kwargs):
            raise FileNotFoundError("gh")
        code, _, err = run_cli(doc(GOOD_ITEM), "--task", "任务甲", "--pr", "37",
                               "--verify-record", VERIFY, ci_runner=runner)
        self.assertEqual(code, 1)
        self.assertIn("无法调用 gh", err)


class ShellEntryAndWiringTests(unittest.TestCase):
    def test_entry_script_is_executable_and_wired_into_validate(self):
        self.assertTrue(os.access(GATE_SH, os.X_OK))
        validate = (ROOT / "ops" / "scripts" / "validate-repository.sh").read_text(encoding="utf-8")
        self.assertIn("check_completion_gate.sh", validate)
        self.assertIn("upgrade_plan_inventory.py", validate)
        self.assertIn("doc_completion_guard.py", GATE_SH.read_text(encoding="utf-8"))
        workflow = (ROOT / ".github" / "workflows" / "validate.yml").read_text(encoding="utf-8")
        self.assertIn("validate-repository.sh", workflow)

    def test_entry_script_blocks_with_nonzero_exit_on_inconsistent_task(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "plan.md"
            path.write_text(doc(NO_LIVE), encoding="utf-8")
            done = subprocess.run(
                ["bash", str(GATE_SH), "--doc", str(path), "--task", "任务丙", "--pr", "40",
                 "--verify-record", "以文档快照为准", "--ci-status", "pass"],
                capture_output=True, text=True)
            self.assertEqual(done.returncode, 1)
            self.assertIn("阻断", done.stderr)

    def test_entry_script_default_mode_passes_on_real_repo(self):
        done = subprocess.run(["bash", str(GATE_SH)], capture_output=True, text=True)
        self.assertEqual(done.returncode, 0, done.stderr)


class RuleLandingTests(unittest.TestCase):
    def read(self, relative):
        return (ROOT / relative).read_text(encoding="utf-8")

    def test_rule_is_written_to_all_landing_points(self):
        for relative in ("AGENTS.md", "skills/task-evidence-acceptance/SKILL.md"):
            text = self.read(relative)
            self.assertIn("check_completion_gate.sh", text, relative)
            self.assertIn("三处对账", text, relative)
        plan = self.read("docs/system-upgrade-plan.md")
        self.assertIn("P0 完成声明门禁", plan)
        self.assertIn("doc-truth-drift-20261204.md", plan)

    def test_anti_pattern_case_has_required_fields(self):
        text = self.read("docs/anti-patterns/doc-truth-drift-20261204.md")
        for needle in ("AP-2026-12-04-01", "PR #28", "PR #37", "2026-12-02", "Protect main",
                       "手工快照", "旧 API", "自动钩子", "Repository Rulesets", "Classic Branch Protection",
                       "doc_completion_guard.py", "归因检查清单"):
            self.assertIn(needle, text)


if __name__ == "__main__":
    unittest.main()
