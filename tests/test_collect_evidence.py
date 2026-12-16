import subprocess
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

from scripts import collect_evidence

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "collect_evidence.py"

class CollectEvidenceTests(unittest.TestCase):
    def run_evidence(self, command):
        return subprocess.run([sys.executable, str(SCRIPT), "--repo", str(ROOT), "--cmd", command], text=True, capture_output=True)

    def test_success_is_verified_pass(self):
        result = self.run_evidence("python3 -c \"print('ok')\"")
        self.assertEqual(result.returncode, 0)
        self.assertIn("VERIFIED_PASS", result.stdout)

    def test_failure_is_failed_and_nonzero(self):
        result = self.run_evidence("python3 -c \"import sys; sys.exit(2)\"")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("FAILED", result.stdout)
        self.assertIn("Exit code: 2", result.stdout)

    def test_quoted_arguments_and_shell_syntax_are_literal(self):
        result = self.run_evidence('python3 -c "import sys; print(repr(sys.argv[1:]))" "two words" && echo tail')
        self.assertEqual(result.returncode, 0)
        self.assertIn("['two words', '&&', 'echo', 'tail']", result.stdout)

    def test_git_and_check_timeouts_produce_failed_evidence(self):
        with patch.object(subprocess, "run", side_effect=subprocess.TimeoutExpired("private", 10)) as run:
            report, code = collect_evidence.collect(ROOT, 'check "two words"')
        self.assertEqual([c.kwargs["timeout"] for c in run.call_args_list], [10, 10, 300])
        self.assertEqual(run.call_args.args[0], ["check", "two words"])
        self.assertFalse(run.call_args.kwargs.get("shell", False))
        self.assertEqual(code, 124)
        self.assertIn("Diff: NO_GIT", report)
        self.assertIn("Verdict: FAILED", report)
        self.assertNotIn("private", report)

    def test_empty_or_malformed_command_fails(self):
        for command in (" ", 'check "'):
            with self.subTest(command=command):
                result = self.run_evidence(command)
                self.assertEqual(result.returncode, 1)
                self.assertIn("Verdict: FAILED", result.stdout)

if __name__ == "__main__":
    unittest.main()
