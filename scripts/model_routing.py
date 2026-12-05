#!/usr/bin/env python3
"""余量路由策略库与可选 CLI。

本模块作为库被显式调用时才会读取配置；导入/调用库不等于 cron 会自动加载。
新配置默认不被定时任务自动加载（与阶段 3 一致：须显式读取/调用库，而非因文件存在就改变 cron 行为）。
"""

from __future__ import annotations

import argparse
import json
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_POLICY_PATH = ROOT / "config" / "model_routing_policy.json"

# 快照新鲜度默认阈值（小时）；policy.snapshot_max_age_hours 可覆盖
DEFAULT_SNAPSHOT_MAX_AGE_HOURS = 24.0

# gate 门禁决策退出码（供 shell/上层流程消费）
EXIT_CODE_PROCEED = 0    # 可继续
EXIT_CODE_STOP = 3       # 停止：熔断/缺测/快照过期/禁用出口等
EXIT_CODE_ASK_HUMAN = 4  # 需人工确认：如 DeepSeek 未获确认、未登记任务类型

# 禁用出口常量
DISABLED_EXITS = frozenset({
    "gemini_web",
    "gemini_subscription",
    "chatgpt",
    "gemini",
    "litellm",
})


def load_policy(path: Optional[str | Path] = None) -> Dict[str, Any]:
    """加载路由策略配置。

    仅当库被显式调用时读取仓库 config/model_routing_policy.json。
    导入本函数不会触发任何自动加载或 cron 行为变更。
    """
    if path is None:
        policy_path = DEFAULT_POLICY_PATH
    else:
        policy_path = Path(path)
    
    with open(policy_path, "r", encoding="utf-8") as f:
        return json.load(f)


def _utc_now() -> datetime:
    """当前 UTC 时间（带时区）。"""
    return datetime.now(timezone.utc)


def _parse_iso_datetime(value: Any) -> Optional[datetime]:
    """解析 ISO8601 时间字符串；失败返回 None。

    - 支持结尾 Z；naive 时间按 UTC 处理；非字符串返回 None。
    """
    if not isinstance(value, str):
        return None
    text = value.strip()
    if not text:
        return None
    if text.endswith(("Z", "z")):
        text = text[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed


def _snapshot_stale_reason(
    entry: Optional[Dict[str, Any]],
    max_age_hours: float,
    now: datetime,
) -> Optional[str]:
    """检查账本条目快照新鲜度。

    返回:
        None: 新鲜；或条目无 observed_at 字段（旧格式，保持原有行为向后兼容）
        str:  observed_at 存在但无法解析，或早于阈值 → 快照过期（按缺测处理）
    """
    if not isinstance(entry, dict) or "observed_at" not in entry:
        return None
    raw = entry.get("observed_at")
    parsed = _parse_iso_datetime(raw)
    if parsed is None:
        return f"快照过期：observed_at 无法解析（{raw!r}），按缺测处理"
    age_hours = (now - parsed).total_seconds() / 3600.0
    if age_hours > max_age_hours:
        return (
            f"快照过期：observed_at={raw} 距今 {age_hours:.1f}h，"
            f"超过阈值 {max_age_hours:g}h，按缺测处理"
        )
    return None


def _evaluate_provider(
    ledger_projection_or_entries: Any,
    provider_id: str,
    max_age_hours: float,
    now: datetime,
) -> tuple[str, str]:
    """获取提供方观测数据，先做快照新鲜度检查，再评估熔断等级。"""
    entry = _get_provider_projection(ledger_projection_or_entries, provider_id)
    if entry is None:
        return "unknown", "缺测：无观测数据"
    stale_reason = _snapshot_stale_reason(entry, max_age_hours, now)
    if stale_reason is not None:
        # stale_reason 已以「快照过期」开头、以「，按缺测处理」结尾，不再叠加「缺测：」双重前缀
        return "unknown", stale_reason
    return _evaluate_fuse_level(entry)


def _get_provider_projection(
    ledger_projection_or_entries: Any, provider_id: str
) -> Optional[Dict[str, Any]]:
    """从账本投影或条目列表中获取指定提供方的观测数据。"""
    if isinstance(ledger_projection_or_entries, dict):
        # 直接映射形式: {"qwen_token_plan": {...}, ...}
        return ledger_projection_or_entries.get(provider_id)
    
    if isinstance(ledger_projection_or_entries, list):
        # 列表形式: [{"provider": "qwen_token_plan", ...}, ...]
        for entry in ledger_projection_or_entries:
            if isinstance(entry, dict) and entry.get("provider") == provider_id:
                return entry
    
    return None


def _evaluate_fuse_level(entry: Optional[Dict[str, Any]]) -> tuple[str, str]:
    """评估熔断等级。

    返回: (fuse_level, reason_detail)
    - critical: used_percent >= 100 或 (无百分比且余额为 0)
    - warn: 剩余 < 20%
    - unknown: 缺测 (null)
    - ok: 正常
    """
    if entry is None:
        return "unknown", "缺测：无观测数据"
    
    used_percent = entry.get("used_percent")
    balance = entry.get("balance")
    
    # 缺测判定：used_percent 和 balance 均为 None
    if used_percent is None and balance is None:
        return "unknown", "缺测：used_percent 与 balance 均为 null"
    
    # 红色熔断：已用 >= 100%
    if used_percent is not None and used_percent >= 100:
        return "critical", f"已用完：used_percent={used_percent}"
    
    # 红色熔断：无百分比且余额为 0
    if used_percent is None and balance is not None and balance == 0:
        return "critical", "已用完：无百分比且余额为 0"
    
    # 黄色预警：剩余 < 20%
    if used_percent is not None:
        remaining = 100 - float(used_percent)
        if remaining < 20:
            return "warn", f"余量低于20%：剩余 {remaining:.2f}%"
    
    return "ok", "余量正常"


def resolve_exit(
    task_type: str,
    ledger_projection_or_entries: Any,
    *,
    human_confirm_deepseek: bool = False,
    policy: Optional[Dict[str, Any]] = None,
    now: Optional[datetime] = None,
) -> Dict[str, Any]:
    """解析出口路由决议。

    参数:
        task_type: 任务类型标识
        ledger_projection_or_entries: 账本投影字典或条目列表
        human_confirm_deepseek: 是否已获得人工确认可使用 DeepSeek
        policy: 策略配置字典，为 None 时不自动加载（由调用方决定）
        now: 快照新鲜度判定的当前时间（datetime，默认当前 UTC），便于测试注入

    返回:
        结构化结果字典，含 exit, allowed, reason, fuse_level, requires_human_confirm

    约束:
        - Token Plan 用完切 DeepSeek 必须仍走人工确认参数；不得做成静默自动切换
        - 用完即停；缺测记 null；不自动付费
        - 当推荐 deepseek 但 human_confirm_deepseek=False：allowed=False，
          exit 不得变为已批准的 deepseek 调用
        - 不得实现「静默看到千问 critical 就自动改走 deepseek」
    """
    if policy is None:
        policy = load_policy()
    
    if now is None:
        now = _utc_now()
    elif now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)

    try:
        max_age_hours = float(
            policy.get("snapshot_max_age_hours", DEFAULT_SNAPSHOT_MAX_AGE_HOURS)
        )
    except (TypeError, ValueError):
        max_age_hours = DEFAULT_SNAPSHOT_MAX_AGE_HOURS

    task_mapping: Dict[str, str] = policy.get("task_type_mapping", {})
    
    # 未登记任务类型：不再静默落到 priority_order[0]，须走新问题兜底流程
    if task_type not in task_mapping:
        return {
            "exit": "unregistered_task_type",
            "allowed": False,
            "reason": (
                f"任务类型 {task_type!r} 未在 task_type_mapping 登记；"
                "请走新问题兜底流程（登记 → 人工确认 → 沉淀规则），不得静默落到默认出口"
            ),
            "fuse_level": "blocked",
            "requires_human_confirm": True,
        }

    # 确定首选出口
    preferred_exit = task_mapping[task_type]
    
    # 检查是否为禁用出口
    if preferred_exit in DISABLED_EXITS:
        return {
            "exit": preferred_exit,
            "allowed": False,
            "reason": f"出口 {preferred_exit} 已被管家策略禁用",
            "fuse_level": "blocked",
            "requires_human_confirm": False,
        }
    
    # 本地脚本不需要查余量
    if preferred_exit == "local_script":
        return {
            "exit": "local_script",
            "allowed": True,
            "reason": "本地确定性脚本优先",
            "fuse_level": "ok",
            "requires_human_confirm": False,
        }
    
    # DeepSeek 作为首选时：人工确认必须先于余量判定，避免缺测路径绕过确认语义
    if preferred_exit == "deepseek":
        if not human_confirm_deepseek:
            return {
                "exit": "blocked_pending_human_confirm",
                "allowed": False,
                "reason": "DeepSeek 需要人工确认后才可使用",
                "fuse_level": "pending_confirm",
                "requires_human_confirm": True,
            }
        fuse_level, fuse_reason = _evaluate_provider(
            ledger_projection_or_entries, "deepseek", max_age_hours, now
        )
        if fuse_level == "unknown":
            return {
                "exit": "deepseek",
                "allowed": False,
                "reason": f"已获人工确认但仍缺测，不自动付费出口：{fuse_reason}",
                "fuse_level": "unknown",
                "requires_human_confirm": False,
            }
        if fuse_level == "critical":
            return {
                "exit": "deepseek",
                "allowed": False,
                "reason": f"DeepSeek 红色熔断，用完即停：{fuse_reason}",
                "fuse_level": "critical",
                "requires_human_confirm": False,
            }
        return {
            "exit": "deepseek",
            "allowed": True,
            "reason": f"DeepSeek 已获人工确认，{fuse_reason}",
            "fuse_level": fuse_level,
            "requires_human_confirm": False,
        }

    # 评估首选出口的余量状态（含快照新鲜度检查）
    fuse_level, fuse_reason = _evaluate_provider(
        ledger_projection_or_entries, preferred_exit, max_age_hours, now
    )

    # 缺测处理：不自动选付费出口
    if fuse_level == "unknown":
        return {
            "exit": preferred_exit,
            "allowed": False,
            "reason": f"缺测，不自动选付费出口：{fuse_reason}",
            "fuse_level": "unknown",
            "requires_human_confirm": False,
        }

    # 熔断处理：用完即停。不得静默自动切换到 deepseek。
    # 若已人工确认，可显式建议 deepseek（仍非静默自动切流）。
    if fuse_level == "critical":
        if preferred_exit == "qwen_token_plan" and human_confirm_deepseek:
            ds_level, ds_reason = _evaluate_provider(
                ledger_projection_or_entries, "deepseek", max_age_hours, now
            )
            if ds_level in {"ok", "warn"}:
                return {
                    "exit": "deepseek",
                    "allowed": True,
                    "reason": (
                        f"千问红色熔断且已获人工确认，改建议 DeepSeek：{fuse_reason}；"
                        f"DeepSeek 状态：{ds_reason}"
                    ),
                    "fuse_level": ds_level,
                    "requires_human_confirm": False,
                }
            return {
                "exit": "blocked_pending_human_confirm" if ds_level == "unknown" else "deepseek",
                "allowed": False,
                "reason": (
                    f"千问红色熔断且已获人工确认，但 DeepSeek 不可用：{ds_reason}"
                ),
                "fuse_level": ds_level if ds_level != "unknown" else "critical",
                "requires_human_confirm": ds_level == "unknown",
            }
        return {
            "exit": preferred_exit,
            "allowed": False,
            "reason": f"红色熔断，用完即停：{fuse_reason}",
            "fuse_level": "critical",
            "requires_human_confirm": preferred_exit == "qwen_token_plan",
        }

    return {
        "exit": preferred_exit,
        "allowed": True,
        "reason": f"任务类型分派至 {preferred_exit}，{fuse_reason}",
        "fuse_level": fuse_level,
        "requires_human_confirm": False,
    }


def gate(
    task_type: str,
    ledger_projection_or_entries: Any = None,
    *,
    human_confirm_deepseek: bool = False,
    policy: Optional[Dict[str, Any]] = None,
    now: Optional[datetime] = None,
) -> Dict[str, Any]:
    """统一预算门禁：各调用入口先门禁、后真正调用模型。

    在 resolve_exit 结果上附加:
        - allowed=True           → decision="proceed",   exit_code=0
        - requires_human_confirm → decision="ask_human", exit_code=4
          （DeepSeek 未获人工确认、未登记任务类型）
        - 其余不允许             → decision="stop",      exit_code=3
          （熔断、缺测、快照过期、禁用出口）

    约束:
        - ledger 未传入或条目缺失一律按缺测（unknown）处理，不用 0 冒充；
        - 不做静默切 DeepSeek；不自动付费。
    """
    if policy is None:
        policy = load_policy()
    resolution = resolve_exit(
        task_type,
        ledger_projection_or_entries,
        human_confirm_deepseek=human_confirm_deepseek,
        policy=policy,
        now=now,
    )
    if resolution.get("allowed"):
        decision, exit_code = "proceed", EXIT_CODE_PROCEED
    elif resolution.get("requires_human_confirm"):
        decision, exit_code = "ask_human", EXIT_CODE_ASK_HUMAN
    else:
        decision, exit_code = "stop", EXIT_CODE_STOP
    result: Dict[str, Any] = {"task_type": task_type}
    result.update(resolution)
    result["decision"] = decision
    result["exit_code"] = exit_code
    return result


def _load_ledger_arg(ledger_json: Optional[str]) -> Any:
    """解析 --ledger-json：文件路径或 JSON 字符串；未传返回空投影。"""
    if not ledger_json:
        return {}
    ledger_path = Path(ledger_json)
    if ledger_path.is_file():
        with open(ledger_path, "r", encoding="utf-8") as f:
            return json.load(f)
    return json.loads(ledger_json)


def _main_gate(argv: List[str]) -> None:
    """gate 子命令：打印门禁 JSON，并以 exit_code 作为进程退出码。"""
    parser = argparse.ArgumentParser(
        prog="model_routing.py gate",
        description="余量路由预算门禁（decision/exit_code）",
    )
    parser.add_argument("--task-type", required=True, help="任务类型标识")
    parser.add_argument(
        "--ledger-json",
        default=None,
        help="账本投影 JSON 字符串或文件路径",
    )
    parser.add_argument(
        "--human-confirm-deepseek",
        action="store_true",
        default=False,
        help="是否已获得人工确认可使用 DeepSeek",
    )
    parser.add_argument(
        "--policy-path",
        default=None,
        help="策略配置文件路径（默认读仓库 config/model_routing_policy.json）",
    )
    parser.add_argument(
        "--now",
        default=None,
        help="注入当前时间（ISO8601），默认真实 UTC；用于确定性测试",
    )
    args = parser.parse_args(argv)

    policy = load_policy(args.policy_path)
    now: Optional[datetime] = None
    if args.now is not None:
        now = _parse_iso_datetime(args.now)
        if now is None:
            parser.error(f"--now 无法解析为 ISO8601 时间: {args.now!r}")

    try:
        ledger = _load_ledger_arg(args.ledger_json)
    except json.JSONDecodeError as exc:
        parser.error(f"--ledger-json 不是合法 JSON: {exc}")

    result = gate(
        args.task_type,
        ledger,
        human_confirm_deepseek=args.human_confirm_deepseek,
        policy=policy,
        now=now,
    )
    print(json.dumps(result, ensure_ascii=False, indent=2))
    raise SystemExit(int(result["exit_code"]))


def main() -> None:
    """CLI 入口。

    兼容原用法:
        python3.11 scripts/model_routing.py --task-type X [--ledger-json ...]
    新增门禁子命令（进程退出码即 exit_code：0=proceed, 3=stop, 4=ask_human）:
        python3.11 scripts/model_routing.py gate --task-type X [--ledger-json ...]
    """
    argv = sys.argv[1:]
    if argv and argv[0] == "gate":
        _main_gate(argv[1:])
        return
    parser = argparse.ArgumentParser(description="余量路由策略 CLI（resolve，兼容旧用法）")
    parser.add_argument("--task-type", required=True, help="任务类型标识")
    parser.add_argument(
        "--ledger-json",
        default=None,
        help="账本投影 JSON 字符串或文件路径",
    )
    parser.add_argument(
        "--human-confirm-deepseek",
        action="store_true",
        default=False,
        help="是否已获得人工确认可使用 DeepSeek",
    )
    parser.add_argument(
        "--policy-path",
        default=None,
        help="策略配置文件路径（默认读仓库 config/model_routing_policy.json）",
    )
    
    args = parser.parse_args(argv)
    
    policy = load_policy(args.policy_path)
    
    # 解析账本投影
    ledger_data: Any = {}
    if args.ledger_json:
        ledger_path = Path(args.ledger_json)
        if ledger_path.is_file():
            with open(ledger_path, "r", encoding="utf-8") as f:
                ledger_data = json.load(f)
        else:
            ledger_data = json.loads(args.ledger_json)
    
    result = resolve_exit(
        args.task_type,
        ledger_data,
        human_confirm_deepseek=args.human_confirm_deepseek,
        policy=policy,
    )
    
    print(json.dumps(result, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
