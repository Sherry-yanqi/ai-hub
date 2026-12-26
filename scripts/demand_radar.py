"""Private demand digest. Set DEMAND_RADAR_DIR to a private vault subdirectory.
Use --dry-run to print and persist, or --send-email for authenticated SMTP SSL
(DEMAND_SMTP_HOST, DEMAND_SMTP_PORT default 465, DEMAND_SMTP_USER,
DEMAND_SMTP_PASSWORD, DEMAND_MAIL_FROM, DEMAND_MAIL_TO).
"""
import argparse
from datetime import datetime, timedelta, timezone
from email.message import EmailMessage
from email.utils import parsedate_to_datetime
from html import unescape
from http.client import HTTPException
import json
import os
from pathlib import Path
import re
import smtplib
import sqlite3
import ssl
from urllib.parse import parse_qsl, urlencode, urljoin, urlsplit, urlunsplit
from urllib.request import Request, urlopen
import xml.etree.ElementTree as ET

CN = timezone(timedelta(hours=8))
WORDS = "数据清洗 数据治理 报表 标书 自动化 RPA 外包 定制".split()
TRACKS = ("海外美元", "国内 B2B")


def sources(now):
    for sub in ("automation", "smallbusiness", "forhire", "n8n"):
        yield "r/" + sub, 0, f"https://www.reddit.com/r/{sub}/new/.rss?limit=100"
    for word in "automation workflow scrape excel report AI budget hire".split():
        query = urlencode(dict(query=word, tags="story", hitsPerPage=50,
                               numericFilters=f"created_at_i>={int(now.timestamp())-259200}"))
        yield "HN/" + word, 0, "https://hn.algolia.com/api/v1/search_by_date?" + query
    for node in ("jobs", "outsourcing"):
        yield "V2EX/" + node, 1, f"https://www.v2ex.com/feed/{node}.xml"
    for word in WORDS:
        query = urlencode(dict(searchtype=1, page_index=1, bidSort=0, buyerName="",
                               projectId="", pinMu=0, bidType=0, dbselect="bidx",
                               kw=word, start_time="", end_time="", timeType=2,
                               displayZone="", zoneId="", pppStatus=0, agentName=""))
        yield "CCGP/" + word, 1, "https://search.ccgp.gov.cn/bxsearch?" + query


MAX_RESPONSE = 2 * 1024 * 1024


def fetch(url):
    with urlopen(Request(url, headers={"User-Agent": "DemandRadar/1.0"}), timeout=12) as response:
        size = response.headers.get("Content-Length")
        if size is not None and not 0 <= int(size) <= MAX_RESPONSE:
            raise ValueError("invalid response length")
        body = response.read(MAX_RESPONSE + 1)
        if len(body) > MAX_RESPONSE:
            raise ValueError("response too large")
        try:
            return body.decode(response.headers.get_content_charset() or "utf-8")
        except LookupError as exc:
            raise ValueError("unknown encoding") from exc


def probe(now):
    """One fixed small sample per track. No SMTP, local state, or raw records."""
    success = True
    for name, _, base in sources(now):
        if name not in ("HN/excel", "V2EX/jobs"):
            continue
        try:
            count = sum(1 for _ in parse(name, fetch(base.replace("hitsPerPage=50", "hitsPerPage=3")), base))
            print(name, "records", count)
            success &= count > 0
        except (OSError, HTTPException, ValueError, ET.ParseError, KeyError, TypeError, AttributeError) as exc:
            print(name, type(exc).__name__)
            success = False
    return 0 if success else 1


def clean(value):
    return " ".join(unescape(re.sub(r"<[^>]*>", " ", value or "")).split())


def feed(body):
    root = ET.fromstring(body)
    for node in root.iter():
        node.tag = node.tag.split("}")[-1]
    for item in root.findall(".//entry") + root.findall(".//item"):
        def field(*keys):
            return next((item.findtext(k) for k in keys if item.findtext(k)), "")
        link = next((a.get("href") or a.text for a in item.findall("link")
                     if a.get("rel", "alternate") == "alternate"), "")
        yield (field("title"), field("content", "description", "summary"),
               link, field("author/name", "creator", "author"),
               field("published", "pubDate", "updated"))


def parse(name, body, base):
    if name.startswith("HN/"):
        for hit in json.loads(body)["hits"]:
            yield (hit.get("title"), hit.get("story_text"),
                   "https://news.ycombinator.com/item?id=" + str(hit["objectID"]),
                   hit.get("author"), hit.get("created_at") or hit.get("created_at_i"))
    elif name.startswith("CCGP/"):
        for row in re.findall(r"<li\b[^>]*>(.*?)</li>", body, re.I | re.S):
            anchor = re.search(r"""<a\b[^>]*?href\s*=\s*['"]([^'"]+)['"][^>]*>(.*?)</a>""",
                               row, re.I | re.S)
            content = clean(row)
            buyer = re.search(r"采购人(?:信息|名称)?\s*[:：]\s*([^|｜，,\s]+)", content)
            if anchor and buyer:
                yield anchor[2], content, urljoin(base, unescape(anchor[1])), buyer[1], None
    else:
        yield from feed(body)


def normalize(url):
    parts = urlsplit(url)
    if parts.scheme not in ("http", "https") or not parts.hostname or parts.username:
        return ""
    query = sorted((k, v) for k, v in parse_qsl(parts.query, keep_blank_values=True)
                   if not k.lower().startswith(("utm_", "fbclid", "gclid")))
    return urlunsplit((parts.scheme, parts.netloc.lower(), parts.path.rstrip("/"),
                       urlencode(query), ""))


def recent(value, now):
    if isinstance(value, int):
        stamp = datetime.fromtimestamp(value, timezone.utc)
    else:
        try:
            value = value.replace("Z", "+0000")
            if value[-3:-2] == ":":
                value = value[:-3] + value[-2:]
            fmt = "%Y-%m-%dT%H:%M:%S" + (".%f" if "." in value else "")
            stamp = datetime.strptime(value, fmt + "%z")
        except ValueError:
            stamp = parsedate_to_datetime(value)
    return timedelta(0) <= now - stamp <= timedelta(hours=72)


def score(track, row, now):
    title, detail, link, author, date = row
    title, detail, author = map(clean, (title, detail, author))
    content = title + " " + detail
    url = normalize(link)
    if not title or not url:
        return
    budget = re.search(r"(?:预算(?:金额)?|最高限价|budget)\s*[:：为]?\s*(?:人民币|USD)?\s*[$￥¥]?[\d,.]+\s*(?:万元|万|元|USD|k)?|[$￥¥]\s*[\d,.]+[kK]?|\d+\s*USD", content, re.I)
    contact = re.search(r"联系方式[:：]\s*[^\s|，。]+|联系人[:：]\s*[^\s|，。]+|联系电话[:：]\s*[\d-]+", content)
    if track:
        if not author or not re.search("|".join(WORDS), content, re.I):
            return
        if re.search("求职|接单|承接|中标公告|成交公告|废标|更正公告", title):
            return
        pain = re.search("需要|需求|寻求|寻找|求助|求外包|招聘|招标|采购公告|竞争性磋商|询价|希望|想找", content)
        if not pain:
            return
    else:
        if not date or not recent(date, now):
            return
        if not re.search(r"\b(?:automat\w*|workflow\w*|scrap\w*|excel|report\w*|ai|budget|hire|hiring|n8n)\b", content, re.I):
            return
        if re.search(r"for hire|looking for (?:work|a job|clients)|i (?:offer|built)|we (?:offer|built)|show hn|try (?:my|our)|self.promo|available for hire", content, re.I):
            return
        pain = re.search(r"\b(?:need(?:s|ed)?|hiring|looking for|struggl\w*|manual(?:ly)?|help|problem|takes hours|want to|how (?:do|can) i|to hire)\b", content, re.I)
        if not pain and not budget:
            return
    points = 3 * bool(budget) + 2 * bool(pain) + bool(contact) + bool(author)
    fields = " · ".join(m[0].strip() for m in (budget, contact) if m)
    return points, url, title, author, fields, detail[:280]


def collect(now):
    groups = [{}, {}]
    errors = []
    for name, track, base in sources(now):
        try:
            for row in parse(name, fetch(base), base):
                try:
                    card = score(track, row, now)
                except (ValueError, TypeError, OverflowError):
                    continue
                if card:
                    group = groups[track]
                    group[card[1]] = max(card, group.get(card[1], ()))
        except (OSError, HTTPException, ValueError, ET.ParseError, KeyError, TypeError, AttributeError) as exc:
            errors.append(f"{name} {type(exc).__name__}")
    return groups, errors


def send(day, report):
    env = os.environ
    msg = EmailMessage()
    msg["Subject"] = "[Jarvis-Demand-Radar] " + day
    msg["From"] = env["DEMAND_MAIL_FROM"]
    msg["To"] = env["DEMAND_MAIL_TO"]
    msg.set_content(report)
    with smtplib.SMTP_SSL(env["DEMAND_SMTP_HOST"], int(env.get("DEMAND_SMTP_PORT", 465)),
                          timeout=20, context=ssl.create_default_context()) as smtp:
        smtp.login(env["DEMAND_SMTP_USER"], env["DEMAND_SMTP_PASSWORD"])
        smtp.send_message(msg)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    modes = parser.add_mutually_exclusive_group(required=True)
    modes.add_argument("--dry-run", action="store_true")
    modes.add_argument("--send-email", action="store_true")
    modes.add_argument("--probe", action="store_true", help="Read two sources without mail or persistence")
    args = parser.parse_args(argv)
    if args.probe:
        return probe(datetime.now(CN))
    if not os.getenv("DEMAND_RADAR_DIR"):
        parser.error("Set DEMAND_RADAR_DIR to a private directory")
    folder = Path(os.environ["DEMAND_RADAR_DIR"]).expanduser()
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    now = datetime.now(CN)
    day = now.date().isoformat()
    groups, errors = collect(now)
    lines = ["# 私密需求日报 " + day]
    db = sqlite3.connect(str(folder / ("preview.sqlite3" if args.dry_run else "seen.sqlite3")))
    try:
        with db:
            db.execute("CREATE TABLE IF NOT EXISTS seen(url TEXT PRIMARY KEY)")
            for label, group in zip(TRACKS, groups):
                lines.append("## " + label)
                count = 0
                for points, url, title, author, fields, detail in sorted(group.values(), reverse=True):
                    if not db.execute("INSERT OR IGNORE INTO seen VALUES (?)", (url,)).rowcount:
                        continue
                    lines.append(f"### {title}\n\n{points} 分 · {author or '匿名'} · {fields}\n\n{detail}\n\n<{url}>")
                    count += 1
                    if count == 5:
                        break
                if not count:
                    lines.append("暂无新增")
            if errors:
                lines.extend(["## 来源异常", *errors])
            report = "\n\n".join(lines)
            path = folder / f"demand-{now:%Y-%m-%d-%H%M%S-%f}.md"
            path.write_text(report + "\n", encoding="utf-8")
            if args.send_email:
                send(day, report)
            else:
                print(report)
    finally:
        db.close()


if __name__ == "__main__":
    os.umask(0o077)
    raise SystemExit(main())
