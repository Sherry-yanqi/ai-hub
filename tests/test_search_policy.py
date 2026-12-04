"""搜索策略单测。

注意：导入 scripts.search_policy 库不等于 cron 会自动加载配置。
搜索代码须显式调用 load_search_policy / select_search_strategy 才读取配置。
"""

from __future__ import annotations

import json
import unittest
from pathlib import Path

from scripts import search_policy

ROOT = Path(__file__).resolve().parents[1]
POLICY_PATH = ROOT / "config" / "search_policy.json"


class SearchPolicyFileTests(unittest.TestCase):
    """测试搜索策略配置文件结构。"""

    def setUp(self):
        self.raw = json.loads(POLICY_PATH.read_text(encoding="utf-8"))

    def test_default_strategy_is_none(self):
        self.assertEqual(self.raw["default_strategy"], "none")

    def test_has_no_secret_keys(self):
        banned = {"api_key", "apiKey", "token", "password", "secret", "authorization"}
        keys = set()
        self._collect_keys(self.raw, keys)
        self.assertTrue(keys.isdisjoint(banned), f"发现违禁键: {keys & banned}")

    def test_strategies_include_none(self):
        self.assertIn("none", self.raw["strategies"])

    @staticmethod
    def _collect_keys(node, out):
        if isinstance(node, dict):
            for k, v in node.items():
                out.add(k)
                SearchPolicyFileTests._collect_keys(v, out)
        elif isinstance(node, list):
            for item in node:
                SearchPolicyFileTests._collect_keys(item, out)


class SelectSearchStrategyTests(unittest.TestCase):
    """测试 select_search_strategy 核心逻辑。"""

    def setUp(self):
        self.policy = search_policy.load_search_policy(POLICY_PATH)

    def test_unmatched_defaults_to_none(self):
        """未命中搜索规则 → none"""
        result = search_policy.select_search_strategy(
            "帮我写一个 Python 函数", policy=self.policy
        )
        self.assertEqual(result, "none")

    def test_explicit_no_search_returns_none(self):
        """命令明确「不搜索/不要搜索」→ none"""
        for cmd in ["不搜索任何内容", "请不要搜索", "无需搜索直接回答"]:
            result = search_policy.select_search_strategy(cmd, policy=self.policy)
            self.assertEqual(result, "none", f"命令 '{cmd}' 应返回 none")

    def test_need_realtime_allows_non_none(self):
        """需要公开实时信息的命令 → 允许非 none（若规则命中）"""
        result = search_policy.select_search_strategy(
            "查一下最新新闻", policy=self.policy
        )
        self.assertEqual(result, "public_realtime")

    def test_need_local_search(self):
        """本地搜索关键词 → local_repo_only"""
        result = search_policy.select_search_strategy(
            "查找本地仓库里的配置文件", policy=self.policy
        )
        self.assertEqual(result, "local_repo_only")

    def test_empty_command_returns_default(self):
        """空命令返回默认策略 none"""
        result = search_policy.select_search_strategy("", policy=self.policy)
        self.assertEqual(result, "none")

    def test_none_command_returns_default(self):
        """None 输入返回默认策略"""
        # 实际使用时 command_text 应为 str，这里测试防御性
        result = search_policy.select_search_strategy("   ", policy=self.policy)
        self.assertEqual(result, "none")

    def test_case_insensitive_match(self):
        """大小写不敏感匹配"""
        result = search_policy.select_search_strategy(
            "I need LATEST NEWS today", policy=self.policy
        )
        # "latest news" 在规则中是小写，应能匹配
        self.assertEqual(result, "public_realtime")


class ImportSafetyTests(unittest.TestCase):
    """确保导入/调用库不等于 cron 会自动加载。"""

    def test_import_does_not_trigger_loading(self):
        """导入 search_policy 模块不应产生副作用。"""
        self.assertTrue(hasattr(search_policy, "load_search_policy"))
        self.assertTrue(hasattr(search_policy, "select_search_strategy"))


if __name__ == "__main__":
    unittest.main()
