#!/usr/bin/env python3
"""搜索策略库与可选 CLI。

按命令文本关键词/模式匹配选择搜索策略；未命中规则默认不搜索（none）。
搜索必须能明确选择「不搜索」。
导入本模块不会触发任何自动加载或 cron 行为变更。
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path
from typing import Any, Dict, Optional

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_SEARCH_POLICY_PATH = ROOT / "config" / "search_policy.json"


def load_search_policy(path: Optional[str | Path] = None) -> Dict[str, Any]:
    """加载搜索策略配置。

    仅当库被显式调用时读取。导入本函数不会触发任何自动加载。
    """
    if path is None:
        policy_path = DEFAULT_SEARCH_POLICY_PATH
    else:
        policy_path = Path(path)
    
    with open(policy_path, "r", encoding="utf-8") as f:
        return json.load(f)


def select_search_strategy(
    command_text: str,
    policy: Optional[Dict[str, Any]] = None,
) -> str:
    """根据命令文本选择搜索策略。

    参数:
        command_text: 用户命令文本
        policy: 搜索策略配置，为 None 时使用默认配置

    返回:
        strategy_id: 至少支持 "none"；另可有 "local_repo_only"、"public_realtime" 等

    规则:
        - 按命令内容关键词/模式匹配
        - 未命中规则 → none
        - 命令明确「不搜索/不要搜索」→ none
    """
    if policy is None:
        policy = load_search_policy()
    
    default_strategy = policy.get("default_strategy", "none")
    rules = policy.get("rules", [])
    
    if not command_text or not command_text.strip():
        return default_strategy
    
    text_lower = command_text.lower()
    
    for rule in rules:
        patterns = rule.get("patterns", [])
        strategy = rule.get("strategy", "none")
        
        for pattern in patterns:
            pattern_lower = pattern.lower()
            # 简单子串匹配
            if pattern_lower in text_lower:
                return strategy
            # 也尝试正则匹配
            try:
                if re.search(re.escape(pattern_lower), text_lower):
                    return strategy
            except re.error:
                pass
    
    # 未命中任何规则 → 默认不搜索
    return default_strategy


def main() -> None:
    """CLI 入口：按命令文本选策略，打印 JSON 决议。

    用法: python3 scripts/search_policy.py --command "..."
    未传命令则打印默认策略说明且默认 none。
    """
    parser = argparse.ArgumentParser(description="搜索策略 CLI")
    parser.add_argument(
        "--command",
        default=None,
        help="要分析的用户命令文本",
    )
    parser.add_argument(
        "--policy-path",
        default=None,
        help="搜索策略配置文件路径",
    )
    
    args = parser.parse_args()
    
    policy = load_search_policy(args.policy_path)
    default_strategy = policy.get("default_strategy", "none")
    
    if args.command is None:
        result = {
            "strategy_id": default_strategy,
            "matched_rule": None,
            "note": f"未传入命令，默认策略为 {default_strategy}（不搜索）。搜索必须能明确选择「不搜索」；未命中规则默认不搜索。",
        }
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return
    
    strategy_id = select_search_strategy(args.command, policy=policy)
    
    # 查找命中的规则 ID
    matched_rule_id = None
    for rule in policy.get("rules", []):
        for pattern in rule.get("patterns", []):
            if pattern.lower() in args.command.lower():
                matched_rule_id = rule.get("id")
                break
        if matched_rule_id:
            break
    
    result = {
        "strategy_id": strategy_id,
        "matched_rule": matched_rule_id,
        "command": args.command,
    }
    print(json.dumps(result, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
