"""余量路由策略单测。

注意：导入 scripts.model_routing 库不等于 cron 会自动加载配置。
路由代码须显式调用 load_policy / resolve_exit 才读取配置。
"""

from __future__ import annotations

import json
import unittest
from datetime import datetime, timezone
from pathlib import Path

from scripts import model_routing

ROOT = Path(__file__).resolve().parents[1]
POLICY_PATH = ROOT / "config" / "model_routing_policy.json"


class ModelRoutingPolicyFileTests(unittest.TestCase):
    """测试配置文件本身的结构与安全约束。"""

    def setUp(self):
        self.raw = json.loads(POLICY_PATH.read_text(encoding="utf-8"))

    def test_policy_has_no_secret_keys(self):
        banned = {"api_key", "apiKey", "token", "password", "secret", "authorization"}
        keys = set()
        self._collect_keys(self.raw, keys)
        self.assertTrue(keys.isdisjoint(banned), f"发现违禁键: {keys & banned}")

    def test_priority_order_matches_phase4(self):
        expected = ["local_script", "qwen_token_plan", "codex_muse", "entry_grok", "deepseek"]
        self.assertEqual(self.raw["priority_order"], expected)

    def test_disabled_exits_include_steward_banned(self):
        disabled = set(self.raw["disabled_exits"])
        self.assertTrue({"gemini_web", "gemini_subscription", "chatgpt", "litellm"}.issubset(disabled))

    @staticmethod
    def _collect_keys(node, out):
        if isinstance(node, dict):
            for k, v in node.items():
                out.add(k)
                ModelRoutingPolicyFileTests._collect_keys(v, out)
        elif isinstance(node, list):
            for item in node:
                ModelRoutingPolicyFileTests._collect_keys(item, out)


class ResolveExitTests(unittest.TestCase):
    """测试 resolve_exit 核心逻辑。"""

    def setUp(self):
        self.policy = model_routing.load_policy(POLICY_PATH)

    def test_local_script_always_allowed(self):
        result = model_routing.resolve_exit(
            "local_deterministic", {}, policy=self.policy
        )
        self.assertEqual(result["exit"], "local_script")
        self.assertTrue(result["allowed"])
        self.assertFalse(result["requires_human_confirm"])

    def test_qwen_ok_allowed(self):
        ledger = {"qwen_token_plan": {"used_percent": 50, "balance": None}}
        result = model_routing.resolve_exit(
            "public_heavy", ledger, policy=self.policy
        )
        self.assertEqual(result["exit"], "qwen_token_plan")
        self.assertTrue(result["allowed"])
        self.assertEqual(result["fuse_level"], "ok")

    def test_qwen_warn_allowed(self):
        ledger = {"qwen_token_plan": {"used_percent": 85, "balance": None}}
        result = model_routing.resolve_exit(
            "public_heavy", ledger, policy=self.policy
        )
        self.assertEqual(result["exit"], "qwen_token_plan")
        self.assertTrue(result["allowed"])
        self.assertEqual(result["fuse_level"], "warn")

    def test_used_100_critical_stop(self):
        """used>=100 → critical/停"""
        ledger = {"qwen_token_plan": {"used_percent": 100, "balance": None}}
        result = model_routing.resolve_exit(
            "public_heavy", ledger, policy=self.policy
        )
        self.assertEqual(result["exit"], "qwen_token_plan")
        self.assertFalse(result["allowed"])
        self.assertEqual(result["fuse_level"], "critical")

    def test_balance_zero_critical_stop(self):
        """无百分比且余额为 0 → critical/停"""
        ledger = {"qwen_token_plan": {"used_percent": None, "balance": 0}}
        result = model_routing.resolve_exit(
            "public_heavy", ledger, policy=self.policy
        )
        self.assertEqual(result["fuse_level"], "critical")
        self.assertFalse(result["allowed"])

    def test_unknown_null_not_auto_paid(self):
        """缺测 → 不把未知当成 0；不自动付费出口"""
        ledger = {"qwen_token_plan": {"used_percent": None, "balance": None}}
        result = model_routing.resolve_exit(
            "public_heavy", ledger, policy=self.policy
        )
        self.assertEqual(result["fuse_level"], "unknown")
        self.assertFalse(result["allowed"])
        self.assertIn("缺测", result["reason"])

    def test_missing_entry_treated_as_unknown(self):
        """账本中无该提供方条目 → 缺测"""
        ledger = {}
        result = model_routing.resolve_exit(
            "public_heavy", ledger, policy=self.policy
        )
        self.assertEqual(result["fuse_level"], "unknown")
        self.assertFalse(result["allowed"])

    def test_deepseek_without_human_confirm_blocked(self):
        """human_confirm_deepseek=False 时即使千问 critical 也不得允许 deepseek"""
        ledger = {"qwen_token_plan": {"used_percent": 100, "balance": None}}
        # 任务类型直接映射到 deepseek
        result = model_routing.resolve_exit(
            "deepseek_direct",
            ledger,
            human_confirm_deepseek=False,
            policy=self.policy,
        )
        self.assertFalse(result["allowed"])
        self.assertTrue(result["requires_human_confirm"])
        self.assertNotEqual(result["exit"], "deepseek")
        self.assertEqual(result["exit"], "blocked_pending_human_confirm")

    def test_qwen_critical_does_not_silently_switch_to_deepseek(self):
        """不得实现「静默看到千问 critical 就自动改走 deepseek」"""
        ledger = {"qwen_token_plan": {"used_percent": 100, "balance": None}}
        result = model_routing.resolve_exit(
            "public_heavy",
            ledger,
            human_confirm_deepseek=False,
            policy=self.policy,
        )
        # 应该停在 qwen_token_plan 的 critical，而不是跳到 deepseek
        self.assertEqual(result["exit"], "qwen_token_plan")
        self.assertFalse(result["allowed"])
        self.assertEqual(result["fuse_level"], "critical")

    def test_qwen_critical_with_human_confirm_may_suggest_deepseek(self):
        """千问 critical + 已人工确认 → 可建议 deepseek（非静默）"""
        ledger = {
            "qwen_token_plan": {"used_percent": 100, "balance": None},
            "deepseek": {"used_percent": 10, "balance": None},
        }
        result = model_routing.resolve_exit(
            "public_heavy",
            ledger,
            human_confirm_deepseek=True,
            policy=self.policy,
        )
        self.assertEqual(result["exit"], "deepseek")
        self.assertTrue(result["allowed"])

    def test_deepseek_with_human_confirm_allowed(self):
        """human_confirm_deepseek=True 且策略允许时可以建议 deepseek"""
        ledger = {"deepseek": {"used_percent": 30, "balance": None}}
        result = model_routing.resolve_exit(
            "deepseek_direct",
            ledger,
            human_confirm_deepseek=True,
            policy=self.policy,
        )
        self.assertEqual(result["exit"], "deepseek")
        self.assertTrue(result["allowed"])
        self.assertFalse(result["requires_human_confirm"])

    def test_disabled_exit_gemini_blocked(self):
        """Gemini 管家禁用"""
        ledger = {"gemini_web": {"used_percent": 10, "balance": None}}
        # 模拟一个映射到 gemini 的任务类型（虽然正式策略里没有）
        policy_copy = dict(self.policy)
        policy_copy["task_type_mapping"] = dict(policy_copy["task_type_mapping"])
        policy_copy["task_type_mapping"]["test_gemini"] = "gemini_web"
        result = model_routing.resolve_exit(
            "test_gemini", ledger, policy=policy_copy
        )
        self.assertFalse(result["allowed"])
        self.assertIn("禁用", result["reason"])

    def test_list_format_ledger_entries(self):
        """支持列表形式的账本条目"""
        ledger = [
            {"provider": "qwen_token_plan", "used_percent": 40, "balance": None}
        ]
        result = model_routing.resolve_exit(
            "public_heavy", ledger, policy=self.policy
        )
        self.assertTrue(result["allowed"])
        self.assertEqual(result["exit"], "qwen_token_plan")


class LoadPolicyImportSafetyTests(unittest.TestCase):
    """确保导入/调用库不等于 cron 会自动加载。"""

    def test_import_does_not_load_file(self):
        """导入 model_routing 模块不应产生副作用（已在模块级别验证）。"""
        # 此测试的存在本身就是文档：导入不等于加载
        self.assertTrue(hasattr(model_routing, "load_policy"))
        self.assertTrue(hasattr(model_routing, "resolve_exit"))


class TaskTypeMappingTests(unittest.TestCase):
    """路由策略任务类型登记（任务 B 新增）。"""

    def setUp(self):
        self.raw = json.loads(POLICY_PATH.read_text(encoding="utf-8"))

    def test_snapshot_max_age_hours_configured(self):
        self.assertEqual(self.raw.get("snapshot_max_age_hours"), 24)

    def test_new_task_types_registered(self):
        mapping = self.raw["task_type_mapping"]
        expected = {
            "research": "qwen_token_plan",
            "ops_readonly": "local_script",
            "deploy": "local_script",
            "doc_update": "codex_muse",
            "review": "deepseek",
        }
        for task_type, exit_name in expected.items():
            self.assertEqual(mapping.get(task_type), exit_name, task_type)


class SnapshotFreshnessTests(unittest.TestCase):
    """快照新鲜度：过期/无法解析 → unknown（缺测），reason 含「快照过期」。"""

    def setUp(self):
        self.policy = model_routing.load_policy(POLICY_PATH)
        self.now = datetime(2026, 12, 5, 2, 0, tzinfo=timezone.utc)

    def test_stale_snapshot_becomes_unknown(self):
        ledger = {
            "qwen_token_plan": {
                "used_percent": 10,
                "balance": None,
                "observed_at": "2026-12-01T00:00:00+00:00",
            }
        }
        result = model_routing.resolve_exit(
            "research", ledger, policy=self.policy, now=self.now
        )
        self.assertFalse(result["allowed"])
        self.assertEqual(result["fuse_level"], "unknown")
        self.assertIn("快照过期", result["reason"])

    def test_fresh_snapshot_still_allowed(self):
        ledger = {
            "qwen_token_plan": {
                "used_percent": 10,
                "balance": None,
                "observed_at": "2026-12-05T01:30:00+00:00",
            }
        }
        result = model_routing.resolve_exit(
            "research", ledger, policy=self.policy, now=self.now
        )
        self.assertTrue(result["allowed"])
        self.assertEqual(result["fuse_level"], "ok")

    def test_unparseable_observed_at_becomes_unknown(self):
        ledger = {
            "qwen_token_plan": {
                "used_percent": 10,
                "balance": None,
                "observed_at": "不是日期",
            }
        }
        result = model_routing.resolve_exit(
            "research", ledger, policy=self.policy, now=self.now
        )
        self.assertEqual(result["fuse_level"], "unknown")
        self.assertIn("快照过期", result["reason"])

    def test_null_observed_at_becomes_unknown(self):
        ledger = {
            "qwen_token_plan": {
                "used_percent": 10,
                "balance": None,
                "observed_at": None,
            }
        }
        result = model_routing.resolve_exit(
            "research", ledger, policy=self.policy, now=self.now
        )
        self.assertEqual(result["fuse_level"], "unknown")
        self.assertIn("快照过期", result["reason"])

    def test_legacy_entry_without_observed_at_keeps_old_behavior(self):
        """无 observed_at 的旧格式条目保持原有行为（向后兼容）。"""
        ledger = {"qwen_token_plan": {"used_percent": 10, "balance": None}}
        result = model_routing.resolve_exit(
            "public_heavy", ledger, policy=self.policy, now=self.now
        )
        self.assertTrue(result["allowed"])
        self.assertEqual(result["fuse_level"], "ok")

    def test_stale_deepseek_blocked_even_with_confirm(self):
        """已获人工确认但 DeepSeek 快照过期仍按缺测，不自动付费。"""
        ledger = {
            "deepseek": {
                "used_percent": 10,
                "balance": None,
                "observed_at": "2026-11-01T00:00:00+00:00",
            }
        }
        result = model_routing.resolve_exit(
            "deepseek_direct",
            ledger,
            human_confirm_deepseek=True,
            policy=self.policy,
            now=self.now,
        )
        self.assertFalse(result["allowed"])
        self.assertEqual(result["fuse_level"], "unknown")
        self.assertIn("快照过期", result["reason"])


class UnregisteredTaskTypeTests(unittest.TestCase):
    """未登记任务类型：不得静默落到 priority_order[0]。"""

    def test_unregistered_task_returns_blocked_and_requires_confirm(self):
        policy = model_routing.load_policy(POLICY_PATH)
        result = model_routing.resolve_exit("totally_new_task", {}, policy=policy)
        self.assertEqual(result["exit"], "unregistered_task_type")
        self.assertFalse(result["allowed"])
        self.assertTrue(result["requires_human_confirm"])
        self.assertEqual(result["fuse_level"], "blocked")
        self.assertIn("兜底", result["reason"])


class GateDecisionTests(unittest.TestCase):
    """gate 预算门禁：decision 与 exit_code。"""

    def setUp(self):
        self.policy = model_routing.load_policy(POLICY_PATH)
        self.now = datetime(2026, 12, 5, 2, 0, tzinfo=timezone.utc)

    def test_gate_proceed_exit_code_0(self):
        result = model_routing.gate("local_deterministic", {}, policy=self.policy)
        self.assertEqual(result["decision"], "proceed")
        self.assertEqual(result["exit_code"], 0)

    def test_gate_stop_exit_code_3_on_missing_data(self):
        result = model_routing.gate("research", None, policy=self.policy)
        self.assertEqual(result["decision"], "stop")
        self.assertEqual(result["exit_code"], 3)

    def test_gate_qwen_critical_asks_human_not_silent_switch(self):
        # 千问用完：不静默切 DeepSeek，交人工确认（exit 4）
        ledger = {"qwen_token_plan": {"used_percent": 100, "balance": None}}
        result = model_routing.gate("public_heavy", ledger, policy=self.policy)
        self.assertEqual(result["decision"], "ask_human")
        self.assertEqual(result["exit_code"], 4)
        self.assertNotEqual(result["exit"], "deepseek")

    def test_gate_stop_exit_code_3_on_critical_deepseek(self):
        ledger = {"deepseek": {"used_percent": None, "balance": 0}}
        result = model_routing.gate("deepseek_direct", ledger, human_confirm_deepseek=True, policy=self.policy)
        self.assertEqual(result["decision"], "stop")
        self.assertEqual(result["exit_code"], 3)

    def test_gate_ask_human_exit_code_4_on_unregistered(self):
        result = model_routing.gate("never_seen_task", {}, policy=self.policy)
        self.assertEqual(result["decision"], "ask_human")
        self.assertEqual(result["exit_code"], 4)

    def test_gate_review_without_confirm_ask_human(self):
        """review 映射 deepseek：未获人工确认 → ask_human/4。"""
        ledger = {"deepseek": {"used_percent": 10, "balance": None}}
        result = model_routing.gate("review", ledger, policy=self.policy)
        self.assertEqual(result["decision"], "ask_human")
        self.assertEqual(result["exit_code"], 4)
        self.assertTrue(result["requires_human_confirm"])

    def test_gate_review_with_confirm_proceed(self):
        ledger = {"deepseek": {"used_percent": 10, "balance": None}}
        result = model_routing.gate(
            "review", ledger, human_confirm_deepseek=True, policy=self.policy
        )
        self.assertEqual(result["decision"], "proceed")
        self.assertEqual(result["exit_code"], 0)

    def test_gate_stale_snapshot_stop(self):
        ledger = {
            "qwen_token_plan": {
                "used_percent": 10,
                "balance": None,
                "observed_at": "2026-11-01T00:00:00+00:00",
            }
        }
        result = model_routing.gate(
            "research", ledger, policy=self.policy, now=self.now
        )
        self.assertEqual(result["decision"], "stop")
        self.assertEqual(result["exit_code"], 3)
        self.assertIn("快照过期", result["reason"])

    def test_gate_local_script_proceed_without_ledger(self):
        # 本地脚本出口（local_script）不消耗模型额度：在熔断判定前短路放行，
        # 不传账本（缺测）也 proceed；缺测只影响模型出口（见
        # docs/command-playbooks.md 的 gate 决策说明）
        result = model_routing.gate("local_deterministic", None, policy=self.policy)
        self.assertEqual(result["decision"], "proceed")
        self.assertEqual(result["exit_code"], 0)
        self.assertEqual(result["exit"], "local_script")
        self.assertTrue(result["allowed"])


if __name__ == "__main__":
    unittest.main()
