import subprocess
import sys
import tempfile
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "pack_context.py"


class PackContextTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(dir=ROOT)
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        for name in ("DASHBOARD.md", "rules.md", "topics/personal-ai-hub.md",
                     "skills/task-evidence-acceptance/SKILL.md"):
            path = self.root / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("sample", encoding="utf-8")

    def run_pack(self, *args):
        return subprocess.run(
            [sys.executable, str(SCRIPT), "--ctx-root", str(self.root),
             "--skills-root", str(self.root), *args], text=True, capture_output=True,
        )

    def test_normal_package_contains_sections_and_statistics(self):
        result = self.run_pack("--project", "personal-ai-hub", "--skill", "task-evidence-acceptance")
        self.assertEqual(result.returncode, 0)
        for heading in ("## DASHBOARD", "## RULES", "## PROJECT: personal-ai-hub", "## SKILL: task-evidence-acceptance", "## Statistics"):
            self.assertIn(heading, result.stdout)
        self.assertIn("- Files: 4", result.stdout)

    def test_missing_skill_fails_closed(self):
        result = self.run_pack("--skill", "missing-skill")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("file not found", result.stderr)

if __name__ == "__main__":
    unittest.main()
