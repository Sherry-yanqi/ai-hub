"""指挥官简报只读工单登记和脱敏简报，不读原始地图、计划、队列或日志。"""

import json
import sys
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

import cockpit_v2  # noqa: E402

UTC = timezone.utc
NOW = datetime(2026, 12, 7, 2, 0, tzinfo=UTC)


def make_dash(case):
    tmp = Path(tempfile.mkdtemp(prefix="commander_"))
    case.addCleanup(__import__("shutil").rmtree, tmp, ignore_errors=True)
    root = tmp / "repo"
    vault = tmp / "vault"
    (root / "docs").mkdir(parents=True)
    (root / "outputs").mkdir(parents=True)
    (vault / "outputs").mkdir(parents=True)
    (root / "docs" / "ops-map.md").write_text("SENTINEL_OPS_MAP_RAW 操作地图原文\n", encoding="utf-8")
    (root / "docs" / "system-upgrade-plan.md").write_text("SENTINEL_PLAN_RAW 升级计划原文\n", encoding="utf-8")
    (vault / "outputs" / "review_queue.json").write_text('{"items":["SENTINEL_QUEUE_RAW"]}\n', encoding="utf-8")
    (vault / "logs").mkdir()
    (vault / "logs" / "error.log").write_text("SENTINEL_ERROR_RAW\n", encoding="utf-8")

    def read(source):
        raise AssertionError(source)

    return __import__("types").SimpleNamespace(
        root=root,
        vault=vault,
        read=read,
        ledger_path=None,
        github=None,
        startup_identity={},
    )


def write_json(path: Path, payload: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")


class CommanderSourceTests(unittest.TestCase):
    def test_missing_sources_are_unmeasured_and_raw_files_stay_out(self):
        dash = make_dash(self)
        payload = cockpit_v2.build("commander", dash, NOW)
        text = json.dumps(payload, ensure_ascii=False)
        self.assertNotIn("SENTINEL_OPS_MAP_RAW", text)
        self.assertNotIn("SENTINEL_PLAN_RAW", text)
        self.assertNotIn("SENTINEL_QUEUE_RAW", text)
        self.assertNotIn("SENTINEL_ERROR_RAW", text)
        self.assertEqual(payload["human_check"], "未完成")
        self.assertEqual(payload["inclusions"], {
            "ops_map": "缺测",
            "upgrade_plan": "缺测",
            "queue_stats": "缺测",
            "error_summary": "缺测",
        })
        self.assertEqual(payload["gates"]["human_review"], "未通过")
        self.assertIsNone(payload["gates"]["dropped_unreviewed"])
        self.assertEqual(payload["gates"]["script_redaction"], "已执行")
        self.assertIn("outputs/ticket_register.json", payload["source_note"])
        self.assertIn("outputs/redacted_briefings.json", payload["source_note"])
        self.assertIn("缺测", payload["markdown"])
        self.assertIn("未完成", payload["markdown"])

    def test_only_reviewed_inclusions_and_redacted_briefings_are_shown(self):
        dash = make_dash(self)
        write_json(Path(dash.vault) / "outputs" / "ticket_register.json", {
            "schema": "ticket_register_v1",
            "generated_at": "2026-12-07T01:00:00+00:00",
            "status_as_of": "2026-12-07T01:30:00+00:00",
            "human_check": "已完成",
            "source_observed_at": {"登记": "2026-12-07T01:10:00+00:00"},
            "evidence_index": [{"label": "工单索引", "ref": "outputs/ticket_register.json"}, {"label": "绝对路径", "ref": "/home/example/vault/secret"}],
            "pending_and_forbidden": ["等待批准", "余额 100 不得出现"],
            "next_steps_and_gaps": ["补人工登录核看"],
            "tickets": [{"id": "T-1", "status": "open", "title": "核对页面入口"}],
            "reviewed_inclusions": {
                "ops_map": {"reviewed": True, "text": "已审定的地图摘要"},
                "upgrade_plan": {"reviewed": False, "text": "SENTINEL_UNREVIEWED_PLAN"},
                "queue_stats": {"reviewed": True, "text": "已审定的队列摘要"},
            },
        })
        write_json(Path(dash.vault) / "outputs" / "redacted_briefings.json", {
            "schema": "redacted_briefings_v1",
            "items": [
                {
                    "script_redacted": False,
                    "human_reviewed": True,
                    "ticket_status_note": "SENTINEL_BRIEF_UNSCANNED",
                    "reviewed_inclusions": {"error_summary": {"reviewed": True, "text": "SENTINEL_ERROR_FROM_UNSCANNED"}},
                },
                {
                    "script_redacted": True,
                    "human_reviewed": False,
                    "ticket_status_note": "SENTINEL_BRIEF_UNREVIEWED",
                    "pending_and_forbidden": ["SENTINEL_BRIEF_UNREVIEWED"],
                },
                {
                    "script_redacted": True,
                    "human_reviewed": True,
                    "generated_at": "2026-12-07T01:20:00+00:00",
                    "status_as_of": "2026-12-07T01:40:00+00:00",
                    "ticket_status_note": "简报侧工单仍打开",
                    "next_steps_and_gaps": ["卡号 6222021234567890123 不得保留"],
                    "reviewed_inclusions": {
                        "error_summary": {"reviewed": True, "text": "已审定的报错摘要"},
                        "upgrade_plan": {"reviewed": True, "text": "主机 /home/example/secret 不得出现"},
                    },
                },
            ],
        })
        payload = cockpit_v2.build("commander", dash, NOW)
        text = json.dumps(payload, ensure_ascii=False)
        self.assertEqual(payload["human_check"], "未完成")
        self.assertNotIn("已完成", payload["human_check"])
        self.assertIn("已审定的地图摘要", text)
        self.assertIn("已审定的报错摘要", text)
        self.assertIn("已审定的队列摘要", text)
        self.assertEqual(payload["inclusions"]["upgrade_plan"], "缺测")
        self.assertNotIn("SENTINEL_UNREVIEWED_PLAN", text)
        self.assertNotIn("SENTINEL_BRIEF_UNSCANNED", text)
        self.assertNotIn("SENTINEL_BRIEF_UNREVIEWED", text)
        self.assertNotIn("SENTINEL_ERROR_FROM_UNSCANNED", text)
        self.assertNotIn("SENTINEL_OPS_MAP_RAW", text)
        self.assertNotIn("SENTINEL_PLAN_RAW", text)
        self.assertNotIn("SENTINEL_QUEUE_RAW", text)
        self.assertNotIn("SENTINEL_ERROR_RAW", text)
        self.assertNotIn("已完成", text)
        self.assertNotIn("/home/", text)
        self.assertNotIn("6222021234567890123", text)
        self.assertNotIn("余额 100", text)
        self.assertEqual(payload["gates"]["script_redaction"], "已执行")
        self.assertEqual(payload["gates"]["human_review"], "已通过")
        self.assertEqual(payload["gates"]["dropped_unreviewed"], 2)
        self.assertEqual(payload["status_as_of"], "2026-12-07T01:40:00+00:00")
        self.assertEqual(payload["tickets"][0]["id"], "T-1")
        refs = [item["ref"] for item in payload["evidence_index"]]
        self.assertIn("outputs/ticket_register.json", refs)
        self.assertNotIn("/home/example/vault/secret", refs)
        self.assertIn("简报侧工单仍打开", payload["ticket_notes"])
        self.assertIn("已审定的地图摘要", payload["markdown"])
        self.assertIn("未完成", payload["markdown"])

    def test_symlink_register_is_not_read(self):
        dash = make_dash(self)
        outside = Path(dash.root) / "outside.json"
        outside.write_text(json.dumps({
            "schema": "ticket_register_v1",
            "tickets": [{"id": "T-9", "status": "open", "title": "SENTINEL_SYMLINK"}],
        }), encoding="utf-8")
        link = Path(dash.vault) / "outputs" / "ticket_register.json"
        link.symlink_to(outside)
        payload = cockpit_v2.build("commander", dash, NOW)
        self.assertNotIn("SENTINEL_SYMLINK", json.dumps(payload, ensure_ascii=False))
        self.assertEqual(payload["tickets"], [])


    def test_commander_base_fallback_shows_tickets_without_register_json(self):
        dash = make_dash(self)
        base = Path(dash.vault) / "commander-base"
        (base / "tickets").mkdir(parents=True)
        (base / "tickets" / "TICKET-REGISTER.md").write_text(
            "\n".join([
                "状态：测试",
                "",
                "| 编号 | 标题 | 优先级 | 状态 | 责任人 | 授权 | 下一步 | 证据 |",
                "|---|---|---|---|---|---|---|---|",
                "| REQ-20261207-001 | 决策前核对试点 | P1 | 待验收 | 贾维斯 | 授权 | 待补证 | PILOT-01 |",
                "| REQ-20261207-002 | 例行运行复核试点 | P1 | 待验收 | 贾维斯 | 授权 | 待取证 | PILOT-02 |",
                "",
            ]),
            encoding="utf-8",
        )
        payload = cockpit_v2.build("commander", dash, NOW)
        ids = [t["id"] for t in payload["tickets"]]
        self.assertIn("REQ-20261207-001", ids)
        self.assertIn("REQ-20261207-002", ids)
        self.assertEqual(payload["human_check"], "未完成")
        self.assertEqual(payload["gates"]["human_review"], "未通过")
        self.assertEqual(payload["inclusions"]["ops_map"], "缺测")


if __name__ == "__main__":
    unittest.main()