import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
VALIDATE = ROOT / ".github/workflows/validate.yml"
EVALUATION = ROOT / ".github/workflows/eval-pr-review.yml"


def active_lines(text: str) -> str:
    kept = []
    for raw in text.splitlines():
        code = raw.split("#", 1)[0]
        if code.strip():
            kept.append(code)
    return "\n".join(kept)


class WorkflowModelGuardTests(unittest.TestCase):
    def test_validate_pull_request_keeps_deterministic_gates_without_model_calls(self):
        text = VALIDATE.read_text(encoding="utf-8")
        active = active_lines(text)
        self.assertIn("pull_request:", active)
        self.assertIn("python3 -m unittest discover -s tests -v", active)
        self.assertIn("ops/scripts/validate-repository.sh", active)
        self.assertNotIn("DASHSCOPE_API_KEY", active)
        self.assertNotIn("pr_review.py", active)
        self.assertNotIn("eval_pr_review.py", active)

    def test_eval_workflow_is_manual_and_does_not_inject_or_call_a_model(self):
        text = EVALUATION.read_text(encoding="utf-8")
        active = active_lines(text)
        self.assertIn("workflow_dispatch:", active)
        self.assertNotIn("pull_request:", active)
        self.assertNotIn("DASHSCOPE_API_KEY", active)
        self.assertNotIn("pr_review.py", active)
        self.assertNotIn("eval_pr_review.py", active)
        self.assertNotIn("python", active)
        self.assertIn("按量", text)
        self.assertIn("硬停", text)
        self.assertIn("exit 1", active)


if __name__ == "__main__":
    unittest.main()
