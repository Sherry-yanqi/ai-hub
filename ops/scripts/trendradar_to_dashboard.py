#!/usr/bin/env python3
"""TrendRadar SQLite -> 驾驶舱「热榜雷达」trend_radar_v1（纯关键词、零 AI、零外发）。

只读 TrendRadar 每日 SQLite（output/news/YYYY-MM-DD.db），按关键词表分组，
先写临时文件再原子替换到驾驶舱可读路径（默认 vault/outputs/trend_radar.json）。
仅用 Python 标准库；不访问网络。
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sqlite3
import sys
import tempfile
import unicodedata
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import parse_qsl, urlsplit

SCHEMA = "trend_radar_v1"
TZ = timezone(timedelta(hours=8))
DB_NAME_RE = re.compile(r"^(\d{4}-\d{2}-\d{2})\.db$")
SLOT_RE = re.compile(r"^(\d{2})[-:](\d{2})$")
MAX_ITEMS = 200
MAX_BYTES = 256 * 1024
TITLE_LIMIT = 120

PLATFORM_DOMAINS = {
    "toutiao": "toutiao.com", "baidu": "baidu.com", "wallstreetcn-hot": "wallstreetcn.com",
    "thepaper": "thepaper.cn", "cls-hot": "cls.cn", "ifeng": "ifeng.com", "weibo": "weibo.com",
    "zhihu": "zhihu.com", "bilibili-hot-search": "bilibili.com", "douyin": "douyin.com",
    "tieba": "baidu.com",
}
CREDENTIAL_PARAMS = ("key", "token", "secret", "password", "auth", "sig", "session")
SENSITIVE_RE = re.compile(
    r"(sk-[A-Za-z0-9]{16,}|gh[pousr]_[A-Za-z0-9_]{20,}|api[_-]?key|access[_-]?token|bearer\s|"
    r"\b\d{17}[0-9Xx]\b|银行卡|身份证号|保单号|订单号|公司内部|<[a-zA-Z/!?])",
    re.IGNORECASE,
)


class KeywordError(ValueError):
    pass


def _compile_term(term):
    """普通词或 /正则/，可用 `模式 => 别名` 指定展示用的命中词。"""
    term = str(term).strip()
    label = None
    if " => " in term:
        term, label = (part.strip() for part in term.split(" => ", 1))
    if not term:
        raise KeywordError("empty keyword")
    if len(term) > 2 and term.startswith("/") and term.endswith("/"):
        try:
            return label or term[1:-1], re.compile(term[1:-1], re.IGNORECASE)
        except re.error as exc:
            raise KeywordError(f"bad regex {term!r}: {exc}") from exc
    return label or term, re.compile(re.escape(term), re.IGNORECASE)


def load_keywords(path):
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    groups = []
    for raw in data.get("groups") or []:
        name = str(raw.get("name") or "").strip()
        include = [_compile_term(t) for t in raw.get("include") or []]
        if not name or not include:
            raise KeywordError("group needs name and include")
        groups.append({"name": name, "include": include,
                       "exclude": [_compile_term(t) for t in raw.get("exclude") or []]})
    if not groups:
        raise KeywordError("no keyword groups")
    return {"global_exclude": [_compile_term(t) for t in data.get("global_exclude") or []], "groups": groups}


def match_groups(title, keywords):
    """返回 [(组名, 命中词)]，全局排除或组内排除命中则不计。"""
    if any(rx.search(title) for _, rx in keywords["global_exclude"]):
        return []
    hits = []
    for group in keywords["groups"]:
        if any(rx.search(title) for _, rx in group["exclude"]):
            continue
        for term, rx in group["include"]:
            if rx.search(title):
                hits.append((group["name"], term))
                break
    return hits


def clean_title(value):
    text = unicodedata.normalize("NFKC", str(value or ""))
    text = "".join(" " if ch in "\r\n\t" else ch for ch in text if unicodedata.category(ch) not in ("Cc", "Cf") or ch in "\r\n\t")
    text = re.sub(r"https?://\S+", " ", text)
    text = re.sub(r"\s+", " ", text).strip()
    return text[:TITLE_LIMIT]


def safe_url(url, platform_id):
    url = str(url or "").strip()
    if not url.startswith("https://") or len(url) > 600 or any(c.isspace() for c in url):
        return ""
    parts = urlsplit(url)
    host = (parts.hostname or "").lower()
    if not host or parts.username or parts.password:
        return ""
    domain = PLATFORM_DOMAINS.get(platform_id)
    if domain and not (host == domain or host.endswith("." + domain)):
        return ""
    for name, _ in parse_qsl(parts.query, keep_blank_values=True):
        low = name.lower()
        if any(p in low for p in CREDENTIAL_PARAMS):
            return ""
    return url


def slot_iso(day, slot):
    match = SLOT_RE.match(str(slot or ""))
    if not match:
        return None
    hh, mm = int(match.group(1)), int(match.group(2))
    if hh > 23 or mm > 59:
        return None
    base = datetime.strptime(day, "%Y-%m-%d").replace(hour=hh, minute=mm, tzinfo=TZ)
    return base.isoformat(timespec="seconds")


def pick_dbs(db_dir, count=2):
    found = []
    for path in Path(db_dir).glob("*.db"):
        m = DB_NAME_RE.match(path.name)
        if m and path.is_file() and not path.is_symlink():
            found.append((m.group(1), path))
    found.sort(reverse=True)
    return found[:count]


def _ro(path):
    return sqlite3.connect(f"file:{path}?mode=ro", uri=True)


def read_db(day, path):
    con = _ro(path)
    try:
        names = dict(con.execute("select id, name from platforms").fetchall())
        crawls = con.execute("select id, crawl_time from crawl_records order by crawl_time").fetchall()
        rows = con.execute(
            "select title, platform_id, rank, url, first_crawl_time, last_crawl_time, crawl_count from news_items"
        ).fetchall()
        status = {}
        if crawls:
            status = dict(con.execute(
                "select status, count(*) from crawl_source_status where crawl_record_id=? group by status",
                (crawls[-1][0],)).fetchall())
    finally:
        con.close()
    return {"day": day, "names": names, "crawls": [slot_iso(day, c[1]) for c in crawls], "rows": rows, "status": status}


def build(db_dir, keywords, now=None, window_hours=24, max_items=MAX_ITEMS):
    now = now or datetime.now(TZ)
    dbs = pick_dbs(db_dir)
    if not dbs:
        raise FileNotFoundError("no TrendRadar db")
    loaded = [read_db(day, path) for day, path in dbs]
    latest = loaded[0]
    names = {}
    for part in reversed(loaded):
        names.update(part["names"])
    last_crawl = next((c for c in reversed(latest["crawls"]) if c), None)
    cutoff = now - timedelta(hours=window_hours)
    items, seen = [], set()
    dropped = {"sensitive": 0, "no_https": 0, "stale": 0}
    group_counts = {}
    for part in loaded:
        for title, pid, rank, url, fct, lct, count in part["rows"]:
            title = clean_title(title)
            if not title:
                continue
            hits = match_groups(title, keywords)
            if not hits:
                continue
            if SENSITIVE_RE.search(title):
                dropped["sensitive"] += 1
                continue
            link = safe_url(url, pid)
            if not link:
                dropped["no_https"] += 1
                continue
            first_seen, last_seen = slot_iso(part["day"], fct), slot_iso(part["day"], lct)
            if not last_seen or datetime.fromisoformat(last_seen) < cutoff:
                dropped["stale"] += 1
                continue
            key = hashlib.sha1(f"{pid}|{link}".encode("utf-8")).hexdigest()[:16]
            if key in seen:
                continue
            seen.add(key)
            rank = int(rank or 0) or 99
            source = names.get(pid, pid)
            group_names = [g for g, _ in hits]
            for g in group_names:
                group_counts[g] = group_counts.get(g, 0) + 1
            is_new = part is latest and first_seen is not None and first_seen == last_crawl
            items.append({
                "id": key, "title": title, "url": link, "source": source, "category": group_names[0],
                "summary": f"{source} 第 {rank} 名 · 首次 {first_seen[5:16].replace('T', ' ')} · 最近 {last_seen[5:16].replace('T', ' ')} · 上榜 {int(count or 1)} 次",
                "score": max(0, 100 - (rank - 1) * 3), "rank": rank, "platform_id": pid,
                "first_seen": first_seen, "last_seen": last_seen, "seen_count": int(count or 1),
                "is_new": bool(is_new), "matched_groups": group_names, "matched_terms": [t for _, t in hits],
            })
    items.sort(key=lambda x: (not x["is_new"], -datetime.fromisoformat(x["last_seen"]).timestamp(), x["rank"]))
    items = items[:max_items]
    status = latest["status"]
    payload = {
        "schema": SCHEMA,
        "updated_at": now.isoformat(timespec="seconds"),
        "source": "TrendRadar 本机 newsnow（127.0.0.1）· 纯关键词 · 零 AI · 零推送",
        "mode": "incremental",
        "summary": {
            "matched_items": len(items), "new_items": sum(1 for i in items if i["is_new"]),
            "groups": len(group_counts), "group_counts": dict(sorted(group_counts.items(), key=lambda kv: -kv[1])),
            "platforms": len(names), "platforms_ok": status.get("success", 0), "platforms_failed": status.get("failed", 0),
            "last_crawl": last_crawl, "crawls_today": len([c for c in latest["crawls"] if c]),
            "window_hours": window_hours, "dropped": dropped,
        },
        "items": items,
    }
    return payload


def validate(payload):
    errors = []
    if payload.get("schema") != SCHEMA:
        errors.append("schema")
    ids = set()
    for item in payload.get("items", []):
        for field in ("id", "title", "url", "source", "category", "summary", "score"):
            if item.get(field) in (None, ""):
                errors.append(f"missing:{field}")
        if not str(item.get("url", "")).startswith("https://"):
            errors.append("non_https")
        if item.get("id") in ids:
            errors.append("dup_id")
        ids.add(item.get("id"))
    raw = json.dumps(payload, ensure_ascii=False)
    # URL 已在 safe_url 里过滤凭证参数；扫描时去掉 URL，避免长数字文章 ID 误判为证件号。
    scrubbed = dict(payload, items=[dict(i, url="") for i in payload.get("items", [])])
    if SENSITIVE_RE.search(json.dumps(scrubbed, ensure_ascii=False)):
        errors.append("sensitive")
    if len(raw.encode("utf-8")) > MAX_BYTES:
        errors.append("too_large")
    return errors


def write_atomic(payload, out):
    out = Path(out)
    out.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".trend_radar.", suffix=".tmp", dir=str(out.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump(payload, stream, ensure_ascii=False, indent=1)
            stream.write("\n")
        os.chmod(tmp, 0o644)
        os.replace(tmp, out)
    except BaseException:
        if os.path.exists(tmp):
            os.unlink(tmp)
        raise


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db-dir", required=True)
    parser.add_argument("--out", required=True)
    parser.add_argument("--keywords", default=str(Path(__file__).resolve().parents[2] / "config" / "trend_radar_keywords.json"))
    parser.add_argument("--window-hours", type=int, default=24)
    args = parser.parse_args(argv)
    try:
        payload = build(args.db_dir, load_keywords(args.keywords), window_hours=args.window_hours)
    except (FileNotFoundError, KeywordError, sqlite3.Error, ValueError) as exc:
        print(f"error {type(exc).__name__}", file=sys.stderr)
        return 2
    errors = validate(payload)
    if errors:
        print("invalid " + ",".join(sorted(set(errors))), file=sys.stderr)
        return 3
    write_atomic(payload, args.out)
    s = payload["summary"]
    print(f"ok matched={s['matched_items']} new={s['new_items']} groups={s['groups']} last_crawl={s['last_crawl']}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
