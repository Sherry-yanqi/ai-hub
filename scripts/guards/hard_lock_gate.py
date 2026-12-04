#!/usr/bin/env python3
"""机器硬锁门禁：敏感数据防外发 + 跨助手权限边界。

默认只读告警（退出码 0，不拦住合并）。只有 --mode enforce 或环境变量
HARD_LOCK_ENFORCE=1 / HARD_LOCK_MODE=enforce 时才阻断。一周观察与切换标准
见 docs/hard-lock-alert-week.md。

复用 guards.outbound_guard.scan_outbound_payload，不重复实现规则。
报告只含路径、规则和修复方向，不打印密钥、账单或证件原文。
"""
from __future__ import annotations

import argparse
import ipaddress
import json
import os
import re
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit

ROOT = Path(__file__).resolve().parent.parent.parent
if str(ROOT / "scripts") not in sys.path:
    sys.path.insert(0, str(ROOT / "scripts"))

from guards.assistant_boundary_guard import (  # noqa: E402
    UNCOVERED_ENTRYPOINTS,
    scan_boundary_paths,
)
from guards.outbound_guard import scan_outbound_payload  # noqa: E402

ALERT, ENFORCE = "alert", "enforce"
MODES = (ALERT, ENFORCE)
TEXT_SUFFIXES = {
    ".py", ".md", ".sh", ".yml", ".yaml", ".json", ".txt", ".html",
    ".toml", ".ini", ".cfg", ".example", ".css", ".xml",
}
SKIP_PARTS = {".git", "__pycache__", ".pytest_cache", "node_modules", ".mypy_cache"}
GUARD_SOURCE = "scripts/guards/outbound_guard.py"
OFFICIAL_API_HOSTS = frozenset({
    "generativelanguage.googleapis.com",
    "dashscope.aliyuncs.com",
    "api.github.com",
})
DOC_NETWORKS = tuple(
    ipaddress.ip_network(item)
    for item in ("192.0.2.0/24", "198.51.100.0/24", "203.0.113.0/24", "2001:db8::/32")
)
DOC_REMEDIATION = {
    "credential": "删除或替换为占位符/环境变量引用，不要把密钥提交进仓；修复后重跑本门禁。",
    "personal_privacy": "删除或脱敏未公开的财务与身份信息（卡号、证件、账单、手机号等），不要在报告里回显原文。",
    "employer_internal": "删除雇主/公司内部资料，或改为仅本地离线处理，禁止外发外部模型。",
    "infrastructure": "去掉私网地址、调试快照或敏感路径；公开文档 API 地址与 RFC 文档 IP 已被豁免。",
    "permission": "将脚本或工作流改回该助手的授权范围，参见 AGENTS.md 与 assistant_boundary_guard 策略表。",
    "scan_error": "检查该文件是否含无法解析的 URL/异常内容；先修复文件再重跑扫描。",
}
URL_RE = re.compile(r"https?://[^\s<>\"'`)\]]+", re.IGNORECASE)
IPV4_RE = re.compile(r"(?<!\d)(?:\d{1,3}\.){3}\d{1,3}(?!\d)")
IPV6_DOC_RE = re.compile(r"(?i)\b2001:db8[0-9a-f:]*\b")


@dataclass
class Finding:
    check: str
    path: str
    rule_id: str
    category: str
    remediation: str
    scope: str = "product"

    def safe_message(self) -> str:
        return (
            f"hard-lock {self.check} path={self.path} rule={self.category}/{self.rule_id} "
            f"scope={self.scope} fix={self.remediation}"
        )

    def as_dict(self) -> dict:
        return {
            "check": self.check,
            "path": self.path,
            "rule_id": self.rule_id,
            "category": self.category,
            "scope": self.scope,
            "remediation": self.remediation,
        }


def resolve_mode(cli_mode: str | None = None, env: dict | None = None) -> str:
    """命令行 --mode 优先，其次 HARD_LOCK_MODE / HARD_LOCK_ENFORCE，默认 alert。"""
    if cli_mode in MODES:
        return cli_mode
    data = os.environ if env is None else env
    flag = str(data.get("HARD_LOCK_ENFORCE", "")).strip().lower()
    if flag in {"1", "true", "yes", "on"}:
        return ENFORCE
    named = str(data.get("HARD_LOCK_MODE", "")).strip().lower()
    if named in MODES:
        return named
    return ALERT


def classify_scope(rel: str) -> str:
    posix = rel.replace("\\", "/")
    if posix == GUARD_SOURCE:
        return "guard_source"
    if posix.startswith("tests/") or "/tests/" in posix:
        return "tests"
    if posix.startswith("docs/") or posix.endswith(".md"):
        return "docs"
    return "product"


def _in_doc_network(text: str) -> bool:
    try:
        addr = ipaddress.ip_address(text.split("%", 1)[0].strip("[]"))
    except ValueError:
        return False
    return any(addr in network for network in DOC_NETWORKS)


def _official_url_spans(text: str) -> list[tuple[int, int]]:
    spans: list[tuple[int, int]] = []
    for match in URL_RE.finditer(text):
        raw = match.group(0).rstrip(".,);]}")
        try:
            parts = urlsplit(raw)
        except ValueError:
            continue
        host = (parts.hostname or "").lower()
        if host not in OFFICIAL_API_HOSTS:
            continue
        if parts.username is not None or parts.password is not None or "@" in (parts.netloc or ""):
            continue
        query = (parts.query or "").lower()
        if any(key in query for key in ("token=", "key=", "secret=", "password=", "access_token=")):
            continue
        spans.append((match.start(), match.start() + len(raw)))
    return spans


def _doc_ip_spans(text: str) -> list[tuple[int, int]]:
    spans: list[tuple[int, int]] = []
    for match in IPV4_RE.finditer(text):
        if _in_doc_network(match.group(0)):
            spans.append(match.span())
    for match in IPV6_DOC_RE.finditer(text):
        if _in_doc_network(match.group(0)):
            spans.append(match.span())
    return spans


def _covered(start: int, end: int, spans: list[tuple[int, int]]) -> bool:
    return any(not (end <= a or start >= b) for a, b in spans)


def should_suppress(rel: str, category: str, rule_id: str, start: int, end: int, text: str) -> bool:
    """内置误报抑制。只覆盖文档 API、RFC 文档 IP，以及规则源文件中的规则字面量。"""
    official = _official_url_spans(text)
    if category == "credential" and _covered(start, end, official):
        return True
    if category == "infrastructure" and rule_id in {"ipv4_public", "ipv4_private", "ipv6"}:
        if _covered(start, end, _doc_ip_spans(text)):
            return True
    if rel.replace("\\", "/") == GUARD_SOURCE and category in {"employer_internal", "infrastructure"}:
        return True
    return False


def _list_scan_files(root: Path) -> list[Path]:
    root = Path(root)
    files: list[Path] = []
    if (root / ".git").exists() or (root / ".git").is_file():
        done = subprocess.run(
            ["git", "-C", str(root), "ls-files", "--cached", "--others", "--exclude-standard"],
            capture_output=True,
            text=True,
            check=False,
        )
        if done.returncode == 0:
            for line in done.stdout.splitlines():
                path = root / line
                if path.is_file():
                    files.append(path)
            return files
    for path in root.rglob("*"):
        if not path.is_file():
            continue
        if any(part in SKIP_PARTS for part in path.parts):
            continue
        if path.suffix.lower() in TEXT_SUFFIXES or path.name in {"AGENTS.md", "Makefile"}:
            files.append(path)
    return files


def _is_text(path: Path) -> bool:
    if path.suffix.lower() in TEXT_SUFFIXES or path.name in {"AGENTS.md", "Makefile", "Dockerfile"}:
        return True
    # git-listed files with unknown suffix: skip obvious binaries
    if path.suffix.lower() in {".png", ".jpg", ".jpeg", ".gif", ".webp", ".ico", ".pdf", ".zip", ".gz", ".whl", ".pyc"}:
        return False
    try:
        chunk = path.read_bytes()[:800]
    except OSError:
        return False
    return b"\0" not in chunk


def scan_outbound_tree(root: Path) -> list[Finding]:
    findings: list[Finding] = []
    for path in _list_scan_files(root):
        if not _is_text(path):
            continue
        rel = _rel(root, path)
        try:
            text = path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            continue
        try:
            result = scan_outbound_payload(text, channel="content_export")
        except Exception as exc:  # noqa: BLE001 — 必须兜住 urlsplit 等解析异常
            findings.append(
                Finding(
                    check="scan_error",
                    path=rel,
                    rule_id=type(exc).__name__,
                    category="scan_error",
                    remediation=DOC_REMEDIATION["scan_error"] + f" ({type(exc).__name__})",
                    scope=classify_scope(rel),
                )
            )
            continue
        if result.allowed:
            continue
        scope = classify_scope(rel)
        for hit in result.hits:
            if should_suppress(rel, hit.category, hit.rule_id, hit.start, hit.end, text):
                continue
            findings.append(
                Finding(
                    check="outbound",
                    path=rel,
                    rule_id=hit.rule_id,
                    category=hit.category,
                    remediation=DOC_REMEDIATION.get(hit.category, DOC_REMEDIATION["credential"]),
                    scope=scope,
                )
            )
    return findings


def scan_all(root: Path) -> list[Finding]:
    findings = scan_outbound_tree(root)
    for item in scan_boundary_paths(root):
        findings.append(
            Finding(
                check="boundary",
                path=item.path,
                rule_id=item.rule_id,
                category=item.category,
                remediation=item.remediation,
                scope=classify_scope(item.path),
            )
        )
    return findings


def summarize(findings: list[Finding]) -> dict:
    counts = {
        "findings": len(findings),
        "outbound": sum(1 for item in findings if item.check == "outbound"),
        "boundary": sum(1 for item in findings if item.check == "boundary"),
        "scan_errors": sum(1 for item in findings if item.check == "scan_error"),
        "product": sum(1 for item in findings if item.scope == "product"),
        "tests": sum(1 for item in findings if item.scope == "tests"),
        "docs": sum(1 for item in findings if item.scope == "docs"),
        "guard_source": sum(1 for item in findings if item.scope == "guard_source"),
    }
    return counts


def format_report(mode: str, findings: list[Finding], *, verbose: bool = False) -> str:
    counts = summarize(findings)
    lines = []
    if mode == ALERT:
        lines.append(
            "hard-lock: ALERT-ONLY（只读告警，不拦住合并）。"
            "确认误报并写满一周记录前，不得切换 HARD_LOCK_ENFORCE。"
        )
    else:
        lines.append("hard-lock: ENFORCE（阻断模式）。存在发现项时退出码为 1。")
    lines.append(
        "summary: "
        + " ".join(f"{key}={value}" for key, value in counts.items())
    )
    visible = [
        item for item in findings
        if verbose or item.scope in {"product", "docs", "guard_source"}
    ]
    if not verbose and counts["tests"]:
        lines.append(f"tests 范围发现 {counts['tests']} 条（默认折叠，使用 --verbose 查看）。")
    for item in visible:
        lines.append(item.safe_message())
    lines.append(
        "hard-lock summary "
        f"mode={mode} findings={counts['findings']} outbound={counts['outbound']} "
        f"boundary={counts['boundary']} scan_errors={counts['scan_errors']} "
        f"product={counts['product']} tests={counts['tests']}"
    )
    return "\n".join(lines) + "\n"


def run(argv: list[str] | None = None, out=None, err=None, env: dict | None = None) -> int:
    out = sys.stdout if out is None else out
    err = sys.stderr if err is None else err
    parser = argparse.ArgumentParser(description="机器硬锁门禁（默认只读告警，不拦住合并）。")
    parser.add_argument("--mode", choices=MODES, help="alert（默认）或 enforce（阻断，默认关闭）")
    parser.add_argument("--root", default=None, help="扫描根目录，默认仓库根目录")
    parser.add_argument("--report", default=None, help="把脱敏 JSON 报告写到该路径")
    parser.add_argument("--verbose", action="store_true", help="逐条列出 tests 范围的发现项")
    args = parser.parse_args(argv)
    mode = resolve_mode(args.mode, env)
    root = Path(args.root) if args.root else ROOT
    if not root.is_dir():
        print(f"hard-lock: 找不到根目录 {root}", file=err)
        return 2
    findings = scan_all(root)
    text = format_report(mode, findings, verbose=args.verbose)
    print(text, end="", file=out)
    if args.report:
        payload = {
            "mode": mode,
            "root": str(root),
            "counts": summarize(findings),
            "findings": [item.as_dict() for item in findings],
            "uncovered_entrypoints": list(UNCOVERED_ENTRYPOINTS),
        }
        report_path = Path(args.report)
        report_path.parent.mkdir(parents=True, exist_ok=True)
        report_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    if mode == ENFORCE and findings:
        return 1
    return 0


def _rel(root: Path, path: Path) -> str:
    try:
        return path.resolve().relative_to(Path(root).resolve()).as_posix()
    except ValueError:
        return path.as_posix()


def main() -> int:
    return run(sys.argv[1:])


if __name__ == "__main__":
    sys.exit(main())
