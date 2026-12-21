"""Phase 1 pass with caller-provided vault SQLite connection and sender."""
import json
import re
import time
import xml.etree.ElementTree as ET
from datetime import datetime, timezone
from http.client import HTTPException
from pathlib import Path
from urllib.error import HTTPError
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

CONFIG = Path(__file__).resolve().parents[1] / "config/overseas_phase1.json"


def sources(path=CONFIG):
    config = json.loads(path.read_text(encoding="utf-8"))
    feeds = config["feeds"]
    for company in config["investment"]["watchlist"]:
        cik = company["cik"]
        if not re.fullmatch(r"[0-9]{10}", cik):
            raise ValueError("invalid CIK")
        feeds.append({"id": "sec-" + cik,
                      "url": f"https://data.sec.gov/submissions/CIK{cik}.json"})
        if company.get("ir_rss"):
            feeds.append({"id": "ir-" + cik, "url": company["ir_rss"]})
    ids = set()
    for feed in feeds:
        name = feed["id"]
        url = urlsplit(feed["url"])
        if (not re.fullmatch("[a-z0-9-]{1,48}", name) or name in ids
                or url.scheme != "https" or not url.hostname or url.username is not None):
            raise ValueError("invalid whitelist")
        ids.add(name)
    return [f for f in feeds if f["id"] not in config["disabled_sources"]]


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args):
        return None


def fetch(url, agent, validators=None):
    request = Request(url, headers={"User-Agent": agent, **(validators or {})})
    with build_opener(NoRedirect).open(request, timeout=15) as response:
        return response.status, response.read(), response.headers


def parse_feed(body):
    root = ET.fromstring(body)
    for item in root.findall(".//{*}item") + root.findall("{*}entry"):
        title = item.findtext("{*}title", "").strip()
        link = item.find("{*}link")
        url = (link.get("href") or link.text or "").strip() if link is not None else ""
        key = url or item.findtext("{*}guid") or item.findtext("{*}id")
        if key:
            yield key, title, url


def filings(raw, cik):
    recent = json.loads(raw)["filings"]["recent"]
    base = f"https://www.sec.gov/Archives/edgar/data/{int(cik)}"
    for accession, form, doc in zip(recent["accessionNumber"], recent["form"],
                                    recent["primaryDocument"], strict=True):
        if not isinstance(form, str):
            raise ValueError
        yield accession, form, f"{base}/{accession.replace('-', '')}/{doc}"


def collect(db, feed, get, sec_agent, sec_batch):
    name = feed["id"]
    status = None
    headers = {}
    cached = db.execute("SELECT etag, modified, count FROM validators WHERE url=?",
                        (feed["url"],)).fetchone()

    def read(url):
        nonlocal status, headers
        agent = "ai-hub/1.0"
        if name.startswith("sec-"):
            if not re.fullmatch(r"[^\r\n]+ +[^\s@]+@[^\s@]+\.[^\s@]+", sec_agent):
                raise ValueError("SEC requires organization and contact")
            time.sleep(0.12)
            agent = sec_agent
        status = None
        if cached and url == feed["url"]:
            conditions = {k: v for k, v in zip(("If-None-Match", "If-Modified-Since"), cached) if v}
            result = get(url, agent, conditions)
        else:
            result = get(url, agent)
        status, data = result[:2]
        headers = result[2] if len(result) == 3 else {}
        if status == 304:
            raise HTTPError(url, 304, "unchanged", {}, None)
        if not 200 <= status < 300:
            raise ValueError("HTTP failure")
        return data

    try:
        raw = read(feed["url"])
        if name.startswith("sec-"):
            rows = list(filings(raw, name[4:]))
        elif name == "hn-show":
            ids = json.loads(raw)
            if not isinstance(ids, list):
                raise ValueError
            rows = []
            for ident in dict.fromkeys(ids):
                if type(ident) is not int:
                    raise ValueError
                key = f"hn:{ident}"
                if db.execute("SELECT 1 FROM items WHERE id=?", (key,)).fetchone():
                    continue
                story = json.loads(read(f"https://hacker-news.firebaseio.com/v0/item/{ident}.json"))
                if not story or story.get("type") != "story" or not story.get("title"):
                    continue
                link = story.get("url") or f"https://news.ycombinator.com/item?id={ident}"
                if not isinstance(link, str) or not isinstance(story["title"], str):
                    raise ValueError
                rows.append((key, story["title"], link))
            return status, len(ids), rows
        else:
            rows = list(parse_feed(raw))
        count = len(rows)
        words = feed.get("keywords")
        if words:
            rows = [r for r in rows if any(w.casefold() in r[1].casefold() for w in words)]
        etag, modified = headers.get("ETag"), headers.get("Last-Modified")
        if name.startswith("sec-") and sec_batch is not None:
            known = {row[0] for row in db.execute(
                "SELECT id FROM items WHERE source=?", (name,))}
            rows = [row for row in rows if row[0] not in known]
            if len(rows) > sec_batch:
                # A 304 on the next poll would strand the rest of this snapshot.
                etag = modified = None
                rows = rows[:sec_batch]
        if count and (etag or modified):
            db.execute("INSERT OR REPLACE INTO validators VALUES(?,?,?,?)",
                       (feed["url"], etag, modified, count))
        elif cached:
            db.execute("DELETE FROM validators WHERE url=?", (feed["url"],))
        return status, count, rows
    except HTTPError as error:
        if error.code == 304 and cached:
            return 304, cached[2], []
        return error.code, None, []
    except (OSError, HTTPException, ValueError, TypeError, AttributeError,
            LookupError, ET.ParseError):
        return status, None, []


def run(db, send, *, feeds=None, get=fetch, sec_agent="", now=None, sec_batch=None):
    """Return new rows. send(subject, body) raises on failure. Use a dedicated DB.

    Count measures source entries before filtering or deduplication. A validated
    304 retains the cached snapshot size. Failures without a count store NULL.
    """
    feeds = sources() if feeds is None else feeds
    db.executescript("""
        CREATE TABLE IF NOT EXISTS health(
            source TEXT PRIMARY KEY, last_success TEXT, count INTEGER, status INTEGER,
            failures INTEGER DEFAULT 0, empties INTEGER DEFAULT 0, paused INTEGER DEFAULT 0);
        CREATE TABLE IF NOT EXISTS items(id TEXT PRIMARY KEY, source TEXT, title TEXT, url TEXT);
        CREATE TABLE IF NOT EXISTS validators(url TEXT PRIMARY KEY, etag TEXT, modified TEXT, count INTEGER);
        CREATE TABLE IF NOT EXISTS heartbeat(day TEXT PRIMARY KEY);
    """)
    added, report, unsent = [], [], []

    def notify(subject, body):
        try:
            send(subject, body)
            return True
        except Exception:
            unsent.append(subject)
            return False

    for feed in feeds:
        name = feed["id"]
        alert = False
        with db:
            db.execute("INSERT OR IGNORE INTO health(source) VALUES(?)", (name,))
            last, failures, empty, paused = db.execute(
                "SELECT last_success, failures, empties, paused FROM health WHERE source=?",
                (name,)).fetchone()
            if not paused:
                status, count, rows = collect(db, feed, get, sec_agent, sec_batch)
                failures = 0 if count else failures + 1
                empty = empty + 1 if count == 0 else 0
                paused = int(failures >= 3)
                if count:
                    last = (now or datetime.now(timezone.utc)).isoformat()
                db.execute("UPDATE health SET last_success=?,count=?,status=?,failures=?,"
                           "empties=?,paused=? WHERE source=?",
                           (last, count, status, failures, empty, paused, name))
                for key, title, url in rows:
                    if db.execute("INSERT OR IGNORE INTO items VALUES(?,?,?,?)",
                                  (key, name, title, url)).rowcount:
                        added.append((name, title, url))
                alert = empty == 2 or status in (403, 429) or 500 <= (status or 0) < 600 or paused
        if alert:
            notify("海外源告警", f"{name} HTTP={status} count={count} failures={failures} paused={paused}")
        report.append(f"{name} last_success={last or '缺测'} paused={paused}")

    day = (now or datetime.now(timezone.utc)).date().isoformat()
    if not db.execute("SELECT 1 FROM heartbeat WHERE day=?", (day,)).fetchone():
        if notify("每日健康体检 " + day, "\n".join(report)):
            with db:
                db.execute("INSERT INTO heartbeat VALUES(?)", (day,))
    if unsent:
        raise RuntimeError("通知失败 " + ", ".join(unsent))
    return added
