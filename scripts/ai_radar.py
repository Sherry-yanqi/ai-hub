#!/usr/bin/env python3
"""Manual, standard-library-only AI engineering news radar."""

from __future__ import annotations

import argparse
import json
import shlex
import subprocess
import sys
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import urlencode
from urllib.request import Request, urlopen

if __package__:
    from .http_limits import read_http_body
else:
    from http_limits import read_http_body

try:
    from guards.outbound_guard import OutboundBlocked, guard_outbound
except ImportError:  # repo-root import of scripts.ai_radar
    from scripts.guards.outbound_guard import OutboundBlocked, guard_outbound

TIMEOUT_SECONDS = 10


def fetch_json(url: str) -> object:
    request = Request(url, headers={"User-Agent": "personal-ai-hub-ai-radar/1.0"})
    with urlopen(request, timeout=TIMEOUT_SECONDS) as response:
        return json.loads(read_http_body(response).decode("utf-8"))


DEFAULT_QUERIES = ("AI engineering", "AI agents", "local LLM tools", "quant research AI")


def fetch_github(search: str = "AI engineering", days: int = 14) -> list[dict]:
    since = (date.today() - timedelta(days=days)).isoformat()
    search_query = f"{search} in:name,description pushed:>={since}"
    query = urlencode({"q": search_query, "sort": "stars", "order": "desc", "per_page": 20})
    payload = fetch_json(f"https://api.github.com/search/repositories?{query}")
    return [
        {"title": item.get("full_name", item.get("name", "untitled")), "url": item["html_url"], "source": f"GitHub: {search}", "score": int(item.get("stargazers_count", 0)), "summary": item.get("description") or "No description."}
        for item in payload.get("items", [])
        if item.get("html_url")
    ]


def fetch_hn(search: str = "AI engineering", days: int = 14) -> list[dict]:
    since = int((datetime.now(timezone.utc) - timedelta(days=days)).timestamp())
    query = urlencode({"query": search, "tags": "story", "numericFilters": f"created_at_i>={since}", "hitsPerPage": 20})
    payload = fetch_json(f"https://hn.algolia.com/api/v1/search?{query}")
    rows = []
    for item in payload.get("hits", []):
        url = item.get("url") or f"https://news.ycombinator.com/item?id={item.get('objectID')}"
        rows.append({"title": item.get("title", "untitled"), "url": url, "source": f"Hacker News: {search}", "score": int(item.get("points") or 0), "summary": item.get("story_text") or "Hacker News discussion."})
    return rows


def rank_candidates(items: list[dict], top: int | None = None) -> list[dict]:
    unique: dict[str, dict] = {}
    for item in items:
        url = item.get("url")
        if not url:
            continue
        candidate = {"title": str(item.get("title", "untitled")), "url": url, "source": str(item.get("source", "unknown")), "score": int(item.get("score", 0)), "summary": str(item.get("summary", ""))}
        previous = unique.get(url)
        if previous is None or candidate["score"] > previous["score"]:
            unique[url] = candidate
    ranked = sorted(unique.values(), key=lambda item: (-item["score"], item["title"].lower()))
    return ranked if top is None else ranked[:top]


def _candidate_text(candidates: list[dict]) -> str:
    return "\n".join(f"- {item['title']} | {item['url']} | score={item['score']} | {item['summary']}" for item in candidates)


def render_report(candidates: list[dict], sources: list[str], warnings: list[str], external_summary: str | None = None) -> str:
    lines = ["# 每周 AI 进化简报", "", f"- 日期：{date.today().isoformat()}", f"- 数据来源：{', '.join(sources)}", "- 触发方式：手动运行", "", "## Top 候选"]
    for index, item in enumerate(candidates, 1):
        lines.extend([f"{index}. **{item['title']}**（{item['source']}，score={item['score']}）", f"   - URL：{item['url']}", f"   - 摘要：{item['summary']}"])
    if external_summary is not None:
        lines.extend(["", "## 千问 CLI 初筛摘要", external_summary.strip() or "（命令未返回摘要）"])
    lines.extend(["", "## 待 Gemini 评估", "- 是否值得吸收进 ai-skills：待评估", "- 需要补充的验证：待评估"])
    if warnings:
        lines.extend(["", "## 抓取告警", *[f"- {warning}" for warning in warnings]])
    return "\n".join(lines) + "\n"


def write_archive(path: Path, queries: list[str], source_names: list[str], candidates: list[dict]) -> None:
    import os
    import tempfile

    payload = {"fetched_at": datetime.now(timezone.utc).isoformat(timespec="seconds"), "queries": queries, "sources": source_names, "count": len(candidates), "candidates": candidates}
    guard_outbound(payload, channel="archive_export")
    text = json.dumps(payload, ensure_ascii=False, indent=2) + "\n"
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    staging = None
    try:
        with tempfile.NamedTemporaryFile("w", encoding="utf-8", dir=path.parent, delete=False) as handle:
            staging = Path(handle.name)
            handle.write(text)
        os.replace(staging, path)
    finally:
        if staging is not None:
            staging.unlink(missing_ok=True)


def run_radar(source_names: list[str], top: int, summarize_cmd: str | None = None, dry_run: bool = False, queries: list[str] | None = None, days: int = 14, archive_out: Path | None = None) -> tuple[str, int, list[str]]:
    queries = queries or list(DEFAULT_QUERIES)
    fetchers = {"github": fetch_github, "hn": fetch_hn}
    warnings: list[str] = []
    all_items: list[dict] = []
    successful_sources: list[str] = []
    for name in source_names:
        fetcher = fetchers.get(name)
        if fetcher is None:
            warnings.append(f"unknown source: {name}")
            continue
        try:
            for search in queries:
                all_items.extend(fetcher(search, days))
            successful_sources.append(name)
        except Exception as exc:  # network and malformed-source failures are isolated
            warnings.append(f"{name} failed: {type(exc).__name__}")
    all_candidates = rank_candidates(all_items)
    if not all_candidates:
        return "", 1, warnings or ["all sources returned no candidates"]
    if archive_out:
        try:
            write_archive(archive_out, queries, source_names, all_candidates)
        except OutboundBlocked:
            return "", 1, ["outbound_blocked"]
        except OSError as exc:
            return "", 1, [f"archive failed: {type(exc).__name__}"]
    candidates = all_candidates[:top]
    external_summary = None
    if summarize_cmd and not dry_run:
        candidate_text = _candidate_text(candidates)
        try:
            guard_outbound(candidate_text, channel="model_egress")
        except OutboundBlocked:
            return "", 1, ["outbound_blocked"]
        try:
            result = subprocess.run(
                shlex.split(summarize_cmd), input=candidate_text, text=True,
                capture_output=True, check=False, timeout=180,
            )
        except subprocess.TimeoutExpired:
            return "", 1, ["summarize command timed out after 180s"]
        if result.returncode != 0:
            return "", 1, [f"summarize command failed with exit code {result.returncode}"]
        external_summary = result.stdout
    report = render_report(candidates, successful_sources, warnings, external_summary)
    return report, 0, warnings


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--sources", default=None)
    parser.add_argument("--top", type=int, default=None)
    parser.add_argument("--queries", default=None)
    parser.add_argument("--days", type=int, default=None)
    parser.add_argument("--summarize-cmd")
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--out", type=Path)
    parser.add_argument("--archive-out", type=Path)
    parser.add_argument("--config", default=None, help="可选配置文件路径，仅当显式传入时生效")
    args = parser.parse_args(argv)

    # 默认值（与原始硬编码一致）
    sources_str = "github,hn"
    top_val = 5
    queries_str = ",".join(DEFAULT_QUERIES)
    days_val = 14

    # 仅在显式传入 --config 时才加载配置，绝不自动探测任何路径
    if args.config is not None:
        config_path = Path(args.config)
        if not config_path.is_file():
            parser.error(f"--config 指向的文件不存在：{args.config}")
        try:
            with open(config_path, "r", encoding="utf-8") as fh:
                config_data = json.load(fh)
        except (json.JSONDecodeError, OSError) as exc:
            parser.error(f"--config 文件无法读取或解析：{exc}")
        try:
            if "sources" in config_data:
                sources_str = ",".join(config_data["sources"]) if isinstance(config_data["sources"], list) else str(config_data["sources"])
            if "top" in config_data:
                top_val = int(config_data["top"])
            if "queries" in config_data:
                queries_str = ",".join(config_data["queries"]) if isinstance(config_data["queries"], list) else str(config_data["queries"])
            if "days" in config_data:
                days_val = int(config_data["days"])
        except (TypeError, ValueError) as exc:
            parser.error(f"--config 字段无效：{exc}")

    # 命令行显式传入优先于配置
    if args.sources is not None:
        sources_str = args.sources
    if args.top is not None:
        top_val = args.top
    if args.queries is not None:
        queries_str = args.queries
    if args.days is not None:
        days_val = args.days

    if top_val < 1:
        parser.error("--top must be positive")
    if days_val < 1:
        parser.error("--days must be positive")

    query_list = [query.strip() for query in queries_str.split(",") if query.strip()]
    report, code, warnings = run_radar(
        [name.strip() for name in sources_str.split(",") if name.strip()],
        top_val,
        args.summarize_cmd,
        args.dry_run,
        query_list,
        days_val,
        args.archive_out,
    )
    for warning in warnings:
        print(f"ai_radar warning: {warning}", file=sys.stderr)
    if code != 0:
        print("ai_radar: all requested processing failed", file=sys.stderr)
        return code
    if args.out:
        args.out.write_text(report, encoding="utf-8")
    else:
        sys.stdout.write(report)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
