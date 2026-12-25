import json
import sqlite3
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.error import HTTPError
from urllib.parse import urlsplit

from scripts.overseas_phase1 import CONFIG, run, sources

RSS = b'<rss><channel><item><title>Humanoid</title><link>https://example.org/a</link></item></channel></rss>'
ATOM = b'<feed xmlns="http://www.w3.org/2005/Atom"><entry><title>uv</title><link href="https://example.org/b"/></entry></feed>'
EMPTY = b"<rss><channel/></rss>"
DAY = datetime(2026, 12, 21, tzinfo=timezone.utc)


class PhaseOne(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = Path(folder.name) / "health.db"
        self.db = sqlite3.connect(self.path)
        self.addCleanup(lambda: self.db.close())
        self.mail = []
        self.feeds = sources()
        self.blog = self.feeds[2]

    def poll(self, get, feeds=None, now=DAY, **kw):
        return run(self.db, lambda *msg: self.mail.append(msg), feeds=feeds or [self.blog],
                   now=now, get=get, **kw)

    def test_two_empty_then_pause_persists_other_source_and_daily_heartbeat(self):
        calls = []

        def get(url, agent):
            calls.append(url)
            return 200, EMPTY if url == self.blog["url"] else ATOM

        pair = [self.blog, self.feeds[0]]
        self.poll(get, pair)
        self.assertEqual(len(self.mail), 1)
        self.poll(get, pair)
        self.assertIn("failures=2", self.mail[-1][1])
        self.poll(get, pair)
        self.db.close()
        self.db = sqlite3.connect(self.path)
        self.poll(get, pair, DAY + timedelta(days=1))
        self.assertEqual(calls.count(self.blog["url"]), 3)
        self.assertEqual(len(calls), 7)
        self.assertEqual(len(self.mail), 4)
        self.assertIn("blog last_success=缺测 paused=1", self.mail[-1][1])
        self.assertIn("github-releases last_success=2026-12-22", self.mail[-1][1])
        self.assertEqual(self.db.execute("SELECT count,status,failures FROM health WHERE source='blog'").fetchone(),
                         (0, 200, 3))

    def test_immediate_redacted_http_alert_and_recovery(self):
        for code in (403, 429, 500, 599):
            self.poll(lambda *_: (200, RSS))

            def fail(url, agent):
                raise HTTPError(url, code, "private detail", {}, None)

            self.poll(fail)
            self.assertEqual(self.mail[-1], ("海外源告警", f"blog HTTP={code} count=None failures=1 paused=0"))
            self.assertEqual(self.db.execute("SELECT last_success,status,count FROM health").fetchone(),
                             (DAY.isoformat(), code, None))

    def test_unknown_breaks_empty_streak(self):
        self.poll(lambda *_: (200, EMPTY))
        self.poll(lambda *_: (200, b"broken"))
        self.assertEqual(len(self.mail), 1)
        self.assertEqual(self.db.execute("SELECT count,empties,failures FROM health").fetchone(),
                         (None, 0, 2))

    def test_sender_failure_visible_and_heartbeat_retried(self):
        def fail(*args):
            raise OSError("private detail")

        with self.assertRaisesRegex(RuntimeError, "每日健康体检"):
            run(self.db, fail, feeds=self.feeds[:2], now=DAY,
                get=lambda url, _: (403, b"") if "github" in url else (200, RSS))
        self.assertEqual(self.db.execute("SELECT count(*) FROM items").fetchone(), (1,))
        self.poll(lambda *_: (200, RSS))
        self.assertEqual(len(self.mail), 1)

    def test_whitelist_sec_ir_and_missing_contact(self):
        path = self.path.with_suffix(".json")
        config = json.loads(CONFIG.read_text())
        config["investment"]["watchlist"] = [{"cik": "0000000001", "ir_rss": "https://example.org/ir"}]
        path.write_text(json.dumps(config))
        feeds = sources(path)[-2:]
        calls = []

        def get(url, agent):
            calls.append((url, agent))
            if "sec.gov" in url:
                return 200, b'{"filings":{"recent":{"accessionNumber":["1-2"],"form":["8-K"],"primaryDocument":["a.htm"]}}}'
            return 200, RSS

        self.poll(get, feeds)
        self.assertEqual(calls[0][0], "https://example.org/ir")
        agent = "Example Team contact@example.org"
        rows = self.poll(get, feeds, sec_agent=agent)
        self.assertEqual(calls[1], ("https://data.sec.gov/submissions/CIK0000000001.json", agent))
        self.assertEqual(rows[0][2], "https://www.sec.gov/Archives/edgar/data/1/12/a.htm")
        self.assertNotIn(agent, str(self.mail))
        path.write_text(path.read_text().replace("0000000001", "../"))
        with self.assertRaises(ValueError):
            sources(path)

    def test_incremental_show_hn_and_keyword_filter(self):
        calls = []

        def get(url, agent):
            calls.append(url)
            if "stories.json" in url:
                return 200, b"[7]"
            if "item/" in url:
                return 200, b'{"type":"story","title":"Show HN"}'
            return 200, RSS if "arxiv" in url else ATOM.replace(b"/b", url.encode())

        feeds = [f for f in self.feeds if not f["id"].startswith("sec-")]
        self.assertEqual(len(self.poll(get, feeds)), len(feeds))
        self.assertEqual(self.poll(get, feeds), [])
        self.assertEqual(sum("item/" in u for u in calls), 1)
        self.assertEqual(self.poll(lambda *_: (200, ATOM), [self.feeds[1]]), [])
        self.assertEqual(self.db.execute("SELECT sum(failures) FROM health").fetchone(), (0,))

    def test_muse_matrix(self):
        comparison = json.loads(CONFIG.read_text())["comparison"]
        self.assertEqual(len(comparison["columns"]), 5)
        for feed in self.feeds:
            key = feed["id"]
            if key.startswith(("sec-", "ir-")):
                key = key.split("-")[0]
            self.assertEqual(len(comparison[key]), 5)
        blogs = {urlsplit(f["url"]).hostname for f in self.feeds if f["id"].startswith("blog")}
        self.assertEqual(blogs, {"jvns.ca", "lilianweng.github.io", "eugeneyan.com",
                                 "huyenchip.com", "martinfowler.com"})
        hn = [f for f in self.feeds if "hacker-news" in f["url"] or f["id"].startswith("hn-")]
        self.assertEqual(hn, [{"id": "hn-show", "url": "https://hacker-news.firebaseio.com/v0/showstories.json"}])

    def test_watchlist_expansion(self):
        companies = json.loads(CONFIG.read_text())["investment"]["watchlist"]
        self.assertEqual(len({c["ticker"] for c in companies}), 6)
        feeds = {f["id"]: f["url"] for f in self.feeds}
        for company in companies:
            cik = company["cik"]
            self.assertEqual(feeds["sec-" + cik], f"https://data.sec.gov/submissions/CIK{cik}.json")
            expected = None if company["ticker"] == "AVGO" else company["ir_rss"] or None
            self.assertEqual(feeds.get("ir-" + cik), expected)
        self.assertEqual(len(feeds), 18)
        self.assertNotIn("ir-0001730168", feeds)
        self.assertEqual(sum(k.startswith("ir-") for k in feeds), 3)

    def test_conditional_feed_unchanged_is_healthy(self):
        self.poll(lambda *_: (200, RSS, {"ETag": "v1"}))

        def unchanged(url, agent, conditions):
            self.assertEqual(conditions, {"If-None-Match": "v1"})
            raise HTTPError(url, 304, "unchanged", {}, None)

        for _ in range(3):
            self.assertEqual(self.poll(unchanged), [])
        self.assertEqual(self.db.execute("SELECT status,count,failures FROM health").fetchone(),
                         (304, 1, 0))
        self.assertEqual(len(self.mail), 1)
