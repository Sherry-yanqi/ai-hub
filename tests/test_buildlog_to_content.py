from contextlib import redirect_stdout
import importlib.util
import io
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from scripts import qwen_curate

ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location("buildlog_to_content", ROOT / "ops/scripts/buildlog_to_content.py")
content = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(content)

DRAFTS = {"drafts": [{
    "titles": ["Atom 接入复盘", "如何减少网页列表滞后", "一份轻量抓取记录"],
    "opening": "网页列表更新滞后，近期条目难以筛选。",
    "solution_points": ["使用结构化 Atom 数据", "保留原始时间字段"],
    "pitfall_quote": "判断是不是新论文，先看提交时间。",
    "images": ["查询参数截图，遮挡所有凭证。"],
}]}


class BuildlogContentTests(unittest.TestCase):
    def setUp(self):
        workspace = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.log = workspace / "build-log.md"
        self.log.write_text(
            "# 搭建日记\n\n### 2026-11-30｜最新记录\n- 最新验证\n\n"
            "### 2026-11-28｜较早记录\n- 较早验证\n\n"
            "### 2026-11-29｜中间记录\n- 中间验证\n",
            encoding="utf-8",
        )
        self.output = workspace / "outputs/content_drafts/latest_drafts.md"
        self.enterContext(patch.object(content, "BUILD_LOG", self.log))
        self.enterContext(patch.dict(os.environ, {"DASHSCOPE_API_KEY": "synthetic-draft-key"}, clear=True))
        self.model = self.enterContext(patch.object(qwen_curate, "call_llm_json", return_value=DRAFTS))

    def invoke(self, *args):
        output = io.StringIO()
        with redirect_stdout(output):
            status = content.main(["--output", str(self.output), *args])
        return status, output.getvalue()

    def test_parse_repository_build_log_and_limit_prompt_to_recent_entries(self):
        parsed = content.parse_entries((ROOT / "docs/build-log.md").read_text(encoding="utf-8"))
        self.assertTrue(any("搭建日记转自媒体选题草稿" in entry for entry in parsed))
        self.assertEqual(self.invoke("--limit", "2")[0], 0)
        prompt = json.loads(self.model.call_args.args[0][1]["content"])
        entries = prompt["build_log_entries"]
        self.assertEqual(len(entries), 2)
        self.assertIn("最新记录", entries[0])
        self.assertIn("中间记录", entries[1])
        self.assertNotIn("较早记录", "\n".join(entries))

    def test_dry_run_has_no_network_or_disk_write(self):
        with patch.object(content, "request_drafts") as request, patch.object(content, "write_drafts") as write:
            status, output = self.invoke("--limit", "1", "--dry-run")
        self.assertEqual(status, 0)
        self.assertIn("解析到 3 条记录，本次选取 1 条", output)
        self.assertIn(str(self.output), output)
        self.assertFalse(self.output.parent.exists())
        request.assert_not_called()
        write.assert_not_called()
        self.model.assert_not_called()

    def test_missing_key_skips_without_network_or_disk_write(self):
        with patch.dict(os.environ, {}, clear=True):
            status, output = self.invoke()
        self.assertEqual(status, 0)
        self.assertIn("跳过", output)
        self.assertFalse(self.output.parent.exists())
        self.model.assert_not_called()

    def test_mock_response_is_written_atomically_to_requested_path(self):
        with patch.dict(os.environ, {"DASHSCOPE_BASE_URL": "https://example.test/v1"}):
            with patch.object(content.os, "replace", wraps=os.replace) as replace:
                status, _ = self.invoke()
        self.assertEqual(status, 0)
        self.assertEqual(self.model.call_args.args[2:4], ("https://example.test/v1", "qwen-plus"))
        temporary, target = replace.call_args.args
        self.assertEqual((temporary.parent, target), (self.output.parent, self.output))
        markdown = self.output.read_text(encoding="utf-8")
        for heading in ("备选标题", "受众痛点开场", "核心解法要点", "真实避坑金句", "建议配图清单"):
            self.assertIn("### " + heading, markdown)
        self.assertIn("3. 一份轻量抓取记录", markdown)
        self.assertEqual(list(self.output.parent.iterdir()), [self.output])

    def test_request_error_does_not_print_key_or_replace_previous_draft(self):
        self.output.parent.mkdir(parents=True)
        self.output.write_text("previous", encoding="utf-8")
        self.model.side_effect = OSError("synthetic-draft-key")
        status, output = self.invoke()
        self.assertEqual(status, 1)
        self.assertNotIn("synthetic-draft-key", output)
        self.assertEqual(self.output.read_text(encoding="utf-8"), "previous")
