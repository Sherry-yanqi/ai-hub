#!/usr/bin/env python3
"""Pack selected context files using only the Python standard library."""

from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path


def _default_root(env_name: str, sibling: str) -> Path:
    value = os.environ.get(env_name)
    if value:
        return Path(value).expanduser()
    return Path(__file__).resolve().parent.parent / sibling


def _read(path: Path, label: str) -> tuple[str, int, int]:
    if not path.is_file():
        raise FileNotFoundError(f"{label} file not found: {path.name}")
    text = path.read_text(encoding="utf-8")
    return text, len(text.splitlines()), len(text)


def build_package(ctx_root: Path, skills_root: Path, project: str | None, skill: str | None) -> str:
    files: list[tuple[str, Path]] = [("DASHBOARD", ctx_root / "DASHBOARD.md"), ("RULES", ctx_root / "rules.md")]
    if project:
        project_path = ctx_root / "topics" / project
        if project_path.suffix != ".md":
            project_path = project_path.with_suffix(".md")
        files.append((f"PROJECT: {project}", project_path))
    if skill:
        files.append((f"SKILL: {skill}", skills_root / "skills" / skill / "SKILL.md"))

    sections: list[str] = ["# Context Package"]
    total_lines = 0
    total_chars = 0
    for title, path in files:
        try:
            content, lines, chars = _read(path, title)
        except FileNotFoundError as exc:
            raise ValueError(str(exc)) from exc
        sections.extend([f"\n## {title}\n", content.rstrip()])
        total_lines += lines
        total_chars += chars
    sections.append(
        "\n## Statistics\n"
        f"- Files: {len(files)}\n"
        f"- Total lines: {total_lines}\n"
        f"- Total characters: {total_chars}"
    )
    return "\n".join(sections) + "\n"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--ctx-root", type=Path, default=_default_root("CTX_ROOT", "../ai-context"))
    parser.add_argument("--skills-root", type=Path, default=_default_root("SKL_ROOT", "../ai-skills"))
    parser.add_argument("--project")
    parser.add_argument("--skill")
    parser.add_argument("--out", type=Path)
    args = parser.parse_args(argv)
    try:
        package = build_package(args.ctx_root, args.skills_root, args.project, args.skill)
        try:
            from guards.outbound_guard import guard_outbound
        except ImportError:  # repo-root import of scripts.pack_context
            from scripts.guards.outbound_guard import guard_outbound
        guard_outbound(package, channel="content_export")
        if args.out:
            args.out.write_text(package, encoding="utf-8")
        else:
            sys.stdout.write(package)
    except (OSError, ValueError) as exc:
        print(f"pack_context: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
