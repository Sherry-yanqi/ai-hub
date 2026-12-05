
"""固定执行流程（playbook）单测。

覆盖：配置完整性与校验、关键词分类、搜索默认 none、未命中走 new_problem、
research 的未核到/未知标注与降级阶梯、无密钥类字段、
quota_provider_registry.json 中 auto_routing.enabled 保持 false。
"""

from __future__ import annotations

import copy
import json
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path

from scripts import command_playbook

ROOT = Path(__file__).resolve().parents[1]
PLAYBOOKS_PATH = ROOT / "config" / "command_playbooks.json"
REGISTRY_PATH = ROOT / "config" / "quota_provider_registry.json"


def _collect_keys(node, out):
    if isinstance(node, dict):
        for k, v in node.items():
            out.add(k)
            _collect_keys(v, out)
    elif isinstance(node, list):
        for item in node:
            _collect_keys(item, out)


class PlaybookConfigIntegrityTests(unittest.TestCase):
    """配置完整性与结构校验。"""

    def setUp(self):
        # load_playbooks 内置校验，违规会抛 ValueError
        self.config = command_playbook.load_playbooks(PLAYBOOKS_PATH)

    def test_load_validation_passes_and_default_is_new_problem(self):
        self.assertEqual(self.config["default_playbook"], "new_problem")
        self.assertIn("new_problem", self.config["playbooks"])

    def test_every_step_has_valid_on_failure_and_evidence(self):
        for pb_id, pb in self.config["playbooks"].items():
            self.assertTrue(pb["steps"], pb_id)
            for step in pb["steps"]:
                self.assertIn("on_failure", step, f"{pb_id}.{step.get('id')}")
                self.assertIn(step["on_failure"], command_playbook.ALLOWED_ON_FAILURE)
                self.assertIn("evidence", step, f"{pb_id}.{step.get('id')}")

    def test_config_has_no_secret_keys(self):
        raw = json.loads(PLAYBOOKS_PATH.read_text(encoding="utf-8"))
        banned = {
            "api_key", "apiKey", "token", "password",
            "secret", "authorization", "private_key",
        }
        keys = set()
        _collect_keys(raw, keys)
        self.assertTrue(keys.isdisjoint(banned), f"发现违禁键: {keys & banned}")

    def test_auto_routing_stays_disabled_in_registry(self):
        registry = json.loads(REGISTRY_PATH.read_text(encoding="utf-8"))
        auto = registry.get("auto_routing", {})
        self.assertFalse(auto.get("enabled"))

    def test_global_rules_search_default_none(self):
        self.assertEqual(self.config["global_rules"]["search_default"], "none")

    def test_invalid_match_type_rejected(self):
        cfg = copy.deepcopy(self.config)
        cfg["classify_rules"][0]["match"] = "bogus"
        with tempfile.TemporaryDirectory() as td:
            bad_path = Path(td) / "playbooks.json"
            bad_path.write_text(json.dumps(cfg, ensure_ascii=False), encoding="utf-8")
            with self.assertRaises(ValueError):
                command_playbook.load_playbooks(bad_path)


class ClassifyKeywordTests(unittest.TestCase):
    """分类规则关键词与顺序。"""

    def setUp(self):
        self.config = command_playbook.load_playbooks(PLAYBOOKS_PATH)

    def _classify(self, text):
        return command_playbook.classify(text, config=self.config)

    def test_research_keywords(self):
        for text in ("调研一下新能源", "查一下公开数据", "research the market"):
            self.assertEqual(self._classify(text)["playbook"], "research", text)

    def test_code_change_keywords(self):
        for text in ("改代码实现功能", "提个PR", "修复空指针"):
            self.assertEqual(self._classify(text)["playbook"], "code_change", text)

    def test_deploy_keywords(self):
        for text in ("部署新版本", "上线", "重启服务"):
            self.assertEqual(self._classify(text)["playbook"], "deploy", text)

    def test_review_keywords(self):
        for text in ("审阅这份改动", "评审方案", "review this diff"):
            self.assertEqual(self._classify(text)["playbook"], "review", text)

    def test_quota_keywords(self):
        for text in ("余量还有多少", "额度够用吗", "quota check"):
            self.assertEqual(self._classify(text)["playbook"], "quota", text)

    def test_ops_readonly_keywords(self):
        for text in ("核查服务", "检查磁盘", "看看状态"):
            self.assertEqual(self._classify(text)["playbook"], "ops_readonly", text)

    def test_ops_readonly_priority_over_research_lookup(self):
        # 「停机检查一下状态」含子串「查一下」，但 检查/状态 类只读意图优先于 research
        self.assertEqual(self._classify("停机检查一下状态")["playbook"], "ops_readonly")
        # 明确「调研」意图不受影响
        self.assertEqual(self._classify("调研一下港股")["playbook"], "research")

    def test_journal_keywords(self):
        for text in ("记录本次操作", "写周报"):
            self.assertEqual(self._classify(text)["playbook"], "journal", text)

    def test_stop_keyword_takes_precedence(self):
        self.assertEqual(self._classify("停")["playbook"], "stop")
        # 「停止部署」含部署关键词，但停止优先
        self.assertEqual(self._classify("停止部署")["playbook"], "stop")

    def test_unmatched_goes_new_problem(self):
        result = self._classify("随便聊聊别的")
        self.assertEqual(result["playbook"], "new_problem")
        self.assertIsNone(result["matched_rule"])
        self.assertEqual(result["routing"]["decision"], "ask_human")
        self.assertEqual(result["routing"]["exit_code"], 4)

    def test_empty_text_goes_new_problem(self):
        self.assertEqual(self._classify("")["playbook"], "new_problem")

    def test_result_shape(self):
        result = self._classify("调研一下")
        for key in ("playbook", "matched_rule", "task_type", "search", "routing", "steps"):
            self.assertIn(key, result)
        self.assertEqual(result["task_type"], "research")
        self.assertEqual(result["matched_rule"], "research")


class StopCommandMatchTests(unittest.TestCase):
    """停止命令按去空白/标点后的 exact/prefix 判定；停机检查/停车场不得误判。"""

    def setUp(self):
        self.config = command_playbook.load_playbooks(PLAYBOOKS_PATH)

    def _playbook(self, text):
        return command_playbook.classify(text, config=self.config)["playbook"]

    def test_exact_stop_commands(self):
        for text in ("停", "停止", "先停", "停下", "暂停"):
            self.assertEqual(self._playbook(text), "stop", text)

    def test_exact_stop_with_whitespace_and_punctuation(self):
        for text in (" 停 ", "停！", "，停止。", "先停？"):
            self.assertEqual(self._playbook(text), "stop", text)

    def test_prefix_stop_commands(self):
        for text in ("停止部署", "先停，后面的事以后再说"):
            self.assertEqual(self._playbook(text), "stop", text)

    def test_ting_prefix_words_not_misjudged(self):
        # 「停」是其他词的前缀时不得劫持
        self.assertEqual(self._playbook("停机检查"), "ops_readonly")
        self.assertEqual(self._playbook("停车场"), "new_problem")


class SearchStrategyTests(unittest.TestCase):
    """搜索默认 none；命令要求不搜索时必须 none。"""

    def setUp(self):
        self.config = command_playbook.load_playbooks(PLAYBOOKS_PATH)

    def test_non_research_playbook_search_is_none(self):
        result = command_playbook.classify("部署新版本", config=self.config)
        self.assertEqual(result["search"], "none")

    def test_research_explicit_no_search_is_none(self):
        result = command_playbook.classify("调研一下，不搜索", config=self.config)
        self.assertEqual(result["playbook"], "research")
        self.assertEqual(result["search"], "none")

    def test_research_without_search_keyword_defaults_none(self):
        result = command_playbook.classify("调研一下", config=self.config)
        self.assertEqual(result["search"], "none")

    def test_research_explicit_no_search_synonyms_all_none(self):
        for text in ("调研一下，不要搜索", "调研一下，无需搜索", "调研一下，不联网"):
            result = command_playbook.classify(text, config=self.config)
            self.assertEqual(result["playbook"], "research", text)
            self.assertEqual(result["search"], "none", text)


class ResearchPlaybookTests(unittest.TestCase):
    """research 必须含未核到/未知标注与降级阶梯。"""

    def setUp(self):
        self.config = command_playbook.load_playbooks(PLAYBOOKS_PATH)
        self.pb = self.config["playbooks"]["research"]

    def test_unknown_labels_present(self):
        for label in ("未核到", "未知"):
            self.assertIn(label, self.pb["unknown_labels"])

    def test_degrade_ladder_present(self):
        self.assertIsInstance(self.pb["degrade_ladder"], list)
        self.assertTrue(self.pb["degrade_ladder"])

    def test_steps_mention_unknown_labels_and_no_fabrication(self):
        blob = json.dumps(self.pb, ensure_ascii=False)
        self.assertIn("未核到", blob)
        self.assertIn("未知", blob)
        self.assertIn("不补写", blob)

    def test_qwen_summarize_gate_stop_fallback_degrades_first(self):
        # M1 三处一致：gate 对缺测/快照过期返回 stop（保守），
        # playbook 层先按 degrade_ladder 降级标未知，再 ask_human
        step = next(s for s in self.pb["steps"] if s["id"] == "qwen_summarize")
        self.assertEqual(step["on_failure"], "ask_human")
        self.assertIn("degrade_ladder", step["fallback"])
        self.assertIn("未知", step["fallback"])
        self.assertIn("ask_human", step["fallback"])


class ClassifyRoutingGateTests(unittest.TestCase):
    """classify 内联的 model_routing.gate 门禁。"""

    def setUp(self):
        self.config = command_playbook.load_playbooks(PLAYBOOKS_PATH)
        self.now = datetime(2026, 12, 5, 2, 0, tzinfo=timezone.utc)

    def test_research_without_ledger_missing_data_stop(self):
        result = command_playbook.classify("调研一下", config=self.config, now=self.now)
        self.assertEqual(result["routing"]["decision"], "stop")
        self.assertEqual(result["routing"]["exit_code"], 3)
        # 缺测是保守停（不是额度耗尽），reason 必须体现缺测
        self.assertIn("缺测", result["routing"]["reason"])

    def test_research_with_fresh_ledger_proceed(self):
        ledger = {
            "qwen_token_plan": {
                "used_percent": 10,
                "balance": None,
                "observed_at": "2026-12-05T01:00:00+00:00",
            }
        }
        result = command_playbook.classify(
            "调研一下", config=self.config, ledger=ledger, now=self.now
        )
        self.assertEqual(result["routing"]["decision"], "proceed")
        self.assertEqual(result["routing"]["exit_code"], 0)

    def test_research_with_stale_ledger_unknown(self):
        ledger = {
            "qwen_token_plan": {
                "used_percent": 10,
                "balance": None,
                "observed_at": "2026-11-01T00:00:00+00:00",
            }
        }
        result = command_playbook.classify(
            "调研一下", config=self.config, ledger=ledger, now=self.now
        )
        self.assertEqual(result["routing"]["decision"], "stop")
        self.assertIn("快照过期", result["routing"]["reason"])

    def test_review_without_confirm_ask_human(self):
        result = command_playbook.classify("审阅这份改动", config=self.config)
        self.assertEqual(result["routing"]["decision"], "ask_human")
        self.assertEqual(result["routing"]["exit_code"], 4)

    def test_stop_playbook_routing_marker(self):
        result = command_playbook.classify("停止", config=self.config)
        self.assertEqual(result["playbook"], "stop")
        self.assertEqual(result["routing"]["decision"], "stop")
        self.assertEqual(result["routing"]["exit_code"], 3)

    def test_ops_readonly_proceed_without_ledger(self):
        # 本地脚本出口（local_script）不消耗模型额度，豁免额度门禁
        # （见 docs/command-playbooks.md 的 gate 决策说明）；缺测只影响模型出口
        result = command_playbook.classify("核查服务", config=self.config)
        self.assertEqual(result["routing"]["decision"], "proceed")
        self.assertEqual(result["routing"]["exit_code"], 0)


class RoutingDecisionConfigTests(unittest.TestCase):
    """task_type 为 null 的 playbook 必须显式声明 routing_decision；classify 读该字段。"""

    def setUp(self):
        self.config = command_playbook.load_playbooks(PLAYBOOKS_PATH)

    def test_null_task_type_playbooks_declare_routing_decision(self):
        for pb_id, pb in self.config["playbooks"].items():
            if pb.get("task_type") is None:
                self.assertIn(
                    pb.get("routing_decision"),
                    command_playbook.ALLOWED_ROUTING_DECISIONS,
                    pb_id,
                )

    def test_missing_routing_decision_rejected(self):
        cfg = copy.deepcopy(self.config)
        del cfg["playbooks"]["stop"]["routing_decision"]
        with tempfile.TemporaryDirectory() as td:
            bad_path = Path(td) / "playbooks.json"
            bad_path.write_text(json.dumps(cfg, ensure_ascii=False), encoding="utf-8")
            with self.assertRaises(ValueError):
                command_playbook.load_playbooks(bad_path)

    def test_invalid_routing_decision_rejected(self):
        cfg = copy.deepcopy(self.config)
        cfg["playbooks"]["new_problem"]["routing_decision"] = "proceed"
        with tempfile.TemporaryDirectory() as td:
            bad_path = Path(td) / "playbooks.json"
            bad_path.write_text(json.dumps(cfg, ensure_ascii=False), encoding="utf-8")
            with self.assertRaises(ValueError):
                command_playbook.load_playbooks(bad_path)

    def test_classify_reads_routing_decision_field_not_playbook_id(self):
        # 自定义一个 id 非 stop 但 routing_decision=stop 的 playbook，
        # 证明 classify 读字段而不是按 playbook id 硬编码
        cfg = {
            "default_playbook": "new_problem",
            "classify_rules": [
                {"id": "freeze_rule", "patterns": ["冻结一下"], "playbook": "freeze"}
            ],
            "playbooks": {
                "freeze": {
                    "task_type": None,
                    "routing_decision": "stop",
                    "search": "none",
                    "steps": [
                        {
                            "id": "halt",
                            "action": "停止当前动作",
                            "on_failure": "stop_and_report",
                            "evidence": ["停止时间"],
                        }
                    ],
                },
                "new_problem": {
                    "task_type": None,
                    "routing_decision": "ask_human",
                    "search": "none",
                    "steps": [
                        {
                            "id": "register",
                            "action": "登记",
                            "on_failure": "stop_and_report",
                            "evidence": ["journal 条目"],
                        }
                    ],
                },
            },
        }
        result = command_playbook.classify("冻结一下", config=cfg)
        self.assertEqual(result["playbook"], "freeze")
        self.assertEqual(result["routing"]["decision"], "stop")
        self.assertEqual(result["routing"]["exit_code"], 3)


class CliInputErrorTests(unittest.TestCase):
    """CLI：账本/配置解析或读取失败走 parser.error（退出码 2），不打裸 traceback。"""

    def test_invalid_ledger_json_exits_2(self):
        with self.assertRaises(SystemExit) as ctx:
            command_playbook.main(
                ["classify", "调研一下", "--ledger-json", "{不是合法 JSON"]
            )
        self.assertEqual(ctx.exception.code, 2)

    def test_missing_playbooks_path_exits_2(self):
        with tempfile.TemporaryDirectory() as td:
            missing = Path(td) / "not_exist.json"
            with self.assertRaises(SystemExit) as ctx:
                command_playbook.main(
                    ["classify", "调研一下", "--playbooks-path", str(missing)]
                )
            self.assertEqual(ctx.exception.code, 2)


if __name__ == "__main__":
    unittest.main()
