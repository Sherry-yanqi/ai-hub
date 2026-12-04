#!/usr/bin/env python3
"""系统操作地图路径校验：文档里标注的仓库路径必须在仓库中真实存在。

    python3 scripts/guards/ops_map_paths.py [--doc docs/ops-map.md] [--root .]

只检查带「仓库路径」标注的路径，以及本图中的相对 Markdown 链接。
机器路径、接口、入口和绝对主机路径不在本检查范围内，避免把 Vault
运行时产物或未核实的主机位置误当成仓库文件。

路径缺失时退出码 1，并指出是哪一条、哪个路径。
文件缺失或用法错误时退出码 2。
"""
from __future__ import annotations

import argparse
import re
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable
from urllib.parse import unquote, urlparse

ROOT = Path(__file__).resolve().parent.parent.parent
DEFAULT_DOC = ROOT / "docs" / "ops-map.md"

HEADING_RE = re.compile(r"^(#{2,6})\s+(.+?)\s*$")
FENCE_RE = re.compile(r"^\s*(```|~~~)")
REPO_LABEL_RE = re.compile(r"仓库路径")
MACHINE_LABEL_RE = re.compile(r"机器路径")
BACKTICK_RE = re.compile(r"`([^`]+)`")
LINK_RE = re.compile(r"\[([^\]]+)\]\(([^)]+)\)")
BARE_PATH_BULLET_RE = re.compile(r"^\s*[-*]\s*`([^`]+)`\s*$")


@dataclass(frozen=True)
class PathRef:
    entry: str
    path: str
    line_no: int
    kind: str  # "labeled" or "link"


def _heading_title(raw: str) -> str:
    return re.sub(r"^[0-9]+[\.、]\s*", "", raw).strip()


def _is_skipped_target(target: str) -> bool:
    text = target.strip()
    if not text or text.startswith("#"):
        return True
    parsed = urlparse(text)
    if parsed.scheme in {"http", "https", "mailto", "ftp"}:
        return True
    if text.startswith("//"):
        return True
    return False


def _is_machine_or_non_repo(target: str) -> bool:
    text = target.strip().strip("'\"")
    if not text:
        return True
    if text.startswith(("/", "~", "\\")) or re.match(r"^[A-Za-z]:[\\/]", text):
        return True
    if "://" in text or text.startswith("cockpit:") or text.startswith("/api/"):
        return True
    if re.match(r"^https?://", text, re.IGNORECASE):
        return True
    if "<" in text or ">" in text:
        return True
    # host:port or command lines are not repo paths
    if " " in text or re.search(r":\d{2,5}$", text):
        return True
    return False


def _looks_like_repo_path(target: str) -> bool:
    text = target.strip().strip("'\"")
    if _is_machine_or_non_repo(text) or _is_skipped_target(text):
        return False
    if text in {".", ".."}:
        return False
    if "/" in text or text.startswith("."):
        return True
    return bool(re.search(r"\.[A-Za-z0-9]{1,8}$", text))


def _normalize_repo_path(target: str) -> str:
    text = unquote(target.strip())
    text = text.split("#", 1)[0].split("?", 1)[0].strip()
    text = text.strip("'\"")
    return text


def extract_repo_path_refs(text: str, doc_path: Path) -> list[PathRef]:
    """从地图正文提取应存在于仓库中的路径引用。"""
    refs: list[PathRef] = []
    entry = "文首"
    in_fence = False
    pending_repo_list = False

    def add(entry_name: str, raw: str, line_no: int, kind: str) -> None:
        path = _normalize_repo_path(raw)
        if not path or not _looks_like_repo_path(path):
            return
        refs.append(PathRef(entry=entry_name, path=path, line_no=line_no, kind=kind))

    for line_no, raw in enumerate(text.splitlines(), start=1):
        stripped = raw.strip()
        if FENCE_RE.match(stripped):
            in_fence = not in_fence
            pending_repo_list = False
            continue
        if in_fence:
            continue
        heading = HEADING_RE.match(stripped)
        if heading:
            entry = _heading_title(heading.group(2))
            pending_repo_list = False
            continue
        if not stripped:
            pending_repo_list = False
            continue
        if MACHINE_LABEL_RE.search(stripped) and not REPO_LABEL_RE.search(stripped):
            pending_repo_list = False
            continue
        if REPO_LABEL_RE.search(stripped):
            pending_repo_list = True
            for match in BACKTICK_RE.findall(stripped):
                add(entry, match, line_no, "labeled")
            continue
        if pending_repo_list:
            bare = BARE_PATH_BULLET_RE.match(raw)
            if bare:
                add(entry, bare.group(1), line_no, "labeled")
                continue
            pending_repo_list = False
        for label, href in LINK_RE.findall(stripped):
            if _is_skipped_target(href) or _is_machine_or_non_repo(href):
                continue
            add(f"{entry} · 链接「{label}」", href, line_no, "link")

    return refs


def _unique_refs(refs: Iterable[PathRef]) -> list[PathRef]:
    seen: set[tuple[str, str]] = set()
    unique: list[PathRef] = []
    for ref in refs:
        key = (ref.entry, ref.path)
        if key in seen:
            continue
        seen.add(key)
        unique.append(ref)
    return unique


def check_paths(text: str, doc_path: Path, root: Path) -> list[str]:
    """返回问题列表。空列表表示通过。"""
    root = root.resolve()
    doc_path = doc_path.resolve()
    refs = _unique_refs(extract_repo_path_refs(text, doc_path))
    labeled = [ref for ref in refs if ref.kind == "labeled"]
    issues: list[str] = []
    if not labeled:
        issues.append(f"文档 {doc_path.name} 未发现任何「仓库路径」标注，无法核验。")
        return issues

    for ref in refs:
        if ref.kind == "link":
            candidate = Path(ref.path)
            if not candidate.is_absolute():
                candidate = (doc_path.parent / ref.path)
            try:
                resolved = candidate.resolve()
            except OSError:
                issues.append(f"条目「{ref.entry}」第 {ref.line_no} 行：链接路径无法解析「{ref.path}」")
                continue
        else:
            rel = Path(ref.path)
            if rel.is_absolute():
                issues.append(f"条目「{ref.entry}」第 {ref.line_no} 行：仓库路径不能是绝对路径「{ref.path}」")
                continue
            resolved = (root / rel).resolve()
        try:
            resolved.relative_to(root)
        except ValueError:
            # Links may be written relative to the doc and still fall inside the repo
            # after resolve(); if they escape the repo, that is a failure.
            issues.append(
                f"条目「{ref.entry}」第 {ref.line_no} 行：路径「{ref.path}」不在仓库根目录内"
            )
            continue
        if not resolved.exists():
            display = ref.path
            try:
                display = str(resolved.relative_to(root))
            except ValueError:
                display = ref.path
            kind = "链接" if ref.kind == "link" else "仓库路径"
            issues.append(f"条目「{ref.entry}」：{kind}不存在「{display}」（第 {ref.line_no} 行）")
    return issues


def run(argv: list[str] | None = None, out=None, err=None) -> int:
    out = sys.stdout if out is None else out
    err = sys.stderr if err is None else err
    parser = argparse.ArgumentParser(description="核验系统操作地图中的仓库路径是否真实存在。")
    parser.add_argument("--doc", default=str(DEFAULT_DOC), help="要检查的地图文档（默认 docs/ops-map.md）")
    parser.add_argument("--root", default=str(ROOT), help="仓库根目录")
    args = parser.parse_args(argv)
    doc = Path(args.doc)
    root = Path(args.root)
    if not doc.is_file():
        print(f"系统操作地图路径检查：找不到文档 {doc}", file=err)
        return 2
    if not root.is_dir():
        print(f"系统操作地图路径检查：找不到仓库根目录 {root}", file=err)
        return 2
    text = doc.read_text(encoding="utf-8")
    issues = check_paths(text, doc, root)
    if issues:
        print(f"系统操作地图路径检查：阻断。{doc.name} 中有路径缺失或越界：", file=err)
        for issue in issues:
            print(f"  - {issue}", file=err)
        return 1
    labeled = [ref for ref in _unique_refs(extract_repo_path_refs(text, doc.resolve())) if ref.kind == "labeled"]
    print(f"系统操作地图路径检查：通过。已核验仓库路径 {len(labeled)} 条。", file=out)
    return 0


def main() -> int:
    return run(sys.argv[1:])


if __name__ == "__main__":
    sys.exit(main())
