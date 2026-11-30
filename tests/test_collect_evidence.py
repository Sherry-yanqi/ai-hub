import subprocess
import sys
import unittest
from pathlib import Path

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

if __name__ == "__main__":
    unittest.main()
