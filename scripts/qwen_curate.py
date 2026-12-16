#!/usr/bin/env python3
"""Two-stage AI radar curation: Qwen filtering -> GitHub README fetch -> Deep technical & architecture empowerment analysis."""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

if __package__:
    from .http_limits import read_http_body
else:
    from http_limits import read_http_body

try:
    from guards.outbound_guard import OutboundBlocked, guard_outbound
except ImportError:  # repo-root import of scripts.qwen_curate
    from scripts.guards.outbound_guard import OutboundBlocked, guard_outbound

BASE_DIR = Path(__file__).resolve().parent.parent
DEFAULT_IN = BASE_DIR / "archives" / "latest_candidates.json"
DEFAULT_HISTORY = BASE_DIR / "archives" / "seen_history.json"
DEFAULT_OUT_JSON = BASE_DIR / "outputs" / "curated_candidates.json"
DEFAULT_OUT_MD = BASE_DIR / "outputs" / "latest_report.md"
DEFAULT_OUT_WX = BASE_DIR / "outputs" / "wechat_digest.txt"
DEDUP_DAYS = 45
ENV_ORIGIN_HOST = "AI_HUB_ORIGIN_HOST"
_ORIGIN_FORBIDDEN_CHARS = "@?/#" + chr(92)
_ORIGIN_HOST_LABEL_RE = re.compile(
    r"^[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?$"
)


def _origin_host_is_valid_ipv4(host: str) -> bool:
    parts = host.split(".")
    if len(parts) != 4:
        return False

    for part in parts:
        if not part or len(part) > 3 or not part.isdigit():
            return False
        if len(part) > 1 and part[0] == "0":
            return False
        if int(part) > 255:
            return False

    return True


def _origin_host_is_valid_hostname(host: str) -> bool:
    if not host or len(host) > 253:
        return False

    for label in host.split("."):
        if not label or len(label) > 63:
            return False
        if not _ORIGIN_HOST_LABEL_RE.match(label):
            return False

    return True


def dashboard_url(env=None) -> str | None:
    """Dashboard link built from AI_HUB_ORIGIN_HOST; None when unset or invalid."""
    if env is None:
        env = os.environ

    raw = env.get(ENV_ORIGIN_HOST)
    if raw is None:
        return None

    value = raw.strip()
    if not value:
        return None

    if any(ch.isspace() for ch in value):
        return None

    if not value.isascii():
        return None

    if any(ch in value for ch in _ORIGIN_FORBIDDEN_CHARS):
        return None

    colon_count = value.count(":")
    if colon_count > 1:
        return None

    if colon_count == 1:
        host, port_text = value.rsplit(":", 1)
        if not port_text or len(port_text) > 5 or not port_text.isdigit():
            return None

        port = int(port_text)
        if not 1 <= port <= 65535:
            return None
    else:
        host = value
        port = None

    if not host:
        return None

    if "." in host and host.replace(".", "").isdigit():
        if not _origin_host_is_valid_ipv4(host):
            return None
    else:
        if not _origin_host_is_valid_hostname(host):
            return None

    netloc = host if port is None else f"{host}:{port}"
    return f"https://{netloc}/ai-hub/dashboard.html"


def load_dotenv(env_path: Path) -> None:
    if not env_path.exists():
        return
    for raw in env_path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        k, v = k.strip(), v.strip().strip('"').strip("'")
        if k and k not in os.environ:
            os.environ[k] = v


def extract_json(text: str) -> dict:
    cleaned = text.strip()
    fence = re.search(r"```(?:json)?\s*(\{.*\})\s*```", cleaned, re.S)
    if fence:
        cleaned = fence.group(1)
    else:
        start, end = cleaned.find("{"), cleaned.rfind("}")
        if start != -1 and end > start:
            cleaned = cleaned[start : end + 1]
    return json.loads(cleaned)


def load_history(path: Path) -> dict[str, dict]:
    if not path.exists():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def filter_unseen(candidates: list[dict], history: dict[str, dict], now: datetime) -> tuple[list[dict], int]:
    fresh: list[dict] = []
    skipped = 0
    for c in candidates:
        url = (c.get("url") or "").rstrip("/")
        rec = history.get(url)
        if rec and rec.get("last_recommended"):
            try:
                prev_dt = datetime.fromisoformat(rec["last_recommended"])
                age = now - prev_dt
                if timedelta(hours=12) < age < timedelta(days=DEDUP_DAYS):
                    skipped += 1
                    continue
            except ValueError:
                pass
        fresh.append(c)
    return fresh, skipped


def select_diverse_candidates(candidates: list[dict], limit: int = 75) -> list[dict]:
    buckets: dict[str, list[dict]] = defaultdict(list)
    for c in candidates:
        buckets[c.get("source") or "other"].append(c)
    keys = list(buckets.keys())
    selected: list[dict] = []
    idx = 0
    while len(selected) < limit:
        added = False
        for k in keys:
            if idx < len(buckets[k]):
                selected.append(buckets[k][idx])
                added = True
                if len(selected) >= limit:
                    break
        if not added:
            break
        idx += 1
    return selected


def qwen_base_url() -> str:
    return os.environ.get("DASHSCOPE_BASE_URL", "https://dashscope.aliyuncs.com/compatible-mode/v1").strip()


def call_llm_json(messages: list[dict], api_key: str, base_url: str, model: str, timeout: int = 110) -> dict:
    if os.environ.get("AI_HUB_SKIP_MODEL_GATE", "").strip() != "1":
        try:
            import model_gate_adapter as mga
            ledger = None
            ledger_path = os.environ.get("AI_HUB_QUOTA_LEDGER_JSON", "").strip()
            if ledger_path:
                try:
                    ledger = json.loads(Path(ledger_path).read_text(encoding="utf-8"))
                except (OSError, ValueError, TypeError) as exc:
                    raise RuntimeError(f"invalid ledger snapshot: {exc}") from exc
            mga.assert_gate_or_raise("research", ledger)
        except Exception as exc:
            raise RuntimeError(f"model gate blocked call_llm_json: {exc}") from exc
    payload = {
        "model": model,
        "temperature": 0.2,
        "response_format": {"type": "json_object"},
        "messages": messages,
    }
    guard_outbound(payload, channel="model_egress")
    endpoint = base_url.rstrip("/") + "/chat/completions"
    req = Request(
        endpoint,
        data=json.dumps(payload).encode("utf-8"),
        headers={
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
        },
        method="POST",
    )
    with urlopen(req, timeout=timeout) as resp:
        body = json.loads(read_http_body(resp).decode("utf-8"))
    return extract_json(body["choices"][0]["message"]["content"])


def clean_readme(raw_md: str, max_chars: int = 5500) -> str:
    # Remove badge lines and raw HTML tags to maximize technical signal density
    lines = []
    for line in raw_md.splitlines():
        s = line.strip()
        if s.startswith("[![") or s.startswith("<img ") or s.startswith("<p align="):
            continue
        lines.append(line)
    text = "\n".join(lines)
    text = re.sub(r"<[^>]+>", " ", text)
    text = re.sub(r"\n{3,}", "\n\n", text).strip()
    return text[:max_chars]


def fetch_project_context(item: dict) -> str:
    url = (item.get("url") or "").strip()
    m = re.match(r"^https?://github\.com/([^/]+)/([^/#?]+)", url)
    if m:
        owner, repo = m.group(1), m.group(2).removesuffix(".git")
        api_url = f"https://api.github.com/repos/{owner}/{repo}/readme"
        headers = {
            "Accept": "application/vnd.github.raw+json",
            "User-Agent": "ai-hub-radar",
        }
        gh_token = os.environ.get("GITHUB_TOKEN", "").strip()
        if gh_token:
            headers["Authorization"] = f"Bearer {gh_token}"
        try:
            req = Request(api_url, headers=headers)
            with urlopen(req, timeout=15) as resp:
                raw_md = read_http_body(resp, truncate=True).decode("utf-8", errors="replace")
            cleaned = clean_readme(raw_md, max_chars=5500)
            if cleaned:
                return cleaned
        except Exception:
            pass
    return (item.get("summary") or "（无额外正文，请基于标题与摘要分析）")[:2000]


def stage1_select_top(candidates: list[dict], arch_text: str, api_key: str, base_url: str, model: str) -> dict:
    diverse = select_diverse_candidates(candidates, limit=75)
    compact = [
        {
            "title": c.get("title", ""),
            "source": c.get("source", ""),
            "score": c.get("score", 0),
            "url": c.get("url", ""),
            "summary": (c.get("summary") or "")[:320],
        }
        for c in diverse
    ]
    sys_prompt = (
        "你是独立技术研究者与量化系统构建者的 AI 情报初筛官。\n"
        "请结合以下【用户个人体系架构】，从候选列表中选出最值得深入拆解的 8~10 个高价值项目/讨论，并总结本周趋势。\n"
        "规则：过滤纯历史高星但无近期新亮点的老牌框架主仓；兼顾 GitHub 工程项目与 Hacker News 深度讨论；避免同类重复。\n\n"
        f"【用户个人体系架构】\n{arch_text[:2500]}\n\n"
        "严格输出 JSON：\n"
        '{"weekly_overview": "3~4句中文总结本周AI工程圈核心风向及对用户体系的整体启发", '
        '"selected": [{"url": "原样复制url", "title": "原样复制title"}]}'
    )
    return call_llm_json(
        [{"role": "system", "content": sys_prompt}, {"role": "user", "content": json.dumps(compact, ensure_ascii=False)}],
        api_key,
        base_url,
        model,
        timeout=90,
    )


def stage2_deep_analyze_batch(batch: list[dict], arch_text: str, api_key: str, base_url: str, model: str) -> list[dict]:
    sys_prompt = (
        "你是顶级系统架构师与源码分析专家。请仔细阅读每个候选项目的【README/技术正文】，并严格对照【用户个人体系架构】进行深度技术拆解。\n"
        "写作要求（极其重要）：\n"
        "1. 禁止写空泛的营销套话（如“功能强大、易于使用、提升效率”）。必须用具体技术语言说清输入输出、运行机理、核心数据结构或算法。\n"
        "2. 每个字段都必须让没看过原仓库的人一眼看懂它在干嘛、创新在哪、工程怎么实现的，以及如何接入用户的具体系统模块。\n\n"
        f"【用户个人体系架构】\n{arch_text[:3500]}\n\n"
        "严格输出 JSON：\n"
        "{\n"
        '  "items": [\n'
        "    {\n"
        '      "url": "必须原样复制输入中的 url",\n'
        '      "cn_title": "15字以内的中文精准定位标题",\n'
        '      "category": "从[Agent工程, 本地模型与推理, 开发效率工具, 量化与数据AI, 前沿技术讨论]中选一个",\n'
        '      "relevance_score": 9,\n'
        '      "what_it_does": "【它在干什么】用通俗具体的语言说明解决什么问题、输入是什么、中间怎么处理、输出是什么（80~120字）",\n'
        '      "innovation_point": "【核心创新点】对比现有主流方案，它在范式、算法、交互或Token/算力成本上的独特突破是什么（70~110字）",\n'
        '      "engineering_point": "【关键工程点】拆解底层技术栈、核心实现机制（如状态机、MCP协议设计、AST/压缩算法、零依赖设计等，70~110字）",\n'
        '      "deep_dive": "从[强烈建议深研, 按需了解, 暂不投入]中选一个",\n'
        '      "deep_dive_reason": "说明值得或暂不值得花时间拆解源码的具体理由（50字以内）",\n'
        '      "arch_fit": "从[建议纳入体系, 局部借鉴思路, 暂不纳入]中选一个",\n'
        '      "arch_target": "从[ai-hub / 技能流水线, 本地与云端混合网关, 量化投资研究系统, 科研与知识自动化, 仅作技术视野]中选一个",\n'
        '      "arch_empowerment": "【价值依据】指出它可以辅助哪一环，并给出一步可执行的验证办法。不要写预期收益、预期年化、回报率或任何收益数字。仓库自述的数字必须写成「仓库自述，未验证」（80~120字）"\n'
        "    }\n"
        "  ]\n"
        "}"
    )
    res = call_llm_json(
        [{"role": "system", "content": sys_prompt}, {"role": "user", "content": json.dumps(batch, ensure_ascii=False)}],
        api_key,
        base_url,
        model,
        timeout=120,
    )
    return res.get("items", [])


def render_markdown(curated: dict) -> str:
    lines = [
        "# 每周 AI 进化简报（README 深度拆解与体系赋能版）",
        "",
        f"- 精选时间：{curated['curated_at']}",
        f"- 样本过滤：原始 {curated['raw_count']} 条 → 去重跳过 {curated.get('dedup_skipped', 0)} 条 → 深度拆解 {curated['count']} 条（模型：{curated['model']}）",
        "",
        "## 本周技术风向与体系启发",
        curated.get("weekly_overview") or "（暂无总览）",
        "",
        "## 千问深度拆解与体系赋能建议",
    ]
    for idx, item in enumerate(curated["candidates"], 1):
        lines.extend(
            [
                f"### {idx}. 【{item['category']}】{item['cn_title']}（`{item['title']}`｜推荐度 {item['relevance_score']}/10）",
                f"- **它在干什么**：{item['what_it_does']}",
                f"- **核心创新点**：{item['innovation_point']}",
                f"- **关键工程点**：{item['engineering_point']}",
                f"- **深研评估**：**{item['deep_dive']}** — {item['deep_dive_reason']}",
                f"- **价值依据**：**{item['arch_fit']}**（落点：`{item['arch_target']}`）— {item['arch_empowerment']}",
                f"- **仓库链接**：{item['url']}",
                "",
            ]
        )
    return "\n".join(lines)


def render_wechat_digest(curated: dict) -> str:
    date_str = str(curated.get("curated_at", ""))[:10]
    lines = [
        f"【每周 AI 工程雷达｜{date_str}】",
        f"千问已自动抓取 README 并结合你的架构档案深度拆解（原始 {curated.get('raw_count', 0)} 条 → 精选 {curated.get('count', 0)} 项）：",
        "",
        f"▶ 本周风向：{curated.get('weekly_overview', '')}",
        "",
        "▶ 深度拆解 Top 6（可直接微信回复序号/项目名追问）：",
    ]
    for idx, item in enumerate(curated.get("candidates", [])[:6], 1):
        lines.append(
            f"\n{idx}. [{item['category']}] {item['cn_title']}（{item['title']}）\n"
            f"• 在干嘛：{item['what_it_does']}\n"
            f"• 创新点：{item['innovation_point']}\n"
            f"• 工程点：{item['engineering_point']}\n"
            f"• 价值依据：[{item['arch_fit']} → {item['arch_target']}] {item['arch_empowerment']}\n"
            f"• 链接：{item['url']}"
        )
    count = curated.get("count", 0)
    link = dashboard_url()
    if link:
        dashboard_line = f"📊 完整 {count} 条桌面决策看板：{link}"
    else:
        dashboard_line = f"📊 完整 {count} 条桌面决策看板：地址未配置（在 Vault .env 设置 AI_HUB_ORIGIN_HOST）"
    lines.extend(
        [
            "",
            "追问：在驾驶舱对应卡片上点「问贾维斯」，复制追问后再发给助手。不要粘贴日志、密钥或本机路径。",
            dashboard_line,
        ]
    )
    return "\n".join(lines) + "\n"


def load_arch_text() -> str:
    """Cited public redlines. The historical architecture file is not the prompt."""
    try:
        if __package__:
            from .architecture_briefing import public_model_context
        else:
            from architecture_briefing import public_model_context
        return public_model_context(BASE_DIR)
    except (OSError, ValueError):
        return "（暂无架构档案）"


def write_failure_notice(reason: str) -> None:
    now_str = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    msg = (
        f"【每周 AI 工程雷达｜告警】\n"
        f"时间：{now_str}\n"
        f"状态：本周千问深度拆解任务执行异常（{reason}），未生成新简报。\n"
        f"请登录 ECS 查看 ~/ai-hub/logs/cron_radar.log 排查。\n"
    )
    DEFAULT_OUT_WX.write_text(msg, encoding="utf-8")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--no-dedup", action="store_true", help="Ignore 45-day seen history")
    args = parser.parse_args(argv)

    load_dotenv(BASE_DIR / ".env")
    api_key = os.environ.get("DASHSCOPE_API_KEY", "").strip()
    if not api_key:
        write_failure_notice("缺少 DASHSCOPE_API_KEY")
        return 1

    base_url = qwen_base_url()
    model = os.environ.get("DASHSCOPE_MODEL", "qwen-plus").strip()

    if not DEFAULT_IN.exists():
        write_failure_notice("未找到最新抓取存档")
        return 1

    arch_text = load_arch_text()
    raw_doc = json.loads(DEFAULT_IN.read_text(encoding="utf-8"))
    raw_candidates = raw_doc.get("candidates", [])
    if not raw_candidates:
        write_failure_notice("抓取结果为空")
        return 1

    now = datetime.now(timezone.utc)
    history = load_history(DEFAULT_HISTORY)
    if args.no_dedup:
        pool, skipped = raw_candidates, 0
    else:
        pool, skipped = filter_unseen(raw_candidates, history, now)
        if len(pool) < 12:
            pool, skipped = raw_candidates, 0

    by_url = {c["url"].rstrip("/"): c for c in pool if c.get("url")}
    by_title = {c["title"].strip().lower(): c for c in pool if c.get("title")}

    try:
        s1 = stage1_select_top(pool, arch_text, api_key, base_url, model)
    except OutboundBlocked as exc:
        write_failure_notice(exc.safe_message)
        print(exc.safe_message, file=sys.stderr)
        return 1
    except Exception as exc:
        write_failure_notice(f"初筛异常: {type(exc).__name__}")
        print(f"stage1 error: {type(exc).__name__}", file=sys.stderr)
        return 1

    chosen_orig: list[dict] = []
    seen_u: set[str] = set()
    for s in s1.get("selected", []):
        u = str(s.get("url", "")).strip().rstrip("/")
        t = str(s.get("title", "")).strip().lower()
        orig = by_url.get(u) or by_title.get(t)
        if orig and orig["url"] not in seen_u:
            seen_u.add(orig["url"])
            chosen_orig.append(orig)
        if len(chosen_orig) >= 10:
            break

    if not chosen_orig:
        write_failure_notice("初筛未返回有效匹配条目")
        return 1

    # Fetch README / technical body for each selected project
    enriched_inputs = []
    for orig in chosen_orig:
        readme_body = fetch_project_context(orig)
        enriched_inputs.append(
            {
                "url": orig["url"],
                "title": orig["title"],
                "source": orig.get("source", ""),
                "score": orig.get("score", 0),
                "short_summary": orig.get("summary", ""),
                "readme_or_content": readme_body,
            }
        )

    # Process in 2 batches of 5 to ensure rich, un-truncated deep analysis
    analyzed_raw: list[dict] = []
    for i in range(0, len(enriched_inputs), 5):
        batch = enriched_inputs[i : i + 5]
        try:
            analyzed_raw.extend(stage2_deep_analyze_batch(batch, arch_text, api_key, base_url, model))
        except OutboundBlocked as exc:
            print(f"stage2 batch {i//5 + 1} blocked: {exc.safe_message}", file=sys.stderr)
        except Exception as exc:
            print(f"stage2 batch {i//5 + 1} warning: {type(exc).__name__}", file=sys.stderr)

    analyzed_by_url = {str(x.get("url", "")).strip().rstrip("/"): x for x in analyzed_raw}
    verified_items: list[dict] = []
    for orig in chosen_orig:
        key = orig["url"].rstrip("/")
        item = analyzed_by_url.get(key)
        if not item:
            continue
        verified_items.append(
            {
                "title": orig["title"],
                "cn_title": str(item.get("cn_title") or orig["title"]).strip(),
                "category": str(item.get("category") or "AI工程").strip(),
                "relevance_score": int(item.get("relevance_score") or 8),
                "what_it_does": str(item.get("what_it_does") or orig.get("summary") or "").strip(),
                "innovation_point": str(item.get("innovation_point") or "").strip(),
                "engineering_point": str(item.get("engineering_point") or "").strip(),
                "deep_dive": str(item.get("deep_dive") or "按需了解").strip(),
                "deep_dive_reason": str(item.get("deep_dive_reason") or "").strip(),
                "arch_fit": str(item.get("arch_fit") or "局部借鉴思路").strip(),
                "arch_target": str(item.get("arch_target") or "仅作技术视野").strip(),
                "arch_empowerment": str(item.get("arch_empowerment") or "").strip(),
                "url": orig["url"],
                "source": orig.get("source", ""),
                "score": orig.get("score", 0),
            }
        )

    if not verified_items:
        write_failure_notice("深度拆解解析失败")
        return 1

    try:
        guard_outbound(verified_items, channel="archive_export")
    except OutboundBlocked as exc:
        write_failure_notice(exc.safe_message)
        print(exc.safe_message, file=sys.stderr)
        return 1

    now_iso = now.isoformat(timespec="seconds")
    for v in verified_items:
        key = v["url"].rstrip("/")
        prev = history.get(key, {})
        history[key] = {
            "title": v["title"],
            "first_seen": prev.get("first_seen", now_iso),
            "last_recommended": now_iso,
        }
    DEFAULT_HISTORY.write_text(json.dumps(history, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    curated_doc = {
        "curated_at": now_iso,
        "fetched_at": raw_doc.get("fetched_at", ""),
        "model": model,
        "raw_count": len(raw_candidates),
        "dedup_skipped": skipped,
        "count": len(verified_items),
        "weekly_overview": str(s1.get("weekly_overview") or "").strip(),
        "candidates": verified_items,
    }

    markdown = render_markdown(curated_doc)
    digest = render_wechat_digest(curated_doc)
    try:
        guard_outbound({"document": curated_doc, "markdown": markdown}, channel="archive_export")
        guard_outbound(digest, channel="content_export")
    except OutboundBlocked as exc:
        write_failure_notice(exc.safe_message)
        print(exc.safe_message, file=sys.stderr)
        return 1
    DEFAULT_OUT_JSON.write_text(json.dumps(curated_doc, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    DEFAULT_OUT_MD.write_text(markdown, encoding="utf-8")
    DEFAULT_OUT_WX.write_text(digest, encoding="utf-8")
    print(f"qwen_curate ok: deep-analyzed {len(verified_items)}/{len(raw_candidates)} items via {model}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
