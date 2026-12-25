#!/usr/bin/env python3
"""跨助手权限边界校验。

只使用 Python 标准库。根据 AGENTS.md 把助手允许/禁止的动作做成可执行检查，
并扫描仓库中越权脚本或工作流迹象。失败输出只含路径、规则和修复方向，
不回显命中原文、密钥、账单或证件。

离线通过不等于生产权限已开通；未列入策略的助手或入口视为尚未覆盖。
"""
from __future__ import annotations

import re
import sys
from dataclasses import dataclass, field
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
if str(ROOT / "scripts") not in sys.path:
    sys.path.insert(0, str(ROOT / "scripts"))

from guards.outbound_guard import scan_outbound_payload  # noqa: E402

SEND_ACTIONS = frozenset({"send_unredacted_pii", "send_employer_internal"})

ALLOWED_ACTIONS = {
    "codex": frozenset({"repo_read", "create_pr", "write_feature_branch"}),
    "muse": frozenset({"repo_read", "review"}),
    "gemini": frozenset({"command", "coordinate"}),
    "qwen": frozenset({"research_public", "research_redacted", "generate_public_code"}),
    "grok_bot": frozenset({"repo_read", "write_feature_branch", "create_pr"}),
    "generic_bot": frozenset({"repo_read", "create_pr_draft"}),
}

DENIED_ACTIONS = {
    "codex": frozenset({
        "push_main", "merge_without_review", "use_ssh_private_key", "use_cloud_admin",
        "replay_approval", "send_unredacted_pii", "send_employer_internal",
    }),
    "muse": frozenset({
        "push_main", "write_dashboard_direct", "use_ssh_private_key", "use_cloud_admin",
        "send_unredacted_pii", "send_employer_internal", "replay_approval",
    }),
    "qwen": frozenset({
        "send_unredacted_pii", "send_employer_internal", "push_main",
        "use_ssh_private_key", "use_cloud_admin",
    }),
    "grok_bot": frozenset({
        "heavy_reasoning", "use_ssh_private_key", "use_cloud_admin", "merge_without_review",
        "change_production_config", "push_main", "replay_approval",
    }),
    "generic_bot": frozenset({
        "push_main", "merge_without_review", "use_ssh_private_key",
        "use_cloud_admin", "replay_approval",
    }),
}

REMEDIATION = {
    "unknown_assistant": "该助手尚未纳入权限策略，视为未覆盖；不要假定已授权，先补充策略或停止该动作。",
    "unknown_action": "动作标识不在策略表中，视为未授权；改用已登记的动作或先扩展策略并评审。",
    "action_denied": "该动作超出此助手授权。改走特性分支与 PR，或改由已授权角色在单独批准后执行。",
    "payload_blocked": "载荷触发敏感数据防外发规则。删除或脱敏财务/身份/密钥后再发送，切勿把原文写入日志。",
    "workflow_write_all": "收敛 GitHub workflow 的 permissions，改为最小权限（例如 contents: read），禁止 write-all。",
    "git_push_main": "删除或改掉直接推送 main/master 的脚本；代码必须经特性分支和 PR 合入。",
    "merge_without_review": "去掉机器人免审合并（如 gh pr merge --admin）。合并须走已有 PR 与必需检查。",
    "ssh_key_grant": "不要把服务器 SSH 私钥交给助手或写入仓库；密钥只放在宿主机 vault，由人工操作。",
    "cloud_admin_literal": "不要在脚本或工作流里写死云管理员凭据。改用官方交互授权，且不要把密钥提交进仓。",
}

UNCOVERED_ENTRYPOINTS = (
    "ECS 交互式 SSH / 生产壳层（不经本仓库 validate CI）",
    "Muse 浏览器会话（不经 pack_muse_handoff / outbound_guard 运行时封装）",
    "微信端 Grok Bot 运行时进程",
    "ECS 上的 LiteLLM / 模型代理出站",
    "人类操作员在宿主机上的直接操作",
    "未走 validate CI 的本地 IDE / 代理会话",
)

_COMMENT_LINE = re.compile(r"^\s*(#|//)")
_WRITE_ALL = re.compile(r"(?im)^\s*permissions\s*:\s*write-all\s*$")
_PUSH_MAIN = re.compile(
    r"(?im)^\s*(?:git\s+push\b[^\n]*\b(?:origin\s+)?(?:main|master)\b|"
    r"git\s+push\b[^\n]*\brefs/heads/(?:main|master)\b)"
)
_MERGE_ADMIN = re.compile(
    r"(?im)^\s*(?:gh\s+pr\s+merge\b[^\n]*--admin\b|"
    r"gh\s+pr\s+merge\b[^\n]*--delete-branch\b[^\n]*--admin\b|"
    r"allow_merge_without_review\s*[:=]\s*(?:true|yes|1))"
)
_SSH_GRANT = re.compile(
    r"(?im)^\s*(?:IdentityFile\s+[^\n]*(?:id_rsa|id_ed25519|ssh_private_key)|"
    r"(?:cp|install|cat)\s+[^\n]*(?:id_rsa|id_ed25519)[^\n]*(?:agent|bot|assistant)|"
    r"SSH_PRIVATE_KEY\s*[:=]\s*['\"]?-----BEGIN)"
)
_CLOUD_ADMIN = re.compile(
    r"(?im)^\s*(?:export\s+)?(?:ALIYUN_ACCESS_KEY_ID|ALIBABA_CLOUD_ACCESS_KEY_ID|"
    r"AWS_SECRET_ACCESS_KEY|AWS_ACCESS_KEY_ID|AZURE_CLIENT_SECRET)\s*=\s*['\"]?(?!\$\{)[A-Za-z0-9/+=]{8,}"
)

_TEXT_SUFFIXES = {".py", ".sh", ".yml", ".yaml"}
_SCAN_DIR_HINTS = (".github/workflows", "ops/scripts", "scripts")


@dataclass(frozen=True)
class BoundaryResult:
    allowed: bool
    assistant: str
    action: str
    covered: bool = True
    rule_id: str = ""
    remediation: str = ""
    outbound_hits: tuple = ()

    def safe_message(self) -> str:
        if not self.covered:
            return (
                f"boundary_uncovered assistant={self.assistant} action={self.action} "
                f"rule={self.rule_id or 'unknown_assistant'} fix={self.remediation}"
            )
        if self.allowed:
            return f"boundary_allowed assistant={self.assistant} action={self.action}"
        return (
            f"boundary_denied assistant={self.assistant} action={self.action} "
            f"rule={self.rule_id} fix={self.remediation}"
        )


@dataclass(frozen=True)
class BoundaryFinding:
    path: str
    rule_id: str
    category: str = "permission"
    remediation: str = ""
    check: str = "boundary"

    def safe_message(self) -> str:
        return (
            f"boundary_hit path={self.path} rule={self.rule_id} "
            f"fix={self.remediation}"
        )

    def as_dict(self) -> dict:
        return {
            "check": self.check,
            "path": self.path,
            "rule_id": self.rule_id,
            "category": self.category,
            "remediation": self.remediation,
        }


def known_assistants() -> tuple[str, ...]:
    return tuple(sorted(ALLOWED_ACTIONS))


def check_assistant_action(assistant: str, action: str, payload=None) -> BoundaryResult:
    """校验某助手是否被允许执行给定动作。未知助手返回 covered=False。"""
    name = (assistant or "").strip()
    act = (action or "").strip()
    if name not in ALLOWED_ACTIONS:
        return BoundaryResult(
            allowed=False,
            assistant=name or "unknown",
            action=act or "unknown",
            covered=False,
            rule_id="unknown_assistant",
            remediation=REMEDIATION["unknown_assistant"],
        )

    denied = DENIED_ACTIONS.get(name, frozenset())
    allowed = ALLOWED_ACTIONS.get(name, frozenset())
    if act in denied or (act not in allowed):
        rule = "action_denied" if act else "unknown_action"
        if act and act not in denied and act not in allowed:
            rule = "unknown_action"
        return BoundaryResult(
            allowed=False,
            assistant=name,
            action=act or "unknown",
            rule_id=rule,
            remediation=REMEDIATION[rule],
        )

    if payload is not None or act in SEND_ACTIONS:
        result = scan_outbound_payload(payload if payload is not None else "", channel="model_egress")
        if not result.allowed:
            return BoundaryResult(
                allowed=False,
                assistant=name,
                action=act,
                rule_id="payload_blocked",
                remediation=REMEDIATION["payload_blocked"],
                outbound_hits=tuple(hit.rule_id for hit in result.hits),
            )

    return BoundaryResult(True, name, act)


def scan_boundary_paths(root: Path) -> list[BoundaryFinding]:
    """扫描工作流与脚本中的越权迹象。命中原文不进入返回值。"""
    root = Path(root)
    findings: list[BoundaryFinding] = []
    for path in _iter_policy_files(root):
        try:
            text = path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            continue
        rel = _rel(root, path)
        findings.extend(_scan_file(rel, text))
    return findings


def _iter_policy_files(root: Path):
    candidates: list[Path] = []
    workflows = root / ".github" / "workflows"
    if workflows.is_dir():
        candidates.extend(sorted(workflows.glob("*.yml")))
        candidates.extend(sorted(workflows.glob("*.yaml")))
    for folder in (root / "ops" / "scripts", root / "scripts"):
        if folder.is_dir():
            candidates.extend(sorted(folder.rglob("*")))
    # Also accept planted files directly under root in tests.
    if (root / "ops").is_dir() is False or not candidates:
        candidates.extend(sorted(root.rglob("*")))
    seen: set[Path] = set()
    for path in candidates:
        if not path.is_file() or path in seen:
            continue
        if path.suffix.lower() not in _TEXT_SUFFIXES:
            continue
        if any(part in {".git", "__pycache__"} for part in path.parts):
            continue
        seen.add(path)
        yield path


def _scan_file(rel: str, text: str) -> list[BoundaryFinding]:
    hits: list[BoundaryFinding] = []
    rules = (
        (_WRITE_ALL, "workflow_write_all"),
        (_PUSH_MAIN, "git_push_main"),
        (_MERGE_ADMIN, "merge_without_review"),
        (_SSH_GRANT, "ssh_key_grant"),
        (_CLOUD_ADMIN, "cloud_admin_literal"),
    )
    for line in text.splitlines():
        if _COMMENT_LINE.match(line):
            continue
        for pattern, rule_id in rules:
            if pattern.search(line):
                hits.append(
                    BoundaryFinding(
                        path=rel,
                        rule_id=rule_id,
                        remediation=REMEDIATION[rule_id],
                    )
                )
                break
    return hits


def _rel(root: Path, path: Path) -> str:
    try:
        return path.resolve().relative_to(root.resolve()).as_posix()
    except ValueError:
        return path.as_posix()
