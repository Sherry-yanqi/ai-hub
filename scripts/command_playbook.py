
#!/usr/bin/env python3
"""固定执行流程（playbook）库与 CLI。

设计要点:
    - 同一类命令按固定流程执行；每步失败处理由配置 on_failure 显式声明；
    - 未命中命令进入 new_problem 兜底（登记 → 取证 → 人工确认 → 处理 → 复盘）；
    - 搜索默认 none；仅声明 resolve_by_search_policy 的 playbook 经
      scripts/search_policy.py 解析；
    - 路由门禁调用 scripts/model_routing.gate；未传账本按缺测（unknown）处理，
      不用 0 冒充；
    - auto_routing.enabled 保持 false；不静默切 DeepSeek；
    - 本文件仅在显式调用时使用；导入不会改变任何 cron 行为。

CLI:
    python3.11 scripts/command_playbook.py classify "命令文本" [--json]
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, Optional

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts import model_routing, search_policy  # noqa: E402

DEFAULT_PLAYBOOKS_PATH = ROOT / "config" / "command_playbooks.json"

# 允许的步骤失败处理集合
ALLOWED_ON_FAILURE = frozenset(
    {"retry_once", "degrade", "stop_and_report", "ask_human"}
)

# classify_rules.match 允许的匹配类型；缺省按 contains 处理
ALLOWED_MATCH_TYPES = frozenset({"exact", "prefix", "contains"})

# task_type 为 null 的 playbook 必须显式声明的路由决策（见 load_playbooks 校验）
ALLOWED_ROUTING_DECISIONS = frozenset({"stop", "ask_human"})

# 命令中显式要求不搜索的标记：命中即强制 none，不依赖 search_policy 的否定式识别
_NO_SEARCH_MARKERS = ("不搜索", "不要搜索", "无需搜索", "不联网", "no search")

# playbook.search 取该值表示运行时经 search_policy 解析；其余一律视为 none
SEARCH_RESOLVE_MARKER = "resolve_by_search_policy"


def load_playbooks(
    path: Optional[str | Path] = None,
    routing_policy: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """加载 playbook 配置并做结构校验；违规抛 ValueError。

    校验项:
        - default_playbook 必须指向已有 playbook；
        - classify_rules 每条规则必须指向已有 playbook 且 patterns 非空；
        - 每个 playbook 的 task_type 必须存在于 model_routing_policy 的
          task_type_mapping，或为 null；为 null 时必须显式声明
          routing_decision（stop/ask_human），不再按 playbook id 猜测；
        - steps 非空、步骤 id 唯一，且每步含 action/on_failure/evidence；
        - on_failure 值必须在 ALLOWED_ON_FAILURE 内。
    """
    config_path = Path(path) if path is not None else DEFAULT_PLAYBOOKS_PATH
    with open(config_path, "r", encoding="utf-8") as f:
        config = json.load(f)

    playbooks = config.get("playbooks")
    if not isinstance(playbooks, dict) or not playbooks:
        raise ValueError("playbooks 必须是非空对象")

    default_playbook = config.get("default_playbook")
    if default_playbook not in playbooks:
        raise ValueError("default_playbook 必须指向已有 playbook")

    rules = config.get("classify_rules")
    if not isinstance(rules, list):
        raise ValueError("classify_rules 必须是数组")
    for rule in rules:
        rule_id = rule.get("id")
        if rule.get("playbook") not in playbooks:
            raise ValueError(f"classify_rule {rule_id!r} 指向不存在的 playbook")
        if not rule.get("patterns"):
            raise ValueError(f"classify_rule {rule_id!r} 缺少 patterns")
        match_type = rule.get("match", "contains")
        if match_type not in ALLOWED_MATCH_TYPES:
            raise ValueError(
                f"classify_rule {rule_id!r} match 类型非法: {match_type!r}"
                "（允许 exact/prefix/contains，缺省按 contains）"
            )

    if routing_policy is None:
        routing_policy = model_routing.load_policy()
    known_task_types = set(routing_policy.get("task_type_mapping", {}))

    for pb_id, pb in playbooks.items():
        task_type = pb.get("task_type")
        if task_type is not None and task_type not in known_task_types:
            raise ValueError(
                f"playbook {pb_id!r} 的 task_type {task_type!r} "
                "未在路由策略 task_type_mapping 登记"
            )
        if task_type is None:
            routing_decision = pb.get("routing_decision")
            if routing_decision not in ALLOWED_ROUTING_DECISIONS:
                raise ValueError(
                    f"playbook {pb_id!r} task_type 为 null 时必须显式声明 "
                    "routing_decision（stop/ask_human），"
                    f"当前值: {routing_decision!r}"
                )
        steps = pb.get("steps")
        if not isinstance(steps, list) or not steps:
            raise ValueError(f"playbook {pb_id!r} 缺少 steps")
        seen = set()
        for step in steps:
            step_id = step.get("id")
            if not step_id:
                raise ValueError(f"playbook {pb_id!r} 存在缺少 id 的步骤")
            if step_id in seen:
                raise ValueError(f"playbook {pb_id!r} 步骤 id 重复: {step_id!r}")
            seen.add(step_id)
            if not step.get("action"):
                raise ValueError(f"playbook {pb_id!r} 步骤 {step_id!r} 缺少 action")
            if "on_failure" not in step:
                raise ValueError(
                    f"playbook {pb_id!r} 步骤 {step_id!r} 缺少 on_failure"
                )
            if step["on_failure"] not in ALLOWED_ON_FAILURE:
                raise ValueError(
                    f"playbook {pb_id!r} 步骤 {step_id!r} on_failure 非法: "
                    f"{step['on_failure']!r}"
                )
            if "evidence" not in step:
                raise ValueError(
                    f"playbook {pb_id!r} 步骤 {step_id!r} 缺少 evidence"
                )
    return config


def _normalize_command_text(text: str) -> str:
    """去掉空白与标点并转小写，用于 exact/prefix 匹配。

    使用 Unicode 词字符（相当于 re 的 \\w）：保留中英文、数字与下划线，
    去掉所有空白与标点（如「停！」「，停止。」归一为「停」「停止」）。
    """
    return "".join(re.findall(r"\w+", (text or "").lower()))


def _explicit_no_search(command_text: str) -> bool:
    """命令显式要求不搜索 → 强制 none，不依赖下游对否定式的识别。"""
    lowered = (command_text or "").lower()
    return any(marker in lowered for marker in _NO_SEARCH_MARKERS)


def _match_rule(
    command_text: str, config: Dict[str, Any]
) -> Optional[Dict[str, Any]]:
    """顺序优先的规则匹配；未命中返回 None。

    每条规则的 match 类型（缺省 contains）：
        - exact: 归一化（去空白/标点、小写）后的整句等于任一 pattern；
        - prefix: 归一化后的整句以任一 pattern 开头；
        - contains: 任一 pattern 是原文子串（忽略大小写）。
    """
    text = (command_text or "").strip()
    if not text:
        return None
    normalized = _normalize_command_text(text)
    text_lower = text.lower()
    for rule in config.get("classify_rules", []):
        match_type = rule.get("match", "contains")
        patterns = rule.get("patterns", [])
        if match_type == "exact":
            candidates = {_normalize_command_text(p) for p in patterns}
            if normalized in candidates:
                return rule
        elif match_type == "prefix":
            for pattern in patterns:
                prefix = _normalize_command_text(pattern)
                if prefix and normalized.startswith(prefix):
                    return rule
        else:
            for pattern in patterns:
                if pattern.lower() in text_lower:
                    return rule
    return None


def classify(
    command_text: str,
    *,
    playbooks_path: Optional[str | Path] = None,
    config: Optional[Dict[str, Any]] = None,
    ledger: Any = None,
    human_confirm_deepseek: bool = False,
    now: Optional[datetime] = None,
) -> Dict[str, Any]:
    """对命令文本分类，返回固定流程 + 搜索策略 + 路由门禁。

    返回字段:
        command / playbook / matched_rule / task_type / search / routing / steps
        （research 类附加 unknown_labels 与 degrade_ladder）

    语义:
        - 未命中分类规则 → default_playbook（new_problem）；
        - ledger 未传入 → model_routing 按缺测（unknown）处理；
        - 搜索默认 none；仅声明 resolve_by_search_policy 的 playbook 才解析；
        - task_type 为 null 的 playbook 按配置的 routing_decision 给
          stop/ask_human，不按 playbook id 硬编码。
    """
    if config is None:
        config = load_playbooks(playbooks_path)

    rule = _match_rule(command_text, config)
    if rule is not None:
        playbook_id = rule["playbook"]
        matched_rule_id = rule.get("id")
    else:
        playbook_id = config.get("default_playbook", "new_problem")
        matched_rule_id = None

    playbook = config["playbooks"][playbook_id]
    task_type = playbook.get("task_type")

    search_decl = playbook.get("search", "none")
    if search_decl == SEARCH_RESOLVE_MARKER and not _explicit_no_search(command_text):
        search_strategy = search_policy.select_search_strategy(command_text or "")
    else:
        # 默认 none；命令显式要求不搜索时也强制 none
        search_strategy = "none"

    if task_type is None:
        # task_type 为 null 的 playbook 必须显式声明 routing_decision
        # （load_playbooks 已校验）；不再按 playbook_id 字符串硬编码，
        # 新增同类 playbook 时路由语义由配置决定
        routing_decision = playbook.get("routing_decision", "ask_human")
        if routing_decision == "stop":
            routing = {
                "exit": None,
                "allowed": False,
                "decision": "stop",
                "exit_code": model_routing.EXIT_CODE_STOP,
                "requires_human_confirm": False,
                "reason": "停止类命令：不分派任何模型出口，先停手再记录",
            }
        else:
            routing = {
                "exit": None,
                "allowed": False,
                "decision": "ask_human",
                "exit_code": model_routing.EXIT_CODE_ASK_HUMAN,
                "requires_human_confirm": True,
                "reason": "新问题兜底流程：先登记并人工确认处理方式，再继续",
            }
    else:
        routing = model_routing.gate(
            task_type,
            ledger,
            human_confirm_deepseek=human_confirm_deepseek,
            now=now,
        )

    result: Dict[str, Any] = {
        "command": command_text,
        "playbook": playbook_id,
        "matched_rule": matched_rule_id,
        "task_type": task_type,
        "search": search_strategy,
        "routing": routing,
        "steps": playbook.get("steps", []),
    }
    for key in ("unknown_labels", "degrade_ladder"):
        if key in playbook:
            result[key] = playbook[key]
    return result


def _load_ledger_arg(ledger_json: Optional[str]) -> Any:
    """解析 --ledger-json：文件路径或 JSON 字符串；未传返回 None（按缺测）。"""
    if not ledger_json:
        return None
    ledger_path = Path(ledger_json)
    if ledger_path.is_file():
        with open(ledger_path, "r", encoding="utf-8") as f:
            return json.load(f)
    return json.loads(ledger_json)


def main(argv: Optional[list] = None) -> None:
    """CLI 入口：目前仅支持 classify 子命令。"""
    parser = argparse.ArgumentParser(description="固定执行流程（playbook）CLI")
    subparsers = parser.add_subparsers(dest="command", required=True)

    cls_parser = subparsers.add_parser("classify", help="分类命令文本并输出固定流程")
    cls_parser.add_argument("text", help="命令文本")
    cls_parser.add_argument("--json", action="store_true", help="以 JSON 输出完整结果")
    cls_parser.add_argument("--playbooks-path", default=None, help="playbook 配置路径")
    cls_parser.add_argument(
        "--ledger-json",
        default=None,
        help="账本投影 JSON 字符串或文件路径；不传按缺测",
    )
    cls_parser.add_argument(
        "--human-confirm-deepseek",
        action="store_true",
        default=False,
        help="是否已获得人工确认可使用 DeepSeek",
    )

    args = parser.parse_args(argv)

    if args.command == "classify":
        try:
            result = classify(
                args.text,
                playbooks_path=args.playbooks_path,
                ledger=_load_ledger_arg(args.ledger_json),
                human_confirm_deepseek=args.human_confirm_deepseek,
            )
        except (json.JSONDecodeError, OSError) as exc:
            # 与 scripts/model_routing.py 的 gate CLI 对齐：账本/配置解析或读取
            # 失败走 parser.error（stderr + 退出码 2），不打裸 traceback
            cls_parser.error(f"输入解析失败: {exc}")
        if args.json:
            print(json.dumps(result, ensure_ascii=False, indent=2))
        else:
            routing = result["routing"]
            print(f"playbook: {result['playbook']}")
            print(f"matched_rule: {result['matched_rule']}")
            print(f"task_type: {result['task_type']}")
            print(f"search: {result['search']}")
            print(
                "routing: "
                f"decision={routing.get('decision')} "
                f"exit_code={routing.get('exit_code')} "
                f"exit={routing.get('exit')}"
            )
            print("steps:")
            for step in result["steps"]:
                print(
                    f"  - {step['id']}: {step['action']} "
                    f"(on_failure={step['on_failure']})"
                )
        return

    parser.error(f"未知子命令: {args.command}")


if __name__ == "__main__":
    main()
