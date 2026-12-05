from contextlib import redirect_stderr, redirect_stdout
import importlib.util
import io
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location("gemini_repo_audit", ROOT / "ops/scripts/gemini_repo_audit.py")
audit = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(audit)


class GeminiRepoAuditTests(unittest.TestCase):
    def setUp(self):
        self.workspace = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.git("init", "-q")
        self.write("AGENTS.md", "审核规范")
        self.write("scripts/example.py", "print('public fixture')")
        self.git("add", "--", "AGENTS.md", "scripts/example.py")
        self.enterContext(patch.object(audit, "ROOT", self.workspace))
        # clear=True 会抹掉全部环境变量；门禁跳过标记必须一并放进 patch.dict
        self.enterContext(patch.dict(os.environ, {"AI_HUB_SKIP_MODEL_GATE": "1"}, clear=True))
        self.opener = self.enterContext(patch.object(audit, "build_opener"))

    def git(self, *args):
        subprocess.run(["git", *args], cwd=self.workspace, check=True, capture_output=True)

    def write(self, path, content):
        file_path = self.workspace / path
        file_path.parent.mkdir(parents=True, exist_ok=True)
        file_path.write_text(content, encoding="utf-8")
        return file_path

    def invoke(self, *args):
        stdout, stderr = io.StringIO(), io.StringIO()
        with redirect_stdout(stdout), redirect_stderr(stderr):
            status = audit.main(list(args))
        return status, stdout.getvalue(), stderr.getvalue()

    def test_index_scope_omits_private_paths_large_files_and_symlinks(self):
        paths = [
            "vault/internal.md", "outputs/data.json", "archives/history.json",
            "nested/Vault/private.py", "nested/.env.production.json", ".env",
            "logs/task.md", "context/private.md", "binary.txt",
        ]
        for path in paths:
            self.write(path, "must be excluded")
        self.write("too-large.md", "x" * (audit.MAX_FILE_BYTES + 1))
        self.write("untracked.md", "must be excluded")
        target = self.workspace / "vault/internal.md"
        (self.workspace / "link.md").symlink_to(target)
        self.git("add", "-f", "--", *paths, "too-large.md", "link.md")
        self.write("scripts/example.py", "unstaged private edit")
        packages = audit.collect_context(self.workspace)
        self.assertEqual([name for name, _ in packages], ["AGENTS.md", "scripts/example.py"])
        self.assertTrue(audit.build_context(packages).startswith('--- FILE "AGENTS.md" ---'))
        self.assertIn("public fixture", packages[1][1])
        self.assertNotIn("unstaged private edit", packages[1][1])
        self.opener.assert_not_called()

    def test_dry_run_lists_tracked_files_without_network(self):
        marker = "SYNTHETIC_GEMINI_DO_NOT_PRINT"
        with patch.dict(os.environ, {"GEMINI_API_KEY": marker}):
            status, output, errors = self.invoke("--dry-run")
        self.assertEqual((status, errors), (0, ""))
        self.assertIn("待打包文件数：2", output)
        self.assertIn(f"上下文字符数：{len(audit.build_context(audit.collect_context(self.workspace)))}", output)
        self.assertIn('"scripts/example.py"', output)
        self.assertNotIn("public fixture", output)
        self.assertNotIn(marker, output)
        self.opener.assert_not_called()

    def test_no_key_exits_successfully_without_collecting_or_network(self):
        with patch.object(audit,"collect_context") as collect:
            status, output, errors = self.invoke()
        self.assertEqual((status, errors), (0, ""))
        self.assertIn("跳过", output)
        collect.assert_not_called()
        self.opener.assert_not_called()

    def test_generate_content_uses_header_and_redacts_model_echo(self):
        marker = "SYNTHETIC_GEMINI_DO_NOT_PRINT"
        self.write("scripts/example.py", marker + " synthetic fixture")
        self.git("add", "--", "scripts/example.py")
        response = {"candidates":[{"finishReason":"STOP","content":{"parts":[
            {"text":"## 红线漏洞\n合成响应 " + marker},
        ]}}]}
        self.opener.return_value.open.return_value = io.BytesIO(json.dumps(response).encode())
        with patch.dict(os.environ, {"GEMINI_API_KEY":marker,"GEMINI_MODEL":"gemini-2.5-flash"}):
            status, output, errors = self.invoke()
        request = self.opener.return_value.open.call_args.args[0]
        self.assertEqual((status,errors),(0,""))
        self.assertEqual(request.full_url,"https://generativelanguage.googleapis.com/v1beta/models/gemini-2.5-flash:generateContent")
        self.assertEqual(request.get_header("X-goog-api-key"),marker)
        self.assertNotIn(marker,request.data.decode())
        self.assertNotIn(marker,output)
        self.assertIn("## 红线漏洞",output)
        self.assertIn("[已脱敏]",output)

    def test_request_failure_does_not_show_provider_error_or_key(self):
        marker = "SYNTHETIC_GEMINI_DO_NOT_PRINT"
        self.opener.return_value.open.side_effect = OSError(marker)
        with patch.dict(os.environ, {"GEMINI_API_KEY":marker}):
            status, output, errors = self.invoke()
        self.assertEqual((status, output), (1,""))
        self.assertIn("Gemini 体检失败",errors)
        self.assertNotIn(marker,errors)
