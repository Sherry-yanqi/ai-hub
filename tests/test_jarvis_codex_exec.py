"""Mock-only tests for local codex exec worktree channel."""
import os
import sqlite3
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from scripts import jarvis_channels as ch


class FakeProc:
    def __init__(self, output="done", timeout=False):
        self.output, self.timeout, self.pid, self.killed = output, timeout, 424242, False

    def communicate(self, timeout=None):
        if self.timeout and not self.killed:
            raise subprocess.TimeoutExpired("codex", timeout)
        return self.output, None

    def kill(self):
        self.killed = True


class CodexExecTest(unittest.TestCase):
    def setUp(self):
        self.mail = []
        self.api_calls = []
        self.git_calls = []
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.env = {"HOME": self.tmp.name, "LANG": "C.UTF-8",
                    "JARVIS_BUS_ACK_DIR": self.tmp.name,
                    "GMAIL_APP_PASSWORD": "mail-secret",
                    "JARVIS_SMTP_PASS": "smtp-secret",
                    "GITHUB_TOKEN": "gh-secret"}

    def api(self, path, payload=None, *, method=None):
        self.assertEqual(method, "PATCH" if self.api_calls else None)
        self.api_calls.append((path, payload))
        return {"number": 114, "html_url": "https://github.com/Sherry-yanqi/ai-hub/pull/114"}

    def make_git(self, status=" M scripts/x.py\n"):
        def git(cwd, *args):
            self.git_calls.append((str(cwd), args))
            if args[:2] == ("status", "--porcelain"):
                return status
            if args[:2] == ("rev-parse", "HEAD"):
                return "abc123\n"
            if args[:2] == ("diff", "--name-only"):
                return "".join(line[3:] + "\0" for line in status.splitlines()
                               if "--diff-filter=AM" not in args or not line.startswith("D"))
            return ""
        return git

    def run_order(self, proc=None, status=" M scripts/x.py\n", env=None):
        captured = {}

        def popen(argv, **kwargs):
            captured.update(argv=argv, **kwargs)
            return proc or FakeProc()

        result = ch.run_codex_order(
            "demo-1", "add tests", lambda s, b: self.mail.append((s, b)),
            self.api, repo_dir="/repo", environ=env or self.env,
            popen_factory=popen, git=self.make_git(status))
        return result, captured

    def test_changed_creates_draft_pr(self):
        result, captured = self.run_order()
        self.assertEqual(result["status"], "pr_created")
        self.assertEqual(result["branch"], "codex/demo-1")
        path, payload = self.api_calls[0]
        self.assertEqual(path, ch.REPO + "/pulls")
        self.assertTrue(payload["draft"])
        self.assertEqual(payload["base"], "main")
        self.assertEqual(payload["head"], "codex/demo-1")
        body = payload["body"]
        self.assertEqual(list(ch.pr_body.errors(body, False)), [])
        self.assertEqual(body.split("## 截图\n")[1], "无前端改动（N/A）")
        self.assertIn("git diff --check", body)
        self.assertIn("## 风险与回滚", body)
        self.assertIn("## 变更说明", body)
        self.assertEqual(self.api_calls[1], (path + "/114", {
            "body": body.replace("创建后回填", "#114")}))
        git_args = [a for _, a in self.git_calls]
        self.assertIn(("fetch", "origin", "main"), git_args)
        self.assertTrue(any(a[:2] == ("worktree", "add") and "origin/main" in a
                            for a in git_args))
        self.assertIn(("push", "origin", "codex/demo-1"), git_args)
        self.assertNotIn(("push", "origin", "main"), git_args)
        # worktree cleaned in finally
        self.assertTrue(any(a[:3] == ("worktree", "remove", "--force")
                            for a in git_args))
        subject, body = self.mail[-1]
        self.assertIn("Draft PR", body)
        self.assertIn("abc123", body)
        self.assertIn("scripts/x.py", body)

    def test_frontend_lists_current_screenshot(self):
        shot = "docs/visual-acceptance/latest/screenshots/01-decision.png"
        result, _ = self.run_order(FakeProc("private transcript"),
                                   status=f" M dashboard.html\n M {shot}\n")
        self.assertEqual(result["status"], "pr_created")
        for _, payload in self.api_calls:
            body = payload["body"]
            self.assertEqual(list(ch.pr_body.errors(body, True)), [])
            self.assertIn(shot, body.split("## 截图\n")[1])
            self.assertNotIn(ch.pr_body.NO_UI, body)
            self.assertNotIn("private transcript", body)

    def test_deleted_screenshot_cannot_cover_frontend(self):
        result, _ = self.run_order(status=" M app.TSX\nD  docs/visual-acceptance/latest/screenshots/old.png\n")
        self.assertEqual(result["status"], "failed")
        self.assertFalse(self.api_calls)
        self.assertFalse(any(args[0] == "push" for _, args in self.git_calls))
        self.assertIn("缺少本次截图", self.mail[-1][1])

    def test_no_change_no_pr(self):
        result, _ = self.run_order(status="")
        self.assertEqual(result["status"], "no_change")
        self.assertFalse(self.api_calls)
        self.assertIn("未建 PR", self.mail[-1][1])

    def test_timeout_kills_and_cleans(self):
        proc = FakeProc(timeout=True)
        with patch.object(ch.os, "killpg", side_effect=lambda pid, sig: setattr(proc, "killed", True)):
            result, _ = self.run_order(proc=proc)
        self.assertEqual(result["status"], "timeout")
        self.assertTrue(proc.killed)
        self.assertFalse(self.api_calls)
        self.assertTrue(any(a[:3] == ("worktree", "remove", "--force")
                            for _, a in self.git_calls))

    def test_env_has_no_secrets(self):
        _, captured = self.run_order()
        env = captured["env"]
        for key in ch.SECRET_KEYS:
            self.assertNotIn(key, env)
        self.assertNotIn("mail-secret", str(env))
        self.assertNotIn("gh-secret", str(env))
        self.assertIn("HOME", env)
        self.assertIn("PATH", env)
        self.assertEqual(captured["argv"][1], "exec")

    def test_sandbox_workspace_write_passed(self):
        # Default codex sandbox is read-only; without workspace-write the
        # subprocess cannot write files in the isolated worktree.
        _, captured = self.run_order()
        argv = captured["argv"]
        self.assertEqual(argv[1:4], ["exec", "--sandbox", "workspace-write"])
        self.assertIn("Order-ID:", argv[4])

    def test_stdin_devnull(self):
        # codex exec must not inherit the poller's stdin (hang/steal input).
        _, captured = self.run_order()
        self.assertEqual(captured["stdin"], subprocess.DEVNULL)

    def test_proxy_env_file_and_redaction(self):
        proxy_file = Path(self.tmp.name) / "proxy.env"
        proxy_file.write_text("HTTPS_PROXY=http://user:proxy-secret@127.0.0.1:8080\n"
                              "GITHUB_TOKEN=should-not-pass\n")
        env = dict(self.env, CODEX_PROXY_ENV_FILE=str(proxy_file))
        _, captured = self.run_order(
            proc=FakeProc(output="failed via http://user:proxy-secret@127.0.0.1:8080"),
            env=env)
        self.assertIn("HTTPS_PROXY", captured["env"])
        self.assertNotIn("GITHUB_TOKEN", captured["env"])
        self.assertNotIn("proxy-secret", self.mail[-1][1])

    def test_codex_bin_override_in_path(self):
        env = dict(self.env, CODEX_BIN="/opt/codex/bin/codex")
        _, captured = self.run_order(env=env)
        self.assertEqual(captured["argv"][0], "/opt/codex/bin/codex")
        self.assertTrue(captured["env"]["PATH"].startswith("/opt/codex/bin:"))

    def test_default_off_zero_impact(self):
        db = sqlite3.connect(":memory:")
        self.addCleanup(db.close)
        channels = ch.Channels(db, self.api)
        self.assertEqual(channels.prefixes, ())
        tables = {r[0] for r in db.execute(
            "SELECT name FROM sqlite_master WHERE type='table'")}
        self.assertNotIn("codex_orders", tables)

    def test_timeout_config(self):
        self.assertEqual(ch.codex_timeout({}), 600)
        self.assertEqual(ch.codex_timeout({"CODEX_EXEC_TIMEOUT": "60"}), 60)
        self.assertEqual(ch.codex_timeout({"CODEX_EXEC_TIMEOUT": "bad"}), 600)


if __name__ == "__main__":
    unittest.main()
