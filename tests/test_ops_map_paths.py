"""系统操作地图路径校验：真实文档通过，缺失路径必须指出条目和路径。"""

from __future__ import annotations

import sys
import tempfile
import unittest
from io import StringIO
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts" / "guards"))
import ops_map_paths  # noqa: E402

DOC = ROOT / "docs" / "ops-map.md"
MINIMAL_DOC = """# 系统操作地图

## 1. 示例条目

### 页面与只读服务

- 仓库路径：`dashboard.html`、`scripts/dashboard_api.py`
- 机器路径：`/home/lixianrui/vault/does-not-need-to-exist`
- 详见 [`AGENTS.md`](../AGENTS.md)
"""


class OpsMapPathGuardTests(unittest.TestCase):
    def test_real_document_passes(self):
        text = DOC.read_text(encoding="utf-8")
        issues = ops_map_paths.check_paths(text, DOC, ROOT)
        self.assertEqual(issues, [])
        refs = ops_map_paths.extract_repo_path_refs(text, DOC)
        labeled = [ref for ref in refs if ref.kind == "labeled"]
        self.assertGreaterEqual(len(labeled), 20)
        self.assertTrue(any(ref.path == "dashboard.html" for ref in labeled))
        self.assertTrue(any(ref.path == "scripts/cockpit_v2.py" for ref in labeled))
        self.assertTrue(any(ref.path == "scripts/guards/ops_map_paths.py" for ref in labeled))
        self.assertFalse(any("/home/lixianrui/vault" in ref.path for ref in refs))

    def test_cli_on_real_document_exits_zero(self):
        out, err = StringIO(), StringIO()
        code = ops_map_paths.run(["--doc", str(DOC), "--root", str(ROOT)], out=out, err=err)
        self.assertEqual(code, 0, err.getvalue())
        self.assertIn("通过", out.getvalue())
        self.assertEqual(err.getvalue(), "")

    def test_missing_repo_path_is_reported_with_entry_and_path(self):
        text = MINIMAL_DOC.replace("dashboard.html", "dashboard-missing.html")
        issues = ops_map_paths.check_paths(text, DOC, ROOT)
        self.assertTrue(issues)
        blob = "\n".join(issues)
        self.assertIn("页面与只读服务", blob)
        self.assertIn("dashboard-missing.html", blob)
        self.assertNotIn("dashboard_api.py", blob)
        self.assertNotIn("/home/lixianrui/vault/does-not-need-to-exist", blob)

    def test_machine_paths_are_not_required_in_the_repo(self):
        issues = ops_map_paths.check_paths(MINIMAL_DOC, DOC, ROOT)
        self.assertEqual(issues, [])

    def test_missing_relative_markdown_link_fails(self):
        text = MINIMAL_DOC.replace("../AGENTS.md", "../agents-missing.md")
        issues = ops_map_paths.check_paths(text, DOC, ROOT)
        self.assertTrue(issues)
        blob = "\n".join(issues)
        self.assertIn("AGENTS.md", blob)
        self.assertIn("agents-missing.md", blob)
        self.assertIn("链接", blob)

    def test_document_without_repo_path_labels_fails(self):
        text = "# 地图\n\n- 机器路径：`/home/lixianrui/vault/`\n"
        with tempfile.TemporaryDirectory() as tmp:
            doc = Path(tmp) / "ops-map.md"
            doc.write_text(text, encoding="utf-8")
            issues = ops_map_paths.check_paths(text, doc, ROOT)
        self.assertEqual(len(issues), 1)
        self.assertIn("未发现任何「仓库路径」标注", issues[0])

    def test_cli_missing_document_exits_two(self):
        out, err = StringIO(), StringIO()
        code = ops_map_paths.run(
            ["--doc", str(ROOT / "docs" / "ops-map-absent.md"), "--root", str(ROOT)],
            out=out,
            err=err,
        )
        self.assertEqual(code, 2)
        self.assertIn("找不到文档", err.getvalue())

    def test_cli_reports_missing_path_on_stderr(self):
        text = MINIMAL_DOC.replace("`scripts/dashboard_api.py`", "`scripts/not-a-real-file.py`")
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            (repo / "docs").mkdir()
            (repo / "dashboard.html").write_text("ok", encoding="utf-8")
            (repo / "AGENTS.md").write_text("# agents\n", encoding="utf-8")
            doc = repo / "docs" / "ops-map.md"
            doc.write_text(text, encoding="utf-8")
            out, err = StringIO(), StringIO()
            code = ops_map_paths.run(["--doc", str(doc), "--root", str(repo)], out=out, err=err)
        self.assertEqual(code, 1)
        self.assertIn("阻断", err.getvalue())
        self.assertIn("页面与只读服务", err.getvalue())
        self.assertIn("scripts/not-a-real-file.py", err.getvalue())

    def test_fenced_fake_paths_are_ignored(self):
        text = MINIMAL_DOC + "\n```\n- 仓库路径：`this/does/not/exist.py`\n```\n"
        issues = ops_map_paths.check_paths(text, DOC, ROOT)
        self.assertEqual(issues, [])


    def test_wired_into_validate_repository(self):
        script = (ROOT / "ops" / "scripts" / "validate-repository.sh").read_text(encoding="utf-8")
        self.assertIn("python3 ./scripts/guards/ops_map_paths.py", script)


if __name__ == "__main__":
    unittest.main()
