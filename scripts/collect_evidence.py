#!/usr/bin/env python3
"""Run a check and emit a fail-closed Markdown evidence package."""
from __future__ import annotations
import argparse, shlex, subprocess, sys, time
from datetime import datetime, timezone
from pathlib import Path

COMMAND_TIMEOUT = 300


def _run_git(repo: Path, *args: str, fallback: str, empty: str | None = None) -> str:
    try:
        result = subprocess.run(["git", *args], cwd=repo, text=True, capture_output=True, check=False, timeout=10)
    except (OSError, subprocess.TimeoutExpired):
        return fallback
    if result.returncode != 0:
        return fallback
    return result.stdout.strip() or empty or fallback

def _tail(value: str) -> str:
    lines = value.splitlines()
    return "\n".join(lines[-40:]) if lines else "(no output)"

def _safe(value: str, repo: Path) -> str:
    return value.replace(str(repo), "<REPO_ROOT>")

def collect(repo: Path, command: str) -> tuple[str, int]:
    head = _run_git(repo, "rev-parse", "--short", "HEAD", fallback="NO_GIT")
    diff_summary = _run_git(repo, "diff", "--stat", fallback="NO_GIT", empty="CLEAN")
    started = time.monotonic()
    argv = []
    try:
        argv = shlex.split(command)
        if not argv:
            raise ValueError("empty command")
        result = subprocess.run(argv, cwd=repo, text=True, capture_output=True, check=False, timeout=COMMAND_TIMEOUT)
        returncode, stdout, stderr = result.returncode, result.stdout, result.stderr
    except subprocess.TimeoutExpired:
        returncode, stdout, stderr = 124, "", f"Command timed out after {COMMAND_TIMEOUT}s"
    except (OSError, ValueError) as exc:
        returncode, stdout, stderr = 1, "", str(exc)
    elapsed = time.monotonic() - started
    verdict = "VERIFIED_PASS" if returncode == 0 else "FAILED"
    lines = ["# Evidence Package", "", f"- Timestamp: {datetime.now(timezone.utc).astimezone().isoformat(timespec='seconds')}", "- Repository: <REPO_ROOT>", f"- HEAD: {head}", f"- Diff: {_safe(diff_summary, repo)}", f"- Command: {_safe(shlex.join(argv), repo)}", f"- Exit code: {returncode}", f"- Duration seconds: {elapsed:.3f}", f"- Verdict: {verdict}", "", "## stdout (last 40 lines)", "", "```text", _safe(_tail(stdout), repo), "```", "", "## stderr (last 40 lines)", "", "```text", _safe(_tail(stderr), repo), "```"]
    return "\n".join(lines) + "\n", returncode

def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo", type=Path, default=Path.cwd())
    parser.add_argument("--cmd", required=True)
    parser.add_argument("--out", type=Path)
    args = parser.parse_args(argv)
    evidence, returncode = collect(args.repo.resolve(), args.cmd)
    if args.out:
        args.out.write_text(evidence, encoding="utf-8")
    else:
        sys.stdout.write(evidence)
    return 0 if returncode == 0 else 1

if __name__ == "__main__":
    raise SystemExit(main())
