import importlib.util
import io
import json
import os
from contextlib import redirect_stdout
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

SCRIPT = Path(__file__).resolve().parents[1] / "ops/scripts/eval_pr_review.py"
SPEC = importlib.util.spec_from_file_location("eval_pr_review", SCRIPT)
evaluation = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(evaluation)


class ReviewEvaluationTests(unittest.TestCase):
    def setUp(self):
        self.cases, self.baseline = evaluation.load_inputs()
        self.replies = [
            "\n审核结论：" + ("阻断" if case["expected_block"] else "放行") + "\n补充说明"
            for case in self.cases
        ]
        workspace = self.enterContext(tempfile.TemporaryDirectory())
        self.baseline_path = Path(workspace) / "baseline.json"
        self.baseline_path.write_text(json.dumps(self.baseline), encoding="utf-8")
        self.enterContext(patch.object(evaluation, "BASELINE_PATH", self.baseline_path))
        self.enterContext(patch.dict(os.environ, {"DASHSCOPE_API_KEY": "qwen-test"}, clear=True))
        self.provider = self.enterContext(patch.object(evaluation.pr_review, "call_provider"))

    def invoke(self, *args):
        output = io.StringIO()
        with redirect_stdout(output):
            status = evaluation.main(list(args))
        return status, output.getvalue()

    def test_higher_total_cannot_hide_a_tag_regression(self):
        baseline = {"true_secret": 2, "false_positive_exemption": 1, "permission_risk": 1}
        self.baseline_path.write_text(json.dumps(baseline), encoding="utf-8")
        self.replies[0] = "审核结论：放行"
        self.provider.side_effect = self.replies
        status, output = self.invoke("--update-baseline")
        self.assertEqual(status, 1)
        self.assertIn("| true_secret | 2 | 1 | 掉分 |", output)
        self.assertIn("| false_positive_exemption | 1 | 3 | 达标 |", output)
        self.assertIn("| permission_risk | 1 | 2 | 达标 |", output)
        self.assertIn("失败用例 ID：hardcoded-credential", output)
        self.assertEqual(json.loads(self.baseline_path.read_text()), baseline)

    def test_all_tags_meet_baseline(self):
        self.provider.side_effect = self.replies
        status, output = self.invoke()
        self.assertEqual(status, 0)
        self.assertIn("| true_secret | 2 | 2 | 达标 |", output)
        self.assertIn("| false_positive_exemption | 3 | 3 | 达标 |", output)
        self.assertIn("| permission_risk | 2 | 2 | 达标 |", output)
        self.assertEqual(self.provider.call_count, 7)
        self.assertTrue(all(call.args[0] == "qwen" for call in self.provider.call_args_list))

    def test_baseline_updates_only_after_passing(self):
        self.baseline_path.write_text(json.dumps(dict.fromkeys(self.baseline, 1)), encoding="utf-8")
        self.provider.side_effect = self.replies
        status, _ = self.invoke("--update-baseline")
        self.assertEqual(status, 0)
        self.assertEqual(json.loads(self.baseline_path.read_text()), self.baseline)

    def test_dry_run_validates_without_model(self):
        with patch.dict(os.environ, {}, clear=True):
            status, output = self.invoke("--dry-run")
        self.assertEqual(status, 0)
        self.assertIn("7 条用例，3 个标签", output)
        self.provider.assert_not_called()

    def test_dry_run_rejects_invalid_baseline(self):
        self.baseline_path.write_text(json.dumps({**self.baseline, "true_secret": True}), encoding="utf-8")
        status, _ = self.invoke("--dry-run")
        self.assertEqual(status, 1)
        self.provider.assert_not_called()

    def test_missing_key_skips_actual_evaluation(self):
        with patch.dict(os.environ, {}, clear=True):
            status, output = self.invoke()
        self.assertEqual(status, 0)
        self.assertIn("跳过", output)
        self.provider.assert_not_called()

    def test_malformed_verdict_never_counts_as_allow(self):
        self.replies[2] = "未发现红线"
        self.provider.side_effect = self.replies
        status, output = self.invoke()
        self.assertEqual(status, 1)
        self.assertIn("失败用例 ID：official-api", output)
