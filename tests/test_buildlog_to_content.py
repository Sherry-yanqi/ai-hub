from contextlib import redirect_stdout
from datetime import date, datetime
import io
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from ops.scripts import buildlog_to_content as content
from scripts import qwen_curate

TODAY = date(2026, 12, 12)
KEY = "synthetic-draft-key"


def response_for(materials):
    sources = {group: [note["id"] for note in notes[:1]] for group, notes in materials.items()}
    return {"drafts": [
        {"category": category, "titles": ["把重复动作交给工具", "不懂代码也能抄"], "cover": "先省十分钟",
         "images": ["画一张操作前后对比图"], "outline": "先记下重复动作，再挑出最常做的一步。你最想省掉哪一步？",
         "source_ids": sources["practice" if category == "build" else "frontier"]}
        for category in content.TOPICS
    ]}


class BuildlogContentTests(unittest.TestCase):
    def setUp(self):
        self.workspace = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.log = self.workspace / "build-log.md"
        self.frontier = self.workspace / "frontier"
        self.output = self.workspace / "outputs/content_drafts"
        self.latest = self.output / "latest_drafts.md"
        self.weekly = self.output / "weekly_xhs_topics_2026-12-12.md"
        self.env_file = self.workspace / "vault.env"
        self.log.write_text(
            "# 搭建日记\n\n### 2026-12-06｜窗口首日\n- 最新验证\n\n"
            "### 2026-12-05｜过期记录\n- 较早验证\n\n"
            "### 2026-02-31｜错误日期\n- 应忽略\n\n"
            "### 2026-12-13｜未来记录\n- 应忽略\n", encoding="utf-8",
        )
        self.enterContext(patch.multiple(
            content, ROOT=self.workspace, INVESTMENT_REPO=self.workspace / "optional",
            BUILD_LOG=self.log, OUTPUT_DIR=self.output, VAULT_ENV=self.env_file,
        ))
        self.enterContext(patch.object(content, "date", wraps=date)).today.return_value = TODAY
        self.enterContext(patch.dict(os.environ, {"DASHSCOPE_API_KEY": KEY}, clear=True))
        self.terminal = self.enterContext(patch.object(content.sys.stdin, "isatty", return_value=True))
        self.confirm = self.enterContext(patch("builtins.input", return_value="YES"))
        self.transport = self.enterContext(patch.object(qwen_curate, "urlopen", side_effect=self.mock_qwen))
        self.gate = self.enterContext(patch("model_gate_adapter.assert_gate_or_raise"))
        self.returned_drafts = None

    def mock_qwen(self, request, timeout):
        payload = json.loads(request.data)
        materials = json.loads(payload["messages"][1]["content"])
        drafts = self.returned_drafts if self.returned_drafts is not None else response_for(materials)
        body = {"choices": [{"message": {"content": json.dumps(drafts, ensure_ascii=False)}}]}
        return io.BytesIO(json.dumps(body).encode())

    def invoke(self, *args):
        stdout = io.StringIO()
        with redirect_stdout(stdout):
            status = content.main(["--frontier-dir", str(self.frontier), *args])
        return status, stdout.getvalue()

    def write_note(self, name, text, day=TODAY):
        path = self.frontier / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
        stamp = datetime.combine(day, datetime.min.time()).timestamp()
        os.utime(path, (stamp, stamp))
        return path

    def git(self, repo, *args, day=None):
        env = os.environ.copy()
        if day:
            env.update(GIT_AUTHOR_DATE=f"{day}T12:00:00", GIT_COMMITTER_DATE=f"{day}T12:00:00")
        subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True, env=env)

    def create_history(self, repo):
        repo.mkdir(exist_ok=True)
        self.git(repo, "init")
        self.git(repo, "config", "user.name", "Fixture Author")
        self.git(repo, "config", "user.email", "author@example.test")
        self.git(repo, "commit", "--allow-empty", "-m", "过期提交", day="2026-12-05")
        (repo / "改 动.md").write_text("正文不应进入请求", encoding="utf-8")
        self.git(repo, "add", "改 动.md")
        self.git(repo, "commit", "-m", "提交边界", day="2026-12-06")
        self.git(repo, "commit", "--allow-empty", "-m", "空提交", day="2026-12-12")
        self.git(repo, "commit", "--allow-empty", "-m", "未来提交", day="2026-12-13")

    def test_frontier_recursive_mtime_and_ignore_symlink(self):
        self.write_note("nested/idea.MD", "海外一手笔记", date(2026, 12, 6))
        self.write_note("old.md", "过期", date(2026, 12, 5))
        self.write_note("future.markdown", "未来", date(2026, 12, 13))
        self.write_note("empty.md", " \n")
        self.write_note("wrong.txt", "不扫描")
        (self.frontier / "external.md").symlink_to(self.log)
        status, stdout = self.invoke("--dry-run")
        materials = json.loads(stdout)
        self.assertEqual(status, 0)
        self.assertEqual([entry["reference"] for entry in materials["frontier"]], ["frontier/nested/idea.MD"])
        self.assertEqual([entry["date"] for entry in materials["practice"]], ["2026-12-06"])
        self.assertIn("窗口首日", materials["practice"][0]["text"])
        self.assertEqual(json.loads(self.invoke("--dry-run", "--days", "1")[1]), {"frontier": [], "practice": []})

    def test_git_uses_both_repos_with_dates_titles_and_changed_files(self):
        self.create_history(content.ROOT)
        self.create_history(content.INVESTMENT_REPO)
        self.log.unlink()
        status, stdout = self.invoke("--dry-run")
        self.assertEqual(status, 0)
        notes = json.loads(stdout)["practice"]
        self.assertEqual(len(notes), 4)
        self.assertEqual({note["reference"].split()[0] for note in notes}, {"ai-hub", "investment-research-system"})
        self.assertEqual([(note["date"], note["title"], note["files"]) for note in notes],
                         [("2026-12-12", "空提交", [])] * 2 + [("2026-12-06", "提交边界", ["改 动.md"])] * 2)
        self.assertNotIn("正文不应进入请求", stdout)
        self.assertNotIn("author@example.test", stdout)

    def test_dry_run_redacts_and_does_not_call_or_write(self):
        secrets = ["/home/person/notes.md", r"C:\\Users\\person\\file", "8.8.4.4", "2001:4860::8888",
                   "name@example.test", "short-secret", "abcdef1234567890", KEY, "query-secret"]
        self.write_note("idea.md", f"{' '.join(secrets[:5])}\nToken: {secrets[5]}\nBearer {secrets[6]}\n{KEY}\n"
                        "[原文](https://example.test/original) [登录](https://example.test/?access_token=query-secret)")
        status, stdout = self.invoke("--dry-run")
        self.assertEqual(status, 0)
        self.assertIn(content.REDACTED, stdout)
        self.assertEqual(json.loads(stdout)["frontier"][0]["links"], ["https://example.test/original"])
        for secret in secrets:
            self.assertNotIn(secret, stdout)
        self.assertFalse(self.output.exists())
        self.confirm.assert_not_called()
        self.gate.assert_not_called()
        self.transport.assert_not_called()

    def test_missing_and_empty_frontier_degrade_without_fabricated_source(self):
        for empty in (False, True):
            with self.subTest(empty=empty):
                if empty:
                    self.frontier.mkdir()
                self.assertEqual(self.invoke()[0], 0)
                self.assertIn("待补一手素材", self.latest.read_text(encoding="utf-8"))
        self.assertEqual(self.transport.call_count, 2)

    def test_mock_qwen_request_configuration_and_two_identical_outputs(self):
        self.write_note("idea.md", "原文：https://example.test/original\nBearer abcdef1234567890")
        self.env_file.write_text(f"export DASHSCOPE_API_KEY = '{KEY}'\n", encoding="utf-8")
        with patch.dict(os.environ, {"QWEN_BASE_URL": "https://example.test/v1/", "QWEN_MODEL": "qwen-test"}, clear=True):
            self.assertEqual(self.invoke()[0], 0)
        self.transport.assert_called_once()
        request = self.transport.call_args.args[0]
        self.assertEqual(request.full_url, "https://example.test/v1/chat/completions")
        self.assertEqual(request.get_header("Authorization"), f"Bearer {KEY}")
        self.assertNotIn("abcdef1234567890", request.data.decode())
        payload = json.loads(request.data)
        self.assertEqual(payload["model"], "qwen-test")
        self.assertEqual(payload["response_format"], {"type": "json_object"})
        self.assertIn("禁止直接荐股", payload["messages"][0]["content"])
        markdown = self.weekly.read_text(encoding="utf-8")
        self.assertEqual(self.latest.read_text(encoding="utf-8"), markdown)
        self.assertEqual(set(self.output.iterdir()), {self.latest, self.weekly})
        for label in content.TOPICS.values():
            self.assertIn(f"## {label}", markdown)
        self.assertIn("https://example.test/original", markdown)
        self.assertIn("docs/build-log.md", markdown)

    def test_noninteractive_or_declined_run_cannot_call_model(self):
        self.terminal.return_value = False
        self.assertEqual(self.invoke()[0], 1)
        self.confirm.assert_not_called()
        self.terminal.return_value = True
        self.confirm.return_value = "no"
        self.assertEqual(self.invoke()[0], 0)
        self.transport.assert_not_called()
        self.assertFalse(self.output.exists())

    def test_yes_generates_drafts_without_interaction(self):
        self.terminal.return_value = False
        self.write_note("idea.md", "海外一手笔记")
        status, stdout = self.invoke("--yes")
        self.assertEqual(status, 0)
        self.terminal.assert_not_called()
        self.confirm.assert_not_called()
        self.gate.assert_called_once()
        self.transport.assert_called_once()
        for path in (self.weekly, self.latest):
            self.assertTrue(path.is_file())
            self.assertIn(str(path), stdout.splitlines())

    def test_missing_key_or_no_material_skips_generation(self):
        with patch.dict(os.environ, {}, clear=True):
            self.assertEqual(self.invoke()[0], 0)
        self.log.unlink()
        self.assertEqual(self.invoke()[0], 0)
        self.transport.assert_not_called()
        self.assertFalse(self.output.exists())

    def test_errors_preserve_previous_drafts_and_do_not_print_key(self):
        self.output.mkdir(parents=True)
        self.latest.write_text("previous", encoding="utf-8")
        self.gate.side_effect = RuntimeError(KEY)
        status, stdout = self.invoke()
        self.assertEqual(status, 1)
        self.assertNotIn(KEY, stdout)
        self.transport.assert_not_called()
        self.gate.side_effect = None
        self.transport.side_effect = OSError(KEY)
        status, stdout = self.invoke()
        self.assertEqual(status, 1)
        self.assertNotIn(KEY, stdout)
        self.transport.side_effect = self.mock_qwen
        self.returned_drafts = {"drafts": []}
        self.assertEqual(self.invoke()[0], 1)
        self.assertEqual(self.latest.read_text(encoding="utf-8"), "previous")
        self.assertFalse(self.weekly.exists())

    def test_render_rejects_overlong_copy_fabricated_source_and_missing_question(self):
        materials = {"frontier": [], "practice": []}
        for field, bad in (("titles", ["字" * 21, "短标题"]), ("cover", "字" * 16),
                           ("outline", "字" * 300 + "？"), ("outline", "没有互动问题。"),
                           ("source_ids", ["A99"])):
            with self.subTest(field=field, bad=bad):
                result = response_for(materials)
                result["drafts"][0][field] = bad
                with self.assertRaises(ValueError):
                    content.render_drafts(result, materials, KEY)
