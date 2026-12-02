#!/usr/bin/env python3
"""Operator-clicked Qwen deep dive for one public GitHub repository.

Token Plan calls stay behind an explicit operator_click trigger. Cron and
other automated callers are rejected before any model request.
"""

from __future__ import annotations

import json
import os
import re
from datetime import datetime, timezone
from pathlib import Path

if __package__:
    from .architecture_briefing import public_model_context, scrub_public
    from .qwen_curate import call_llm_json, qwen_base_url
    from .repo_profile import build_profile
else:
    from architecture_briefing import public_model_context, scrub_public
    from qwen_curate import call_llm_json, qwen_base_url
    from repo_profile import build_profile

OPERATOR_CLICK = "operator_click"
DEEP_DIVE = {"强烈建议深研", "按需了解", "暂不投入"}
ARCH_FIT = {"建议纳入体系", "局部借鉴思路", "暂不纳入"}
ARCH_TARGET = {
    "ai-hub / 技能流水线",
    "本地与云端混合网关",
    "量化投资研究系统",
    "科研与知识自动化",
    "仅作技术视野",
}
RETURN_RE = re.compile(r"预期收益|预期年化|预期回报|预计收益|预计年化")


class InteractiveOnly(RuntimeError):
    """The caller did not present the operator-click trigger."""


class LlmUnconfigured(RuntimeError):
    """No model credential is configured, so nothing was called."""


def omit_expected_return(value: str) -> str:
    if not isinstance(value, str):
        return ""
    kept = []
    for part in re.split(r"(?<=[。！？\n])", value):
        if part and not RETURN_RE.search(part):
            kept.append(part)
    return "".join(kept).strip()


def _clean(value: object, limit: int) -> str:
    text = omit_expected_return(value if isinstance(value, str) else "")
    return scrub_public(text)[:limit].strip()


def _choice(value: object, allowed: set[str]) -> str:
    text = value.strip() if isinstance(value, str) else ""
    return text if text in allowed else ""


def normalize_fields(raw: object) -> dict:
    item = raw if isinstance(raw, dict) else {}
    nested = item.get("items")
    if isinstance(nested, list) and nested and isinstance(nested[0], dict):
        item = nested[0]
    readme_has_number = bool(re.search(r"\d", _clean(item.get("what_it_does"), 400)))
    what = _clean(item.get("what_it_does"), 400)
    if readme_has_number and what and "仓库自述，未验证" not in what:
        what = what + "（仓库自述，未验证）"
    return {
        "what_it_does": what,
        "engineering_point": _clean(item.get("engineering_point"), 400),
        "deep_dive": _choice(item.get("deep_dive"), DEEP_DIVE),
        "deep_dive_reason": _clean(item.get("deep_dive_reason"), 200),
        "arch_fit": _choice(item.get("arch_fit"), ARCH_FIT),
        "arch_target": _choice(item.get("arch_target"), ARCH_TARGET),
    }


def _profile_for_prompt(profile: dict | None) -> dict:
    if not isinstance(profile, dict):
        return {"status": "missing", "facts": {}}
    facts = profile.get("facts") if isinstance(profile.get("facts"), dict) else {}
    kept = {}
    for key in ("languages", "topics", "license", "pushed_at", "released_at", "readme_excerpt", "tree", "signals", "dependencies"):
        fact = facts.get(key)
        if not isinstance(fact, dict):
            continue
        kept[key] = {
            "value": fact.get("value"),
            "source": fact.get("source"),
            "fetched_at": fact.get("fetched_at"),
            "verification": fact.get("verification"),
        }
    return {"repo": profile.get("repo"), "status": profile.get("status"), "facts": kept}


def interactive_deep_dive(
    *,
    trigger: object,
    url: str,
    hub: Path,
    api_key: str,
    profile: dict | None = None,
    model: str = "qwen-plus",
    call=None,
    base_url: str | None = None,
) -> dict:
    """Call the model only after an operator click. Any other trigger returns first."""
    if trigger != OPERATOR_CLICK:
        raise InteractiveOnly("interactive_only")
    if not isinstance(api_key, str) or not api_key.strip():
        raise LlmUnconfigured("llm_unconfigured")
    caller = call or call_llm_json
    context = public_model_context(hub)
    material = json.dumps(_profile_for_prompt(profile), ensure_ascii=False)[:4000]
    messages = [
        {
            "role": "system",
            "content": (
                "你是源码阅读助手。只根据给定的公开仓库画像和红线原文摘录，写一段中文介绍。\n"
                "不要写预期收益、预期年化、回报率或任何收益数字。\n"
                "画像或 README 里出现的数字必须写成「仓库自述，未验证」，不要把它当成已核实事实。\n"
                "不要索要或复述密钥、日志、本机路径或雇主资料。\n"
                "严格输出 JSON："
                '{"what_it_does":"","engineering_point":"","deep_dive":"按需了解",'
                '"deep_dive_reason":"","arch_fit":"局部借鉴思路","arch_target":"仅作技术视野"}'
            ),
        },
        {
            "role": "user",
            "content": "仓库：" + url + "\n\n【红线原文】\n" + context + "\n\n【公开画像】\n" + material,
        },
    ]
    raw = caller(messages, api_key.strip(), (base_url or qwen_base_url()), model, 90)
    return {
        "trigger": OPERATOR_CLICK,
        "url": url,
        "called_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "model": model,
        "usage": None,
        "fields": normalize_fields(raw),
    }


def save_deep_dive(directory: Path, record: dict) -> Path:
    if directory.name != "outputs":
        raise ValueError("refusing to write outside outputs")
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / "repo_deep_dives.json"
    current: dict = {}
    if path.is_file() and not path.is_symlink():
        try:
            loaded = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            loaded = {}
        if isinstance(loaded, dict):
            current = loaded
    url = record.get("url")
    if not isinstance(url, str) or not url:
        raise ValueError("missing_url")
    current[url] = {
        "trigger": OPERATOR_CLICK,
        "called_at": record.get("called_at"),
        "model": record.get("model"),
        "usage": None,
        "fields": record.get("fields") if isinstance(record.get("fields"), dict) else {},
    }
    temporary = path.with_suffix(".json.tmp")
    temporary.write_text(json.dumps(current, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    temporary.replace(path)
    return path


def configured_api_key() -> str:
    return os.environ.get("DASHSCOPE_API_KEY", "").strip()
