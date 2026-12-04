#!/usr/bin/env python3
"""Fetch recent submissions from the official arXiv Atom API."""

import argparse
from datetime import datetime, timedelta, timezone
from http.client import HTTPException
import json
import os
from pathlib import Path
import re
import sys
from tempfile import NamedTemporaryFile
from urllib.error import HTTPError
from urllib.parse import urlencode, urlsplit
from urllib.request import Request, urlopen
from xml.etree import ElementTree

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT / "scripts") not in sys.path:
    sys.path.insert(0, str(ROOT / "scripts"))
from guards.outbound_guard import OutboundBlocked, guard_outbound
OUTPUT_PATH = ROOT / "outputs/arxiv_latest.json"
API_URL = "https://export.arxiv.org/api/query"
ATOM = "{http://www.w3.org/2005/Atom}"
DEFAULT_CATEGORIES = ("q-fin", "cs.AI")
MAX_RESPONSE_BYTES = 8 * 1024 * 1024
ARXIV_ID = re.compile(r"(?P<base>(?:[0-9]{4}\.[0-9]{4,5}|[a-zA-Z][\w.-]*/[0-9]{7}))(?:v[1-9][0-9]*)?")


def positive_int(value):
    try:
        number = int(value)
    except ValueError:
        raise argparse.ArgumentTypeError("请输入正整数") from None
    if number < 1:
        raise argparse.ArgumentTypeError("请输入正整数")
    return number


def category_name(value):
    if not re.fullmatch(r"[a-z][a-z0-9-]*(?:\.[A-Za-z0-9-]+)?", value):
        raise argparse.ArgumentTypeError("分类格式无效，例如 q-fin 或 cs.AI")
    return value


def query_parameters(categories, days, maximum, now):
    start = now - timedelta(days=days)
    # Archive names match all subcategories. Qualified categories match exactly.
    category_query = " OR ".join(
        f"cat:{name}" if "." in name else f"cat:{name}.*"
        for name in categories
    )
    return {
        "search_query": f"({category_query}) AND submittedDate:[{start:%Y%m%d%H%M} TO {now:%Y%m%d%H%M}]",
        "start": 0,
        "max_results": maximum,
        "sortBy": "submittedDate",
        "sortOrder": "descending",
    }


def atom_text(element, name):
    return (element.findtext(ATOM + name) or "").strip()


def clean_text(value):
    return " ".join(value.split())


def parse_atom(raw, maximum):
    xml = raw.decode("utf-8-sig")
    if re.search(r"<!\s*(?:DOCTYPE|ENTITY)\b", xml, re.IGNORECASE):
        raise ValueError("Atom feed contains a DTD or entity declaration")
    feed = ElementTree.fromstring(xml)
    if feed.tag != ATOM + "feed":
        raise ValueError("Expected an Atom feed")

    entries = feed.findall(ATOM + "entry")
    items = {}
    for entry in entries:
        atom_id = urlsplit(atom_text(entry, "id"))
        versioned_id = atom_id.path.removeprefix("/abs/")
        match = ARXIV_ID.fullmatch(versioned_id)
        if (atom_id.scheme not in ("http", "https") or atom_id.hostname not in ("arxiv.org", "export.arxiv.org")
                or not atom_id.path.startswith("/abs/") or not match):
            raise ValueError("Invalid arXiv entry ID")
        title = clean_text(atom_text(entry, "title"))
        published = atom_text(entry, "published")
        updated = atom_text(entry, "updated")
        if not (title and published and updated):
            raise ValueError("Missing required arXiv entry fields")
        for timestamp in (published, updated):
            if datetime.fromisoformat(timestamp).utcoffset() is None:
                raise ValueError("Expected a timezone in the Atom timestamp")

        identifier = match["base"]
        if identifier in items or len(items) == maximum:
            continue
        summary = clean_text(atom_text(entry, "summary"))
        items[identifier] = {
            "id": identifier,
            "title": title,
            "authors": [name for author in entry.findall(ATOM + "author")
                        if (name := clean_text(atom_text(author, "name")))],
            "categories": list(dict.fromkeys(node.get("term") for node in entry.findall(ATOM + "category") if node.get("term"))),
            "published": published,
            "updated": updated,
            "summary": summary if len(summary) <= 600 else summary[:599].rstrip() + "…",
            "url": f"https://arxiv.org/abs/{versioned_id}",
            "pdf_url": f"https://arxiv.org/pdf/{versioned_id}",
        }
    return list(items.values()), len(entries)


def write_result(path, result):
    guard_outbound(result, channel="archive_export")
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = None
    try:
        with NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False) as stream:
            temporary = Path(stream.name)
            json.dump(result, stream, ensure_ascii=False, indent=2)
            stream.write("\n")
        os.replace(temporary, path)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--categories", "--category", nargs="+", type=category_name, default=DEFAULT_CATEGORIES,
                        help="arXiv 分类，默认 q-fin cs.AI")
    parser.add_argument("--days", type=positive_int, default=7, help="回溯天数，默认 7")
    parser.add_argument("--max-results", type=positive_int, default=30, help="最多输出条数，默认 30，单次 API 上限 2000")
    parser.add_argument("--output", type=Path, default=None, help="输出文件路径，默认使用仓库 outputs/arxiv_latest.json")
    parser.add_argument("--dry-run", action="store_true", help="仅显示查询参数和输出位置")
    args = parser.parse_args(argv)
    if args.max_results > 2000:
        parser.error("--max-results 不能超过单次 API 上限 2000")

    # 在 main() 内读取 OUTPUT_PATH，保证 patch 模块级常量后此处能取到最新值
    output_path = args.output if args.output is not None else OUTPUT_PATH

    try:
        query = query_parameters(args.categories, args.days, args.max_results, datetime.now(timezone.utc))
    except OverflowError:
        parser.error("--days 超出可查询的日期范围")
    if args.dry_run:
        print(json.dumps({"endpoint": API_URL, "query": query, "output": str(output_path)}, ensure_ascii=False, indent=2))
        return 0

    request = Request(API_URL + "?" + urlencode(query), headers={"Accept": "application/atom+xml", "User-Agent": "ai-hub-arxiv-fetcher/1.0"})
    try:
        with urlopen(request, timeout=30) as response:
            raw = response.read(MAX_RESPONSE_BYTES + 1)
    except HTTPError as error:
        print(f"arXiv API 请求失败（HTTP {error.code}），已保留原有输出。")
        return 1
    except (OSError, HTTPException):
        print("无法连接 arXiv API 或读取响应，请检查网络后重试。已保留原有输出。")
        return 1
    try:
        if len(raw) > MAX_RESPONSE_BYTES:
            raise ValueError("Response too large")
        items, fetched_count = parse_atom(raw, args.max_results)
    except (ValueError, ElementTree.ParseError):
        print("arXiv 返回了无效或过大的 Atom 数据，已保留原有输出。")
        return 1
    result = {
        "updated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "metrics": {"count": len(items), "fetched_count": fetched_count},
        "items": items,
    }
    try:
        write_result(output_path, result)
    except OutboundBlocked as exc:
        print(exc.safe_message)
        return 1
    except OSError:
        print("无法写入 arXiv 输出，请检查目标目录权限或磁盘空间。")
        return 1
    print(f"arXiv 抓取完成，共写入 {len(items)} 篇论文。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
