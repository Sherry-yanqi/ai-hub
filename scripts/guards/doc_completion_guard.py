#!/usr/bin/env python3
"""完成声明门禁：任何「已完成」都要有三处对账证据，缺一则阻断。

只使用 Python 标准库。两种模式：

全仓模式（CI 默认）
    python3 scripts/guards/doc_completion_guard.py [--doc docs/system-upgrade-plan.md]
    扫描文档里所有「状态：已完成」的条目，逐条要求同时具备：
      1) PR 号 + CI 通过说明（如 `PR #37`、`validate` CI 通过）；
      2) 线上 / 部署验活记录（验活关键词 + 实查日期，不接受文档快照自证）；
      3) 文档同步记录（文档与实时状态源核对并落盘）。
    待实施 / 进行中 / 未开始 / 未生效等条目不检查。

单任务验收模式（助手在口头或书面声明「已完成」之前必跑）
    python3 scripts/guards/doc_completion_guard.py --task <关键词> --pr <PR号> \
        --verify-record <验活记录路径或说明> [--ci-status pass|fail] [--doc 路径]
    强制三项：PR 的 CI 全绿（未传 --ci-status 时用 `gh pr view` 查询）、验活记录存在、
    文档里该任务状态为已完成且引用了同一个 PR 号并通过上面的逐条检查。

退出码：0 通过；1 被阻断（缺证据 / 状态不一致）；2 用法或输入错误。
"""
from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
from dataclasses import dataclass, field
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
DEFAULT_DOC = ROOT / "docs" / "system-upgrade-plan.md"

HEADING_RE = re.compile(r"^(#{2,4})\s+(.+?)\s*$")
FENCE_RE = re.compile(r"^\s*(```|~~~)")
DONE_RE = re.compile(r"^\s*(?:[-*]\s*)?(?:\*\*)?状态[：:]\s*(?:\*\*)?\s*已完成")
ONLINE_PENDING_RE = re.compile(r"^\s*(?:[-*]\s*)?(?:\*\*)?状态[：:]\s*(?:\*\*)?\s*已上线（待终审）")
STATUS_WHITELIST = (
    "计划中", "进行中", "已测试", "已上线（待终审）", "已完成", "必验项未核到", "未核到", "待实施",
)

STATUS_RE = re.compile(r"^\s*(?:[-*]\s*)?(?:\*\*)?状态[：:]")

# 明确的 PR 引用：`PR #37`、`PR#37`、`pull/37`、或 1–6 位数字的 `#37`（Ruleset 的 8 位 ID 不算）。
PR_REF_RE = re.compile(r"(?:\bPR\s*#\d+|/pull/\d+|(?<![\w#])#\d{1,6}(?!\d))", re.IGNORECASE)
CI_PASS_RE = re.compile(
    r"(?:\bCI\b|validate|检查|流水线|Actions)[^\n]{0,40}(?:通过|全绿|绿灯|成功|success|passed|green)"
    r"|(?:通过|全绿|绿灯|success|passed|green)[^\n]{0,20}(?:\bCI\b|validate)",
    re.IGNORECASE,
)
LIVE_KEYWORD_RE = re.compile(r"线上验活|部署验活|线上核验|实时验活|线上实时|实查|最近核验|验活记录")
DATE_RE = re.compile(r"\d{4}-\d{2}-\d{2}")
SNAPSHOT_ONLY_RE = re.compile(r"文档快照|文档自证|历史快照")
DOC_SYNC_RE = re.compile(r"文档同步|文档对账|文档已与.{0,12}核对")

MISSING_HINTS = {
    "PR": "缺少 PR 号：补上合并该条目的 PR 引用（如 `PR #37`）。",
    "CI": "缺少 CI 通过说明：写明该 PR 的 `validate` CI 通过（以 Actions 实测结果为准）。",
    "LIVE": "缺少线上/部署验活记录：补上验活关键词和实查日期（如「线上核验：Ruleset #id 实查 2026-12-04 00:34」），"
            "不能只凭文档快照或历史记录自证。",
    "DOC": "缺少文档同步记录：补上「文档同步：…与实时状态源核对并落盘」。",
}
MISSING_NAMES = {"PR": "PR 号", "CI": "CI 通过说明", "LIVE": "线上/部署验活记录", "DOC": "文档同步记录"}


@dataclass
class Section:
    title: str
    start_line: int
    lines: list[tuple[int, str]] = field(default_factory=list)

    @property
    def text(self) -> str:
        return "\n".join(line for _, line in self.lines)

    @property
    def completed(self) -> bool:
        return any(DONE_RE.match(line) for _, line in self.lines)

    @property
    def has_status(self) -> bool:
        return any(STATUS_RE.match(line) for _, line in self.lines)

    @property
    def status_line(self) -> str:
        for _, line in self.lines:
            if STATUS_RE.match(line):
                return line.strip()
        return ""


@dataclass
class Violation:
    section: str
    line: int
    missing: list[str]

    def render(self) -> str:
        names = "、".join(MISSING_NAMES[m] for m in self.missing)
        hints = "\n".join(f"    - {MISSING_HINTS[m]}" for m in self.missing)
        return f"  × 条目「{self.section}」（第 {self.line} 行）标为已完成，但缺少：{names}\n{hints}"


def parse_sections(text: str) -> list[Section]:
    sections: list[Section] = []
    current: Section | None = None
    in_fence = False
    for number, line in enumerate(text.splitlines(), start=1):
        if FENCE_RE.match(line):
            in_fence = not in_fence
            continue
        if in_fence:
            continue
        heading = HEADING_RE.match(line)
        if heading:
            current = Section(title=heading.group(2), start_line=number)
            sections.append(current)
            continue
        if current is not None:
            current.lines.append((number, line))
    return sections


def _live_evidence(section: Section) -> bool:
    for _, line in section.lines:
        if LIVE_KEYWORD_RE.search(line) and DATE_RE.search(line) and not SNAPSHOT_ONLY_RE.search(line):
            return True
    return False


def missing_evidence(section: Section) -> list[str]:
    text = section.text
    missing = []
    if not PR_REF_RE.search(text):
        missing.append("PR")
    if not CI_PASS_RE.search(text):
        missing.append("CI")
    if not _live_evidence(section):
        missing.append("LIVE")
    if not DOC_SYNC_RE.search(text):
        missing.append("DOC")
    return missing


def check_text(text: str) -> tuple[list[Violation], list[str]]:
    """返回 (违规列表, 已通过的已完成条目名)。"""
    violations: list[Violation] = []
    passed: list[str] = []
    for section in parse_sections(text):
        if ONLINE_PENDING_RE.match(section.status_line or ""):
            # 已上线（待终审）不是最终已完成，不进入完成放行集合。
            continue
        if not section.completed:
            continue
        missing = missing_evidence(section)
        if missing:
            violations.append(Violation(section.title, section.start_line, missing))
        else:
            passed.append(section.title)
    if passed or any(s.completed for s in parse_sections(text)):
        ok, msg = check_alerts_inbox()
        if not ok:
            violations.append(Violation(f"alerts-inbox ({msg})", 0, ["ALERTS"]))
    return violations, passed



def check_alerts_inbox() -> tuple[bool, str]:
    """完成门禁读取告警收件箱；缺失/异常/未解决告警均阻断，不得视为无告警。"""
    try:
        import alerts_inbox
    except ImportError:
        scripts = Path(__file__).resolve().parents[1]
        if str(scripts) not in sys.path:
            sys.path.insert(0, str(scripts))
        import alerts_inbox
    path = alerts_inbox.inbox_path()
    if not path.exists():
        return False, "告警收件箱缺失，不可放行"
    try:
        inbox = alerts_inbox.load_inbox(path)
        alerts_inbox.validate_inbox(inbox)
    except alerts_inbox.AlertsInboxError as exc:
        return False, f"告警数据异常，不可放行：{exc}"
    except Exception as exc:  # noqa: BLE001
        return False, f"告警数据异常，不可放行：{type(exc).__name__}"
    unresolved = alerts_inbox.unresolved_alerts(inbox)
    if unresolved:
        return False, f"存在 {len(unresolved)} 条未解决告警，不可声明完成"
    return True, "告警收件箱无可阻断项"




# ------------------------------------------------------------------ 单任务模式

def fetch_ci_status(pr: int, runner=subprocess.run) -> tuple[bool, str]:
    """用 gh 查询 PR 的检查结果。查不到一律视为未通过，不猜测。"""
    try:
        done = runner(["gh", "pr", "view", str(pr), "--json", "statusCheckRollup"],
                      capture_output=True, text=True, timeout=60)
    except (OSError, subprocess.SubprocessError) as exc:
        return False, f"无法调用 gh 查询 PR #{pr}（{type(exc).__name__}）；请用 --ci-status 传入已核实的结果"
    if done.returncode != 0:
        return False, f"gh 查询 PR #{pr} 失败（退出码 {done.returncode}）；请用 --ci-status 传入已核实的结果"
    try:
        rollup = json.loads(done.stdout).get("statusCheckRollup") or []
    except (json.JSONDecodeError, AttributeError):
        return False, f"gh 返回的 PR #{pr} 检查结果无法解析"
    if not rollup:
        return False, f"PR #{pr} 没有任何检查记录，不能算 CI 全绿"
    bad = []
    validate_ok = False
    for item in rollup:
        name = item.get("name") or item.get("context") or "?"
        verdict = (item.get("conclusion") or item.get("state") or item.get("status") or "").upper()
        if verdict in ("SUCCESS", "SKIPPED", "NEUTRAL"):
            if name == "validate" and verdict == "SUCCESS":
                validate_ok = True
            continue
        bad.append(f"{name}={verdict or '未知'}")
    if bad:
        return False, f"PR #{pr} 存在未通过或未完成的检查：{', '.join(bad)}"
    if not validate_ok:
        return False, f"PR #{pr} 没有 `validate` 检查成功的记录"
    return True, f"PR #{pr} 的检查全部通过（含 validate）"


def check_verify_record(value: str, base: Path) -> tuple[bool, str]:
    candidate = Path(value)
    for path in ([candidate] if candidate.is_absolute() else [Path.cwd() / candidate, base / candidate]):
        if path.is_file():
            content = path.read_text(encoding="utf-8", errors="replace")
            if not content.strip():
                return False, f"验活记录文件为空：{value}"
            if not DATE_RE.search(content):
                return False, f"验活记录文件里没有实查日期：{value}"
            return True, f"验活记录文件存在：{value}"
    if LIVE_KEYWORD_RE.search(value) and DATE_RE.search(value) and not SNAPSHOT_ONLY_RE.search(value):
        return True, "验活说明含验活关键词与实查日期"
    return False, ("验活记录不成立：路径不存在，说明里也没有「验活关键词 + 实查日期」，"
                   "或仅凭文档快照自证")


def check_task(doc_text: str, task: str, pr: int) -> tuple[bool, list[str]]:
    sections = [s for s in parse_sections(doc_text) if task.lower() in s.title.lower()]
    if not sections:
        return False, [f"文档里找不到标题含「{task}」的条目，不能声明完成。"]
    completed = [s for s in sections if s.completed]
    if not completed:
        found = "；".join(f"「{s.title}」当前 {s.status_line or '没有状态行'}" for s in sections)
        return False, [f"文档状态与完成声明不一致：{found}。先在文档里补证据并标为已完成。"]
    problems: list[str] = []
    for section in completed:
        refs = {int(re.search(r"\d+", m.group(0)).group(0)) for m in PR_REF_RE.finditer(section.text)}
        missing = missing_evidence(section)
        if pr in refs and not missing:
            return True, [f"文档条目「{section.title}」已完成且引用 PR #{pr}，三处证据齐全。"]
        if pr not in refs:
            problems.append(f"条目「{section.title}」没有引用本次验收的 PR #{pr}（文档引用：{sorted(refs) or '无'}）。")
        if missing:
            problems.append(Violation(section.title, section.start_line, missing).render())
    return False, problems


# ------------------------------------------------------------------------- CLI

def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="完成声明门禁：已完成必须有三处对账证据。")
    parser.add_argument("--doc", default=str(DEFAULT_DOC), help="要检查的文档路径（默认 docs/system-upgrade-plan.md）")
    parser.add_argument("--task", help="单任务验收：条目标题里的关键词")
    parser.add_argument("--pr", type=int, help="单任务验收：对应 PR 号")
    parser.add_argument("--verify-record", help="单任务验收：验活记录文件路径或说明")
    parser.add_argument("--ci-status", choices=("pass", "fail"), help="离线传入 CI 结论；不传则用 gh 查询")
    return parser


def run(argv: list[str], ci_runner=subprocess.run, out=None, err=None) -> int:
    out = out or sys.stdout
    err = err or sys.stderr
    args = build_parser().parse_args(argv)
    doc = Path(args.doc)
    try:
        text = doc.read_text(encoding="utf-8")
    except OSError as exc:
        print(f"完成声明门禁：无法读取 {doc}（{type(exc).__name__}）", file=err)
        return 2

    if args.task is None:
        if args.pr is not None or args.verify_record or args.ci_status:
            print("完成声明门禁：--pr/--verify-record/--ci-status 只能和 --task 一起使用", file=err)
            return 2
        violations, passed = check_text(text)
        if violations:
            print(f"完成声明门禁：阻断。{len(violations)} 个「已完成」条目缺少三处对账证据（{doc.name}）：", file=err)
            for violation in violations:
                print(violation.render(), file=err)
            print("修复方向：补齐证据后再标已完成；证据拿不到就把状态改回「进行中」或「待实施」。", file=err)
            return 1
        print(f"完成声明门禁：通过。{len(passed)} 个「已完成」条目证据齐全：{'、'.join(passed) or '（无）'}", file=out)
        return 0

    if args.pr is None or not args.verify_record:
        print("完成声明门禁：单任务验收必须同时提供 --pr 和 --verify-record", file=err)
        return 2
    failures: list[str] = []
    if args.ci_status == "pass":
        ci_ok, ci_msg = True, f"PR #{args.pr} CI 状态由调用方传入：pass"
    elif args.ci_status == "fail":
        ci_ok, ci_msg = False, f"PR #{args.pr} CI 状态由调用方传入：fail"
    else:
        ci_ok, ci_msg = fetch_ci_status(args.pr, ci_runner)
    record_ok, record_msg = check_verify_record(args.verify_record, doc.resolve().parent.parent)
    doc_ok, doc_msgs = check_task(text, args.task, args.pr)
    print(f"[①CI 全绿]       {'通过' if ci_ok else '未通过'}：{ci_msg}", file=out if ci_ok else err)
    print(f"[②验活记录]      {'通过' if record_ok else '未通过'}：{record_msg}", file=out if record_ok else err)
    print(f"[③文档状态一致]  {'通过' if doc_ok else '未通过'}：", file=out if doc_ok else err)
    for message in doc_msgs:
        print(f"    {message}", file=out if doc_ok else err)
    if ci_ok and record_ok and doc_ok:
        print(f"完成声明门禁：通过。可以声明「{args.task}」已完成（PR #{args.pr}）。", file=out)
        return 0
    print(f"完成声明门禁：阻断。「{args.task}」三项检查未全部通过，禁止口头或书面声明已完成。", file=err)
    return 1


def main() -> int:
    return run(sys.argv[1:])


if __name__ == "__main__":
    sys.exit(main())
