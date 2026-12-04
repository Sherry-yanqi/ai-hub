"""Dashboard update log: real build-log entries and ledger counts only."""

import json
from pathlib import Path
import shutil
import subprocess
import unittest


ROOT = Path(__file__).resolve().parents[1]
NODE = shutil.which("node")
DASHBOARD = ROOT / "dashboard-legacy.html"


def block(html, start_marker, end_marker):
    start = html.index(start_marker)
    start = html.index("\n", start) + 1
    end = html.index(end_marker, start)
    return html[start:end]


@unittest.skipUnless(NODE, "Node is needed to parse the dashboard update log")
class DashboardUpdateLogTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        html = DASHBOARD.read_text(encoding="utf-8")
        cls.script = block(html, "/* --- Update log (tested) --- */", "/* --- End update log --- */")

    def evaluate(self, expression, payload=None):
        script = self.script + """
        const fs = require('node:fs');
        const input = JSON.parse(fs.readFileSync(0, 'utf8'));
        try {
          console.log(JSON.stringify(""" + expression + """));
        } catch (error) {
          console.log(JSON.stringify({ error: String(error && error.message || error) }));
        }
        """
        completed = subprocess.run(
            [NODE, "-e", script],
            input=json.dumps(payload),
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=10,
        )
        self.assertEqual(completed.returncode, 0, completed.stderr)
        result = json.loads(completed.stdout)
        if isinstance(result, dict):
            self.assertNotIn("error", result)
        return result

    def test_real_build_log_entries_are_dated_notes_not_deploys(self):
        markdown = (ROOT / "docs/build-log.md").read_text(encoding="utf-8")
        notes = self.evaluate("parseBuildLog(input)", markdown)
        self.assertEqual([note["date"] for note in notes], [
            "2026-12-04", "2026-12-04", "2026-12-02", "2026-12-02", "2026-12-02", "2026-11-30", "2026-11-30",
        ])
        self.assertEqual([note["title"] for note in notes], [
            "决策页四格、行动清单与方法回测口径",
            "海外交卷卡片展示全文并内联来源链接",
            "驾驶舱实时架构简报与仓库介绍",
            "架构页自动汇总与仓库介绍增强",
            "待审队列容量、超时拒收与传送暂存",
            "搭建日记转自媒体选题草稿",
            "接入 arXiv 官方 Atom API",
        ])
        self.assertTrue(all(note["source"] == "build-log" for note in notes))
        self.assertTrue(all(note["problem"] and note["change"] and note["check"] for note in notes))
        encoded = json.dumps(notes, ensure_ascii=False)
        self.assertNotIn("已部署", encoded)
        self.assertNotIn("已上线", encoded)
        self.assertNotIn("已合并", encoded)

    def test_parser_ignores_undated_text_and_deploy_counts_drop_free_text(self):
        notes = self.evaluate("parseBuildLog(input)", (
            "没有日期的段落\n"
            "### 已上线的想象\n"
            "### 2026-12-01｜真实一条\n"
            "- 问题：只此一条\n"
            "- 改动：改了记录\n"
            "- 验证：看得到日期\n"
        ))
        self.assertEqual(len(notes), 1)
        self.assertEqual(notes[0]["title"], "真实一条")
        self.assertNotIn("已上线", json.dumps(notes, ensure_ascii=False))
        view = self.evaluate("updateLogView(input.notes, input.ledger)", {
            "notes": notes,
            "ledger": {
                "enabled": True,
                "rows": [
                    {
                        "moduleCode": "webhook",
                        "channel": "webhook",
                        "taskType": "deploy",
                        "taskCount": 1,
                        "runCount": 2,
                        "failureRate": 0.5,
                        "note": "/tmp/secret",
                        "log_tail": "SECRET_LOG",
                    },
                    {
                        "moduleCode": "status",
                        "channel": "manual",
                        "taskType": "query",
                        "taskCount": 4,
                        "runCount": 4,
                        "failureRate": 0,
                    },
                ],
            },
        })
        self.assertEqual(view["ledgerEnabled"], True)
        self.assertEqual(view["deployments"], [{
            "moduleCode": "webhook",
            "channel": "webhook",
            "taskCount": 1,
            "runCount": 2,
            "failureRate": 0.5,
        }])
        encoded = json.dumps(view, ensure_ascii=False)
        self.assertNotIn("SECRET_LOG", encoded)
        self.assertNotIn("/tmp/secret", encoded)
        self.assertNotIn("query", encoded)
        disabled = self.evaluate("updateLogView([], input)", {"enabled": False, "rows": view["deployments"]})
        self.assertEqual(disabled["deployments"], [])
        self.assertEqual(disabled["ledgerEnabled"], False)


@unittest.skipUnless(NODE, "Node is needed to build the follow-up prompt")
class DashboardFollowUpTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        html = DASHBOARD.read_text(encoding="utf-8")
        cls.html = html
        cls.script = block(html, "/* --- Follow-up prompt (tested) --- */", "/* --- End follow-up prompt --- */")

    def evaluate(self, expression, payload=None):
        script = self.script + """
        const fs = require('node:fs');
        const input = JSON.parse(fs.readFileSync(0, 'utf8'));
        try {
          console.log(JSON.stringify(""" + expression + """));
        } catch (error) {
          console.log(JSON.stringify({ error: String(error && error.message || error) }));
        }
        """
        completed = subprocess.run(
            [NODE, "-e", script],
            input=json.dumps(payload),
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=10,
        )
        self.assertEqual(completed.returncode, 0, completed.stderr)
        result = json.loads(completed.stdout)
        if isinstance(result, dict):
            self.assertNotIn("error", result)
        return result

    def test_prompt_keeps_public_fields_and_drops_secrets(self):
        prompt = self.evaluate("jarvisPrompt(input)", {
            "type": "情报",
            "title": "示例项目",
            "id": "https://github.com/example/demo/blob/main/README.md?token=secret",
            "module": "ai-hub",
            "version": "2026-12-02T03:06:42+00:00",
            "context": "公开说明。预期年化 12%。日志 log_tail: SECRET_LOG 路径 /home/lixianrui/vault/secret sk-abcdefghij",
        })
        self.assertIn("【驾驶舱追问】", prompt)
        self.assertIn("类型：情报", prompt)
        self.assertIn("条目：示例项目", prompt)
        self.assertIn("仓库：example/demo", prompt)
        self.assertIn("版本：2026-12-02T03:06:42+00:00", prompt)
        self.assertIn("☐ 风险与验证办法", prompt)
        self.assertIn("☐ 自由输入：", prompt)
        self.assertNotIn("SECRET_LOG", prompt)
        self.assertNotIn("/home/", prompt)
        self.assertNotIn("sk-", prompt)
        self.assertNotIn("预期年化", prompt)
        self.assertNotIn("token=", prompt)
        self.assertNotIn("webhook", prompt.lower())
        leaked = self.evaluate("jarvisPrompt(input)", {
            "type": "运维",
            "title": "探针",
            "id": "http://127.0.0.1/admin",
            "module": "/tmp/secret",
            "repo": "../secret",
            "version": "not-a-time",
            "context": "端点 http://127.0.0.1/admin",
        })
        self.assertIn("ID：unknown", leaked)
        self.assertIn("模块：ai-hub", leaked)
        self.assertIn("版本：unknown", leaked)
        self.assertNotIn("127.0.0.1", leaked)
        self.assertNotIn("../secret", leaked)
        self.assertNotIn("仓库：", leaked)

    def test_buttons_do_not_copy_ops_endpoints_or_task_prompts(self):
        html = self.html
        self.assertIn("问贾维斯", html)
        self.assertIn('id="copy-fallback"', html)
        service = html[html.index("const serviceStatus"):html.index("const tr = el('tr'")]
        self.assertNotIn("svc.endpoint", service)
        self.assertNotIn("svc.detail", service)
        roadmap = html[html.index("type: '任务'"):html.index("type: '任务'") + 240]
        self.assertIn("context: t.detail", roadmap)
        self.assertNotIn("t.prompt", roadmap)
        digest = (ROOT / "scripts/qwen_curate.py").read_text(encoding="utf-8")
        self.assertNotIn("微信追问技巧", digest)


@unittest.skipUnless(NODE, "Node is needed to build value tags")
class DashboardValueTagTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        html = DASHBOARD.read_text(encoding="utf-8")
        cls.html = html
        cls.script = block(html, "/* --- Value tag (tested) --- */", "/* --- End value tag --- */")

    def evaluate(self, expression, payload=None):
        script = self.script + """
        const fs = require('node:fs');
        const input = JSON.parse(fs.readFileSync(0, 'utf8'));
        try {
          console.log(JSON.stringify(""" + expression + """));
        } catch (error) {
          console.log(JSON.stringify({ error: String(error && error.message || error) }));
        }
        """
        completed = subprocess.run(
            [NODE, "-e", script],
            input=json.dumps(payload),
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=10,
        )
        self.assertEqual(completed.returncode, 0, completed.stderr)
        result = json.loads(completed.stdout)
        if isinstance(result, dict):
            self.assertNotIn("error", result)
        return result

    def test_value_tag_replaces_unverified_expected_return(self):
        kept = self.evaluate("omitExpectedReturn(input)", "它在做解析。预期年化 20%。下一步看 README。")
        self.assertEqual(kept, "它在做解析。下一步看 README。")
        self.assertNotIn("20", kept)
        tag = self.evaluate("valueTag('情报', input)", {
            "arch_fit": "建议纳入体系",
            "arch_target": "ai-hub / 技能流水线",
            "arch_empowerment": "预期年化 20%，接入后收益明显。",
        })
        encoded = json.dumps(tag, ensure_ascii=False)
        self.assertEqual(tag["label"], "建议纳入体系 · ai-hub / 技能流水线")
        self.assertIn("README", tag["verify"])
        self.assertNotIn("预期", encoded)
        self.assertNotIn("%", encoded)
        self.assertNotIn("20", encoded)
        unknown = self.evaluate("valueTag('情报', input)", {"arch_fit": "预期年化 8%"})
        self.assertEqual(unknown["label"], "待核对")
        self.assertNotIn("%", json.dumps(unknown, ensure_ascii=False))
        sector = self.evaluate("valueTag('板块', {})", None)
        self.assertEqual(sector["label"], "历史回溯，不构成预期")
        self.assertNotIn("预期年化", sector["verify"])

    def test_intel_detail_does_not_render_empowerment_as_fact(self):
        html = self.html
        start = html.index("const title = item.cn_title")
        body = html[start:html.index("const mark = state.marks", start)]
        self.assertNotIn("arch_empowerment", body)
        self.assertIn("价值标签", body)
        self.assertIn("omitExpectedReturn", body)
        prompt = (ROOT / "scripts/qwen_curate.py").read_text(encoding="utf-8")
        self.assertNotIn("及预期收益", prompt)
        self.assertIn("不要写预期收益", prompt)
        self.assertIn("一步可执行的验证办法", prompt)
