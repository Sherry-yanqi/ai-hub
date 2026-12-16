#!/usr/bin/env python3
"""TrendRadar incremental adapter for muse_inbox_v1."""

from __future__ import annotations

import argparse
import hashlib
import importlib.util
import os
import re
import sqlite3
import sys
import unicodedata
from datetime import datetime
from pathlib import Path
from urllib.parse import parse_qsl, unquote, urlencode, urlsplit, urlunsplit

DB_NAME_RE = re.compile(r"^(\d{4}-\d{2}-\d{2})\.db$")
SLOT_RE = re.compile(r"^\d{2}-\d{2}$")
LINK_RE = re.compile(r"https?://\S+", re.IGNORECASE)

RESULT_BYTE_LIMIT = 48 * 1024
HANDOFF_BYTE_LIMIT = 64 * 1024

PLATFORM_DOMAINS = {
    "toutiao": "toutiao.com",
    "baidu": "baidu.com",
    "wallstreetcn-hot": "wallstreetcn.com",
    "thepaper": "thepaper.cn",
    "cls-hot": "cls.cn",
    "ifeng": "ifeng.com",
    "weibo": "weibo.com",
    "zhihu": "zhihu.com",
    "bilibili-hot-search": "bilibili.com",
    "douyin": "douyin.com",
    "tieba": "baidu.com",
}

TRACKING_PARAM_NAMES = {"spm", "from", "share_token"}
CREDENTIAL_PARAM_NAMES = {
    "key",
    "token",
    "secret",
    "password",
    "auth",
    "sig",
    "signature",
    "access_token",
}
CREDENTIAL_PARAM_SUBSTRINGS = (
    "key",
    "token",
    "secret",
    "password",
    "auth",
    "sig",
    "access_token",
)

POLICY_KEYWORDS = (
    "国务院",
    "央行",
    "人民银行",
    "证监会",
    "金融监管",
    "财政部",
    "发改委",
    "工信部",
    "降准",
    "降息",
    "lpr",
    "印花税",
    "新规",
    "征求意见",
    "试点",
    "中办",
    "国办",
    "国资委",
    "中央",
    "全国人大",
    "最高法",
    "最高检",
    "国常会",
    "政治局",
)

TITLE_PREFIXES = ("突发", "快讯", "热", "新")
DELIM_CHARS = " \t\r\n\u3000:：|-—·~～!！?？,，。;；()[]【】{}<>`'\"/"

_FALLBACK_SECRET_PATTERNS = (
    re.compile(r"sk-[A-Za-z0-9]{20}", re.IGNORECASE),
    re.compile(r"\b\d{17}[0-9Xx]\b"),
    re.compile(r"api[_\-]?key", re.IGNORECASE),
    re.compile(r"access[_\-]?token", re.IGNORECASE),
)
_FALLBACK_SENSITIVE_PATTERNS = (
    "银行卡",
    "身份证",
    "证件号",
    "订单号",
    "保单",
    "私人账单",
    "伴侣档案",
    "公司内部",
)
_FALLBACK_HTML_PATTERNS = (re.compile(r"<[a-zA-Z/!?]"),)

_pack_cache = None


def _pack_module():
    global _pack_cache
    if _pack_cache is not None:
        return _pack_cache
    pack_path = Path(__file__).with_name("pack_muse_handoff.py")
    spec = importlib.util.spec_from_file_location("pack_muse_handoff", pack_path)
    if spec is None or spec.loader is None:
        raise ImportError("pack_muse_handoff.py not found")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    _pack_cache = module
    return module


def _compile_pattern(pattern):
    if hasattr(pattern, "search"):
        return pattern
    if isinstance(pattern, bytes):
        pattern = pattern.decode("utf-8", "ignore")
    text = str(pattern)
    try:
        return re.compile(text)
    except re.error as exc:
        print(f"sensitive pattern compile: {type(exc).__name__}", file=sys.stderr)
        return re.compile(re.escape(text))


def _patterns_match(patterns, text):
    if not text or not patterns:
        return False
    for pattern in patterns:
        try:
            if _compile_pattern(pattern).search(text):
                return True
        except (re.error, TypeError, ValueError, OverflowError) as exc:
            print(f"sensitive pattern match: {type(exc).__name__}", file=sys.stderr)
            continue
    return False


def is_sensitive_title(text):
    if not text:
        return False
    value = str(text)
    patterns = []
    try:
        pack = _pack_module()
        for name in ("SECRET_PATTERNS", "SENSITIVE_PATTERNS"):
            val = getattr(pack, name, None)
            if not val:
                continue
            if isinstance(val, (list, tuple, set)):
                patterns.extend(val)
            else:
                patterns.append(val)
        html_pattern = getattr(pack, "HTML_PATTERN", None)
        if html_pattern is not None:
            patterns.append(html_pattern)
    except (ImportError, OSError, ValueError, TypeError, KeyError, re.error) as exc:
        print(f"sensitive title rules: {type(exc).__name__}", file=sys.stderr)
    patterns.extend(_FALLBACK_SECRET_PATTERNS)
    patterns.extend(_FALLBACK_SENSITIVE_PATTERNS)
    patterns.extend(_FALLBACK_HTML_PATTERNS)
    return _patterns_match(patterns, value)


def _truncate_text(value, limit):
    if value is None:
        return ""
    text = str(value)
    if len(text) > limit:
        return text[:limit]
    return text


def clean_title(text):
    if text is None:
        return ""
    value = unicodedata.normalize("NFKC", str(text))
    out = []
    for ch in value:
        if ch in "\r\n\t":
            out.append(" ")
            continue
        category = unicodedata.category(ch)
        if category in ("Cc", "Cf"):
            continue
        out.append(ch)
    value = "".join(out)
    value = LINK_RE.sub(" ", value)
    value = value.replace("<", " ").replace(">", " ").replace("`", " ")
    value = re.sub(r"\s+", " ", value).strip()
    if len(value) > 80:
        value = value[:80]
    return value


def _valid_host_for_platform(host, platform_id):
    host = (host or "").lower()
    platform_key = str(platform_id or "").strip().lower()
    domain = PLATFORM_DOMAINS.get(platform_key)
    if not host or not domain:
        return False
    return host == domain or host.endswith("." + domain)


def _param_blocked(key):
    k = str(key or "").lower()
    if not k:
        return True
    if k.startswith("utm_"):
        return True
    if k in TRACKING_PARAM_NAMES:
        return True
    if k in CREDENTIAL_PARAM_NAMES:
        return True
    return any(item in k for item in CREDENTIAL_PARAM_SUBSTRINGS)


def _get_secret_patterns():
    try:
        pack = _pack_module()
    except (ImportError, OSError, ValueError, KeyError, re.error) as exc:
        print(f"secret URL rules: {type(exc).__name__}", file=sys.stderr)
        return _FALLBACK_SECRET_PATTERNS
    val = getattr(pack, "SECRET_PATTERNS", None)
    if not val:
        return []
    if isinstance(val, (list, tuple, set)):
        return list(val)
    return [val]


def _url_contains_secret(url):
    patterns = _get_secret_patterns()
    if not patterns or not url:
        return False

    texts = [url]
    try:
        parts = urlsplit(url)
    except ValueError:
        return _patterns_match(patterns, url)

    path = parts.path or ""
    query = parts.query or ""
    texts.append(path)

    try:
        texts.append(unquote(url))
        texts.append(unquote(path))
        texts.append(unquote(query))
        for _, val in parse_qsl(query, keep_blank_values=True):
            texts.append(val)
            texts.append(unquote(val))
    except ValueError:
        pass

    for text in texts:
        if _patterns_match(patterns, text):
            return True
    return False


def _clean_single_url(candidate, platform_id):
    candidate = str(candidate or "").strip()
    if not candidate:
        return None
    try:
        parts = urlsplit(candidate)
    except ValueError:
        return None
    if parts.scheme.lower() != "https":
        return None
    if "@" in parts.netloc:
        return None
    try:
        host = (parts.hostname or "").lower()
        port = parts.port
    except ValueError:
        return None
    if not _valid_host_for_platform(host, platform_id):
        return None
    netloc = host
    if port:
        netloc = f"{host}:{port}"
    query_items = []
    try:
        for key, val in parse_qsl(parts.query, keep_blank_values=True):
            if _param_blocked(key):
                continue
            query_items.append((key, val))
    except ValueError:
        return None
    query = urlencode(query_items)
    normalized = urlunsplit(("https", netloc, parts.path or "", query, ""))
    if len(normalized) > 300:
        return None
    if _url_contains_secret(normalized):
        return None
    return normalized


def normalize_url(platform_id, url, mobile_url=""):
    for candidate in (url, mobile_url):
        cleaned = _clean_single_url(candidate, platform_id)
        if cleaned:
            return cleaned
    return None


def title_fingerprint(title):
    value = unicodedata.normalize("NFKC", str(title or "")).lower()
    value = LINK_RE.sub(" ", value)
    value = re.sub(r"[<>`]", " ", value)
    changed = True
    while changed:
        changed = False
        stripped = value.lstrip(DELIM_CHARS)
        if stripped != value:
            value = stripped
            changed = True
        for prefix in TITLE_PREFIXES:
            if value.startswith(prefix):
                rest = value[len(prefix):]
                if not rest or rest[0] in DELIM_CHARS:
                    value = rest
                    changed = True
                    break
    value = re.sub(r"[\s\W_]+", "", value, flags=re.UNICODE)
    return value


def _bigrams(seq):
    if len(seq) < 2:
        return set()
    return {seq[i:i + 2] for i in range(len(seq) - 1)}


def _jaccard(left, right):
    if not left or not right:
        return 0.0
    inter = len(left & right)
    union = len(left | right)
    return inter / union if union else 0.0


def similar(title_a, title_b):
    fa = title_fingerprint(title_a)
    fb = title_fingerprint(title_b)
    if min(len(fa), len(fb)) < 8:
        return False
    return _jaccard(_bigrams(fa), _bigrams(fb)) >= 0.6


def _policy_hit(text):
    value = str(text or "").lower()
    return any(keyword in value for keyword in POLICY_KEYWORDS)


def _db_date_from_conn(conn):
    try:
        rows = conn.execute("PRAGMA database_list").fetchall()
        for row in rows:
            file_path = row[2] if len(row) > 2 else ""
            if file_path:
                match = re.search(r"(\d{4}-\d{2}-\d{2})\.db", str(file_path))
                if match:
                    return match.group(1)
    except (sqlite3.Error, OSError, ValueError, IndexError, TypeError, re.error) as exc:
        print(f"database date lookup: {type(exc).__name__}", file=sys.stderr)
    return ""


def load_increment(conn, slot=None):
    day = _db_date_from_conn(conn)
    empty = {"day": day, "slot": slot, "rows": [], "failed": []}
    try:
        tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    except sqlite3.Error:
        return empty
    if "crawl_records" not in tables:
        return empty

    cur = conn.cursor()
    if slot is None:
        row = cur.execute("SELECT crawl_time FROM crawl_records ORDER BY crawl_time DESC LIMIT 1").fetchone()
        if row is None:
            return empty
        slot = row[0]
    else:
        row = cur.execute("SELECT crawl_time FROM crawl_records WHERE crawl_time = ?", (slot,)).fetchone()
        if row is None:
            return empty
        slot = row[0]

    rows = []
    if "news_items" in tables:
        try:
            if "platforms" in tables:
                sql = (
                    "SELECT n.title, n.platform_id, COALESCE(p.name, n.platform_id) AS platform_name, "
                    "n.rank, n.url, n.mobile_url "
                    "FROM news_items n LEFT JOIN platforms p ON p.id = n.platform_id "
                    "WHERE n.first_crawl_time = ? ORDER BY n.rank, n.id LIMIT 5000"
                )
            else:
                sql = (
                    "SELECT title, platform_id, platform_id AS platform_name, rank, url, mobile_url "
                    "FROM news_items WHERE first_crawl_time = ? ORDER BY rank, id LIMIT 5000"
                )
            for rec in cur.execute(sql, (slot,)):
                rows.append(
                    {
                        "title": rec[0],
                        "platform_id": rec[1],
                        "platform_name": rec[2],
                        "rank": rec[3],
                        "url": rec[4],
                        "mobile_url": rec[5],
                    }
                )
        except sqlite3.Error:
            rows = []

    failed = []
    if "crawl_source_status" in tables:
        try:
            if "platforms" in tables:
                sql = (
                    "SELECT DISTINCT COALESCE(p.name, cs.platform_id) "
                    "FROM crawl_source_status cs "
                    "JOIN crawl_records cr ON cs.crawl_record_id = cr.id "
                    "LEFT JOIN platforms p ON p.id = cs.platform_id "
                    "WHERE cr.crawl_time = ? AND cs.status = 'failed'"
                )
            else:
                sql = (
                    "SELECT DISTINCT cs.platform_id "
                    "FROM crawl_source_status cs "
                    "JOIN crawl_records cr ON cs.crawl_record_id = cr.id "
                    "WHERE cr.crawl_time = ? AND cs.status = 'failed'"
                )
            failed = sorted({str(rec[0]) for rec in cur.execute(sql, (slot,)) if rec[0]})
        except sqlite3.Error:
            failed = []

    return {"day": day, "slot": slot, "rows": rows, "failed": failed}


def _clean_platform_name(value, fallback):
    name = clean_title(_truncate_text(value, 40))
    if name:
        return name
    fallback_name = clean_title(_truncate_text(fallback, 40))
    return fallback_name or "unknown"


def _prepare_row(row):
    if not isinstance(row, dict):
        return None, "empty"
    if row.get("_prepared"):
        row.setdefault("title", "")
        row.setdefault("platform_name", "unknown")
        row.setdefault("rank", 999999)
        row.setdefault("url", None)
        return row, "ok"

    original_title = _truncate_text(row.get("title", ""), 2000)
    cleaned = clean_title(original_title)
    if not cleaned:
        return None, "empty"
    if is_sensitive_title(original_title) or is_sensitive_title(cleaned):
        return None, "sensitive"

    platform_id = str(row.get("platform_id") or "").strip()
    raw_platform_name = row.get("platform_name") or row.get("platform_id")
    platform_name_input = _truncate_text(raw_platform_name, 40)
    platform_name = _clean_platform_name(platform_name_input, platform_id)
    sanitized_platform = False
    if is_sensitive_title(platform_name_input) or is_sensitive_title(platform_name):
        platform_name = "unknown"
        sanitized_platform = True

    try:
        rank = int(row.get("rank"))
    except (TypeError, ValueError):
        rank = 999999

    raw_url = row.get("url", "")
    raw_mobile_url = row.get("mobile_url", "")
    raw_url = "" if raw_url is None else str(raw_url)
    raw_mobile_url = "" if raw_mobile_url is None else str(raw_mobile_url)
    if len(raw_url) > 2048:
        raw_url = ""
    if len(raw_mobile_url) > 2048:
        raw_mobile_url = ""

    url = normalize_url(platform_id, raw_url, raw_mobile_url)
    sensitive_hit = _outbound_sensitive_hit(cleaned, url, platform_id)
    if sensitive_hit:
        print(sensitive_hit, file=sys.stderr)
        return None, "sensitive"

    prepared = {
        "_prepared": True,
        "title": cleaned,
        "platform_id": platform_id,
        "platform_name": platform_name,
        "rank": rank,
        "url": url,
    }
    if sanitized_platform:
        prepared["_sanitized_platform_name"] = True
    return prepared, "ok"


def _outbound_sensitive_hit(title, url, platform_id):
    """扫描清洗后的标题与 URL。命中时返回脱敏告警文案，否则返回 None。"""
    try:
        repo_root = Path(__file__).resolve().parents[2]
        scripts_dir = str(repo_root / "scripts")
        if scripts_dir not in sys.path:
            sys.path.insert(0, scripts_dir)
        from guards.outbound_guard import scan_outbound_payload
    except (ImportError, OSError, ValueError, re.error) as exc:
        if title or url:
            field = "title" if title else "url"
            return f"dropped_sensitive field={field} rule=import_error error={type(exc).__name__}"
        return None
    for field, value in (("title", title), ("url", url)):
        if not value:
            continue
        try:
            result = scan_outbound_payload(value, channel="muse_handoff")
        except (OSError, ValueError, KeyError, TypeError, re.error) as exc:
            return f"dropped_sensitive field={field} rule=scan_error error={type(exc).__name__}"
        if not result.allowed and result.hits:
            hit = result.hits[0]
            return (
                f"dropped_sensitive field={field} "
                f"rule={hit.category}/{hit.rule_id} platform={platform_id}"
            )
    return None


def _prepare_rows_with_stats(rows):
    prepared = []
    dropped_sensitive = 0
    sanitized_platform_names = 0
    for row in rows or []:
        item, status = _prepare_row(row)
        if status == "sensitive":
            dropped_sensitive += 1
        elif status == "ok":
            if item.pop("_sanitized_platform_name", False):
                sanitized_platform_names += 1
            prepared.append(item)
    return prepared, dropped_sensitive, sanitized_platform_names


def prepare_rows(rows):
    prepared, dropped_sensitive, _ = _prepare_rows_with_stats(rows)
    return prepared, dropped_sensitive


def build_events(rows):
    events = []
    url_index = {}
    for row in rows or []:
        prep, status = _prepare_row(row)
        if status != "ok":
            continue

        title = prep["title"]
        fp = title_fingerprint(title)
        bg = _bigrams(fp) if len(fp) >= 8 else set()
        url = prep.get("url")

        event = None
        if url and url in url_index:
            event = events[url_index[url]]
        else:
            for candidate in events:
                rep_fp = candidate.get("rep_fp", "")
                if fp and rep_fp == fp:
                    event = candidate
                    break
                if len(fp) >= 8 and len(rep_fp) >= 8:
                    if _jaccard(bg, candidate.get("rep_bg", set())) >= 0.6:
                        event = candidate
                        break
            if event is None:
                event = {
                    "_id": len(events),
                    "title": title,
                    "url": url,
                    "rank": prep.get("rank", 999999),
                    "platforms": set(),
                    "rep_fp": fp,
                    "rep_bg": bg,
                    "policy": False,
                }
                events.append(event)

        if url and url not in url_index:
            url_index[url] = event["_id"]

        event["platforms"].add(prep.get("platform_name", "unknown"))
        if _policy_hit(title):
            event["policy"] = True

        rank = prep.get("rank", 999999)
        if rank < event["rank"]:
            event["rank"] = rank
            event["title"] = title
            event["rep_fp"] = fp
            event["rep_bg"] = bg
            if url:
                event["url"] = url
        elif url and not event["url"]:
            event["url"] = url

    result = []
    for event in events:
        if not event.get("policy"):
            event["policy"] = _policy_hit(event.get("title", ""))
        event["platforms"] = sorted(event.get("platforms", []))
        event.pop("rep_fp", None)
        event.pop("rep_bg", None)
        event.pop("_id", None)
        result.append(event)
    return result


def sort_events(events):
    return sorted(
        events,
        key=lambda e: (
            0 if e.get("policy") else 1,
            -len(e.get("platforms", [])),
            e.get("rank", 999999),
            e.get("title", ""),
        ),
    )


def _sanitize_failed_names(failed):
    names = []
    sanitized = 0
    for item in failed or []:
        raw = _truncate_text(item, 40)
        name = clean_title(raw)
        if not name:
            continue
        if is_sensitive_title(raw) or is_sensitive_title(name):
            sanitized += 1
            continue
        names.append(name)
    return sorted(set(names)), sanitized


def _clean_failed_names(failed):
    names, _ = _sanitize_failed_names(failed)
    return names


def _display_slot(slot):
    return slot.replace("-", ":") if isinstance(slot, str) and SLOT_RE.fullmatch(slot) else slot


def _truncate_to_bytes(text, limit):
    if limit <= 0:
        return ""
    value = str(text)
    encoded = value.encode("utf-8")
    if len(encoded) <= limit:
        return value
    return encoded[:limit].decode("utf-8", errors="ignore")


def render_result_text(day, slot, total_new, dropped_sensitive, failed, events):
    selected = list(events or [])
    failed_names = _clean_failed_names(failed)[:10]

    while True:
        lines = []
        policy_count = sum(1 for e in selected if e.get("policy"))
        cross_count = sum(1 for e in selected if len(e.get("platforms", [])) > 1)
        first_line = (
            "TrendRadar 增量热榜（"
            f"{day} {_display_slot(slot)}，新增 {total_new} 条 → 去重后 {len(selected)} 个事件，"
            f"政策/监管 {policy_count} 条，跨平台 {cross_count} 个；剔除敏感 {dropped_sensitive} 条；"
            "仅标题与公开链接，未经模型处理，待人工研判）"
        )
        first_line = _truncate_to_bytes(first_line, RESULT_BYTE_LIMIT)
        lines.append(first_line)

        if failed_names:
            budget = RESULT_BYTE_LIMIT - len(first_line.encode("utf-8")) - 1
            if budget > 0:
                prefix = "失败平台："
                names = []
                for name in failed_names:
                    candidate_names = names + [name]
                    candidate = prefix + "、".join(candidate_names)
                    if len(candidate.encode("utf-8")) <= budget:
                        names = candidate_names
                    else:
                        break
                if names:
                    lines.append(prefix + "、".join(names))

        for event in selected:
            prefix_parts = []
            if event.get("policy"):
                prefix_parts.append("[政策]")
            platforms = event.get("platforms") or []
            if len(platforms) > 1:
                prefix_parts.append(f"[多平台×{len(platforms)}]")
            if not platforms:
                platforms = ["unknown"]
            prefix = " ".join(prefix_parts)
            platform_display = f"{'、'.join(platforms)}#{event.get('rank', 999999)}"
            line = f"{prefix} {platform_display} {event.get('title', '')}".strip()
            lines.append(line)

        text = "\n".join(lines)
        if len(text.encode("utf-8")) <= RESULT_BYTE_LIMIT or not selected:
            return text, selected
        selected.pop()


def make_task_id(day, slot, result_text):
    ymd = re.sub(r"\D", "", str(day or ""))[:8].ljust(8, "0")
    hm = re.sub(r"\D", "", str(slot or ""))[:4].ljust(4, "0")
    digest = hashlib.sha256(str(result_text or "").encode("utf-8")).hexdigest()[:8]
    return f"tr-{ymd}-{hm}-{digest}"


def build_payload(day, slot, rows, failed, max_items, max_sources):
    try:
        max_items = max(0, int(max_items))
    except (TypeError, ValueError):
        max_items = 60
    try:
        max_sources = max(0, int(max_sources))
    except (TypeError, ValueError):
        max_sources = 16

    row_list = list(rows or [])
    total_new = len(row_list)

    prepared, dropped_sensitive, sanitized_platform_names = _prepare_rows_with_stats(row_list)
    sanitized_failed, failed_sanitized_count = _sanitize_failed_names(failed)
    sanitized_platform_names += failed_sanitized_count

    events = sort_events(build_events(prepared))
    limited_events = events[:max_items]

    result_text, selected_events = render_result_text(
        day,
        slot,
        total_new,
        dropped_sensitive,
        sanitized_failed,
        limited_events,
    )

    sources = []
    if max_sources > 0:
        for event in selected_events:
            url = event.get("url")
            if not url:
                continue
            sources.append({"title": event.get("title", "")[:60], "url": url})
            if len(sources) >= max_sources:
                break

    task_id = make_task_id(day, slot, result_text)
    pack = _pack_module()
    payload, raw = pack.pack_muse_handoff(task_id, result_text, sources=sources, version="1")

    stats = {
        "task_id": task_id,
        "total_new": total_new,
        "events": len(selected_events),
        "total_events_before_max_items": len(events),
        "dropped_sensitive": dropped_sensitive,
        "sanitized_platform_names": sanitized_platform_names,
        "policy_count": sum(1 for e in selected_events if e.get("policy")),
        "cross_count": sum(1 for e in selected_events if len(e.get("platforms", [])) > 1),
    }
    return payload, raw, stats


def _is_forbidden_path(path):
    p = Path(path).expanduser()
    abs_path = p.absolute()
    try:
        real_path = Path(os.path.realpath(str(p)))
    except Exception:
        real_path = abs_path

    forbidden_names = {"dashboard.html", "sector_cards.json", "agents.md"}
    for candidate in (abs_path, real_path):
        parts = [part.lower() for part in candidate.parts]
        if "outputs" in parts:
            return True
        if candidate.name.lower() in forbidden_names:
            return True
    return False


def _has_symlink(path):
    p = Path(path).expanduser().absolute()
    try:
        if p.is_symlink():
            return True
    except OSError:
        pass
    for parent in p.parents:
        try:
            if parent.is_symlink():
                return True
        except OSError:
            pass
    return False


def main(argv=None):
    parser = argparse.ArgumentParser(description="Convert TrendRadar increment to muse_inbox_v1 handoff.")
    parser.add_argument("--db", required=True)
    parser.add_argument("--slot")
    parser.add_argument("--max-items", type=int, default=60)
    parser.add_argument("--max-sources", type=int, default=16)
    target = parser.add_mutually_exclusive_group(required=True)
    target.add_argument("--out-dir")
    target.add_argument("--dry-run", action="store_true")
    args = parser.parse_args(argv)

    db_path = Path(args.db)
    match = DB_NAME_RE.match(db_path.name)
    if not match:
        print("bad_db_name", file=sys.stderr)
        return 1
    day = match.group(1)
    try:
        datetime.strptime(day, "%Y-%m-%d")
    except ValueError:
        print("bad_db_name", file=sys.stderr)
        return 1

    if args.slot is not None:
        if not SLOT_RE.fullmatch(args.slot):
            print("bad_slot", file=sys.stderr)
            return 1
        hh, mm = args.slot.split("-")
        if not (0 <= int(hh) <= 23 and 0 <= int(mm) <= 59):
            print("bad_slot", file=sys.stderr)
            return 1

    uri = db_path.resolve().as_uri() + "?mode=ro"
    try:
        conn = sqlite3.connect(uri, uri=True)
    except sqlite3.Error:
        print("bad_db_open", file=sys.stderr)
        return 1

    try:
        data = load_increment(conn, args.slot)
    except sqlite3.Error:
        print("bad_db_query", file=sys.stderr)
        return 1
    finally:
        conn.close()

    if not data.get("rows"):
        print("no_increment")
        return 0

    if not args.dry_run:
        if _has_symlink(args.out_dir):
            print("forbidden_path", file=sys.stderr)
            return 1
        probe_path = Path(args.out_dir) / "handoff" / "probe.json"
        if _is_forbidden_path(probe_path):
            print("forbidden_path", file=sys.stderr)
            return 1

    try:
        pack = _pack_module()
    except (ImportError, OSError, ValueError, KeyError, re.error) as exc:
        print(f"pack_missing: {type(exc).__name__}", file=sys.stderr)
        return 1

    handoff_error = getattr(pack, "HandoffError", None)
    if not isinstance(handoff_error, type):
        handoff_error = Exception

    try:
        payload, raw, stats = build_payload(
            data.get("day") or day,
            data.get("slot") or args.slot,
            data.get("rows", []),
            data.get("failed", []),
            args.max_items,
            args.max_sources,
        )
    except handoff_error as exc:
        print(getattr(exc, "code", "handoff_error"), file=sys.stderr)
        return 1
    except AttributeError:
        print("pack_missing", file=sys.stderr)
        return 1

    if args.dry_run:
        print(raw.decode("utf-8"), end="")
        print(
            f"dry_run task_id={stats['task_id']} events={stats['events']} "
            f"sources={len(payload.get('sources', []))} bytes={len(raw)}",
            file=sys.stderr,
        )
        return 0

    out_path = Path(args.out_dir) / "handoff" / f"{stats['task_id']}.json"
    if _is_forbidden_path(out_path):
        print("forbidden_path", file=sys.stderr)
        return 1
    try:
        if out_path.is_symlink():
            print("forbidden_path", file=sys.stderr)
            return 1
    except OSError:
        print("write_error", file=sys.stderr)
        return 1

    if out_path.exists():
        try:
            if out_path.read_bytes() == raw:
                print("skip_duplicate")
                return 0
        except OSError:
            pass

    try:
        out_path.parent.mkdir(parents=True, exist_ok=True)
        pack.write_handoff(str(out_path), raw)
    except handoff_error as exc:
        print(getattr(exc, "code", "handoff_error"), file=sys.stderr)
        return 1
    except AttributeError:
        print("pack_missing", file=sys.stderr)
        return 1
    except OSError:
        print("write_error", file=sys.stderr)
        return 1

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
