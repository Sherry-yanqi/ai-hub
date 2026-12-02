"""Dashboard update log: real build-log entries and ledger counts only."""

import json
from pathlib import Path
import shutil
import subprocess
import unittest


ROOT = Path(__file__).resolve().parents[1]
NODE = shutil.which("node")
DASHBOARD = ROOT / "dashboard.html"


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
        self.assertEqual([note["date"] for note in notes], ["2026-11-30", "2026-11-30"])
        self.assertEqual([note["title"] for note in notes], [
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
