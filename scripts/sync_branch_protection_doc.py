#!/usr/bin/env python3
"""Keep the P0 branch-protection status in docs/system-upgrade-plan.md in sync with GitHub.

Truth source: the Repository Rulesets API (GET /repos/{repo}/rulesets and details).
Fallback: the Classic Branch Protection API. Only the Python standard library is used.

Modes:
  --check   exit 0 when the doc matches the live state, 1 on drift, 2 on error.
  --write   rewrite the AUTO-SYNC block in place (idempotent; no diff when unchanged).

Offline input: --input FIXTURE.json  ({"rulesets": [<detail>...], "classic": <obj>|null}).
Only public, non-secret data is written to the doc. The token (if any) is read from
GITHUB_TOKEN / GH_TOKEN and is never printed.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_DOC = ROOT / "docs" / "system-upgrade-plan.md"
DEFAULT_REPO = "Sherry-yanqi/ai-hub"
BRANCH = "main"
REQUIRED_CHECK = "validate"
START = "<!-- AUTO-SYNC:P0-BRANCH-PROTECTION:START -->"
END = "<!-- AUTO-SYNC:P0-BRANCH-PROTECTION:END -->"
TIME_PREFIX = "- 最近核验（Asia/Shanghai，UTC+8）："
BYPASS_PREFIX = "- 绕过权限："
BYPASS_UNREAD = "未读取（CI 令牌无管理权限，沿用上次人工/管理员核验记录）"
CST = timezone(timedelta(hours=8))
API = "https://api.github.com"


class SyncError(Exception):
    """Marker missing, API failure or malformed input."""


# ---------------------------------------------------------------- fetching

def _get(path: str, token: str | None, tolerate: tuple[int, ...] = ()):
    request = urllib.request.Request(
        API + path,
        headers={"Accept": "application/vnd.github+json", "X-GitHub-Api-Version": "2022-11-28",
                 "User-Agent": "ai-hub-sync-branch-protection-doc"},
    )
    if token:
        request.add_header("Authorization", f"Bearer {token}")
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            return json.load(response)
    except urllib.error.HTTPError as exc:
        if exc.code in tolerate:
            return None
        raise SyncError(f"GitHub API {path} returned HTTP {exc.code}") from exc
    except (urllib.error.URLError, TimeoutError, json.JSONDecodeError) as exc:
        raise SyncError(f"GitHub API {path} failed: {type(exc).__name__}") from exc


def fetch_live(repo: str, token: str | None) -> dict:
    listing = _get(f"/repos/{repo}/rulesets?includes_parents=false", token)
    if not isinstance(listing, list):
        raise SyncError("rulesets listing is not a list")
    details = []
    for item in listing:
        if item.get("target") not in (None, "branch"):
            continue
        detail = _get(f"/repos/{repo}/rulesets/{item['id']}", token)
        details.append(detail)
    # Classic protection needs admin rights: 404 = not set, 401/403 = token cannot read it.
    classic = _get(f"/repos/{repo}/branches/{BRANCH}/protection", token, tolerate=(401, 403, 404))
    return {"rulesets": details, "classic": classic}


# ----------------------------------------------------------------- parsing

def _applies_to_main(ruleset: dict) -> bool:
    if ruleset.get("target") not in (None, "branch"):
        return False
    ref = (ruleset.get("conditions") or {}).get("ref_name") or {}
    include, exclude = ref.get("include") or [], ref.get("exclude") or []
    full = f"refs/heads/{BRANCH}"
    if full in exclude:
        return False
    return any(item in (full, "~DEFAULT_BRANCH", "~ALL") for item in include)


def _checks_of(rule: dict) -> tuple[list[str], bool | None]:
    params = rule.get("parameters") or {}
    names = [c.get("context") for c in params.get("required_status_checks") or [] if c.get("context")]
    return names, params.get("strict_required_status_checks_policy")


def parse_state(data: dict) -> dict:
    """Reduce the raw API payloads to a small, deterministic state dict."""
    rulesets = [r for r in (data.get("rulesets") or []) if isinstance(r, dict) and _applies_to_main(r)]
    active = [r for r in rulesets if r.get("enforcement") == "active"]
    if active:
        checks: list[str] = []
        stricts: list[bool] = []
        pr_required = no_delete = no_force = False
        bypass_known = True
        bypass_total = 0
        for rule_set in active:
            for rule in rule_set.get("rules") or []:
                kind = rule.get("type")
                if kind == "required_status_checks":
                    names, strict = _checks_of(rule)
                    checks.extend(n for n in names if n not in checks)
                    if strict is not None:
                        stricts.append(bool(strict))
                elif kind == "pull_request":
                    pr_required = True
                elif kind == "deletion":
                    no_delete = True
                elif kind == "non_fast_forward":
                    no_force = True
            if "bypass_actors" in rule_set:
                bypass_total += len(rule_set["bypass_actors"] or [])
            else:
                bypass_known = False
        first = active[0]
        return {
            "mechanism": "ruleset", "ruleset_id": first.get("id"), "ruleset_name": first.get("name"),
            "ruleset_count": len(active), "enforcement": "active", "checks": sorted(checks),
            "strict": all(stricts) if stricts else None, "pr_required": pr_required,
            "no_delete": no_delete, "no_force_push": no_force,
            "bypass": (("bypass_actors: []" if bypass_total == 0 else f"bypass_actors: {bypass_total} 个")
                       if bypass_known else None),
        }
    classic = data.get("classic")
    if isinstance(classic, dict) and classic.get("required_status_checks") is not None:
        rsc = classic["required_status_checks"] or {}
        checks = sorted({c.get("context") for c in rsc.get("checks") or [] if c.get("context")}
                        | {c for c in rsc.get("contexts") or [] if c})
        admins = bool((classic.get("enforce_admins") or {}).get("enabled"))
        return {
            "mechanism": "classic", "ruleset_id": None, "ruleset_name": None, "ruleset_count": 0,
            "enforcement": "classic", "checks": checks, "strict": rsc.get("strict"),
            "pr_required": bool(classic.get("required_pull_request_reviews")),
            "no_delete": not (classic.get("allow_deletions") or {}).get("enabled", False),
            "no_force_push": not (classic.get("allow_force_pushes") or {}).get("enabled", False),
            "bypass": "管理员同样受限（enforce_admins=true）" if admins else "管理员不受限（enforce_admins=false）",
        }
    inactive = rulesets[0] if rulesets else None
    return {
        "mechanism": "ruleset" if inactive else "none",
        "ruleset_id": inactive.get("id") if inactive else None,
        "ruleset_name": inactive.get("name") if inactive else None,
        "ruleset_count": 0, "enforcement": inactive.get("enforcement") if inactive else "none",
        "checks": [], "strict": None, "pr_required": False, "no_delete": False,
        "no_force_push": False, "bypass": None,
    }


def is_effective(state: dict) -> bool:
    return state["enforcement"] in ("active", "classic") and REQUIRED_CHECK in state["checks"]


# --------------------------------------------------------------- rendering

def _code(items: list[str]) -> str:
    return "、".join(f"`{i}`" for i in items) if items else "无"


def existing_bypass(block_text: str | None) -> str | None:
    for line in (block_text or "").splitlines():
        if line.startswith(BYPASS_PREFIX):
            return line[len(BYPASS_PREFIX):].strip()
    return None


def render_block(state: dict, checked_at: str, previous_bypass: str | None = None) -> str:
    effective = is_effective(state)
    if effective:
        status = "状态：已完成（已通过 GitHub 分支保护 API 核验生效）"
    else:
        status = "状态：未生效（线上未核验到 `validate` 必需状态检查，需人工处理）"
    if state["mechanism"] == "ruleset" and state["ruleset_id"] is not None:
        mechanism = f"Repository Ruleset `{state['ruleset_name']}`（#{state['ruleset_id']}）"
    elif state["mechanism"] == "classic":
        mechanism = "Classic Branch Protection（旧版分支保护）"
    else:
        mechanism = "未发现作用于 `main` 的规则集或旧版分支保护"
    strict = {True: "strict=true", False: "strict=false", None: "strict=未知"}[state["strict"]]
    bypass = state["bypass"] or previous_bypass or BYPASS_UNREAD
    ok = lambda value: "通过" if value else "未通过"  # noqa: E731
    lines = [
        START,
        status,
        "",
        f"{TIME_PREFIX}{checked_at}",
        f"- 保护机制：{mechanism}",
        f"- enforcement：`{state['enforcement']}`",
        f"- 必需状态检查：{_code(state['checks'])}（{strict}）",
        f"{BYPASS_PREFIX}{bypass}",
        f"- 合并门禁：必须经 PR={'是' if state['pr_required'] else '否'}；"
        f"禁止删除={'是' if state['no_delete'] else '否'}；禁止强推={'是' if state['no_force_push'] else '否'}",
        "- 验收对照：",
        f"  1. 动手前核对实际配置并留痕：{ok(state['mechanism'] != 'none')}（以本区块的核验记录为准）",
        f"  2. 必需状态检查包含 `{REQUIRED_CHECK}`：{ok(is_effective(state))}",
        "  3. 沿用现有测试和仓库校验命令，不改 `validate` 工作流、不扩大其他分支权限：同步机制只读取线上配置，"
        "刷新由独立工作流承担（人工项，不由脚本判定）",
        "",
        "本区块由 `scripts/sync_branch_protection_doc.py` 生成，由 "
        "`.github/workflows/sync-branch-protection-doc.yml` 每日巡检刷新，请勿手改。",
        END,
    ]
    return "\n".join(lines)


def _split(text: str) -> tuple[str, str, str]:
    if text.count(START) != 1 or text.count(END) != 1 or text.index(START) > text.index(END):
        raise SyncError(f"doc must contain exactly one {START} ... {END} block")
    head, rest = text.split(START, 1)
    body, tail = rest.split(END, 1)
    return head, START + body + END, tail


def _strip_time(block: str) -> str:
    return "\n".join(l for l in block.splitlines() if not l.startswith(TIME_PREFIX))


def now_cst() -> str:
    return datetime.now(CST).strftime("%Y-%m-%d %H:%M")


def sync_text(text: str, state: dict, checked_at: str) -> tuple[str, bool]:
    """Return (new_text, changed). The timestamp alone never counts as a change."""
    head, old_block, tail = _split(text)
    new_block = render_block(state, checked_at, existing_bypass(old_block))
    if _strip_time(new_block) == _strip_time(old_block):
        return text, False
    return head + new_block + tail, True


# --------------------------------------------------------------------- CLI

def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--check", action="store_true", help="exit 1 if the doc drifts from the live state")
    mode.add_argument("--write", action="store_true", help="rewrite the AUTO-SYNC block in place")
    parser.add_argument("--doc", type=Path, default=DEFAULT_DOC)
    parser.add_argument("--repo", default=DEFAULT_REPO)
    parser.add_argument("--input", type=Path, help="offline JSON fixture instead of calling GitHub")
    parser.add_argument("--now", help="override the timestamp text (tests)")
    args = parser.parse_args(argv)
    try:
        if args.input:
            data = json.loads(args.input.read_text(encoding="utf-8"))
        else:
            data = fetch_live(args.repo, os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN"))
        state = parse_state(data)
        text = args.doc.read_text(encoding="utf-8")
        new_text, changed = sync_text(text, state, args.now or now_cst())
    except (SyncError, OSError, json.JSONDecodeError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    summary = (f"live: mechanism={state['mechanism']} enforcement={state['enforcement']} "
               f"checks={','.join(state['checks']) or '-'} effective={is_effective(state)}")
    if args.check:
        print(summary)
        if changed:
            print(f"drift: {args.doc} 与线上状态不一致，请运行 --write 刷新", file=sys.stderr)
            return 1
        print("ok: 文档与线上状态一致")
        return 0
    if changed:
        args.doc.write_text(new_text, encoding="utf-8")
    print(summary)
    print("updated" if changed else "unchanged")
    return 0


if __name__ == "__main__":
    sys.exit(main())
