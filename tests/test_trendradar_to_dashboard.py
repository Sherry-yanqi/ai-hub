"""热榜雷达产出器 trendradar_to_dashboard.py：关键词、URL 安全、增量窗口、契约与原子写入。"""

import contextlib
import importlib.util
import io
import json
import os
import re
import shutil
import socket
import sqlite3
import subprocess
import tempfile
import unittest
from contextlib import closing
from datetime import datetime
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "ops" / "scripts" / "trendradar_to_dashboard.py"
KEYWORDS = ROOT / "config" / "trend_radar_keywords.json"
NODE = shutil.which("node")

spec = importlib.util.spec_from_file_location("trendradar_to_dashboard", SCRIPT)
mod = importlib.util.module_from_spec(spec)
spec.loader.exec_module(mod)

DDL = """
CREATE TABLE platforms (id TEXT PRIMARY KEY, name TEXT NOT NULL, is_active INTEGER DEFAULT 1, updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP);
CREATE TABLE news_items (id INTEGER PRIMARY KEY AUTOINCREMENT, title TEXT NOT NULL, platform_id TEXT NOT NULL, rank INTEGER NOT NULL, url TEXT DEFAULT '', mobile_url TEXT DEFAULT '', first_crawl_time TEXT NOT NULL, last_crawl_time TEXT NOT NULL, crawl_count INTEGER DEFAULT 1);
CREATE TABLE crawl_records (id INTEGER PRIMARY KEY AUTOINCREMENT, crawl_time TEXT NOT NULL UNIQUE, total_items INTEGER DEFAULT 0);
CREATE TABLE crawl_source_status (crawl_record_id INTEGER NOT NULL, platform_id TEXT NOT NULL, status TEXT NOT NULL, PRIMARY KEY (crawl_record_id, platform_id));
"""


def make_db(path, crawls, rows, failed=()):
    with closing(sqlite3.connect(path)) as con:
        con.executescript(DDL)
        con.executemany("insert into platforms(id,name) values (?,?)",
                        [("weibo", "微博"), ("zhihu", "知乎"), ("baidu", "百度热搜")])
        for slot in crawls:
            cur = con.execute("insert into crawl_records(crawl_time,total_items) values (?,?)", (slot, len(rows)))
            for pid in ("weibo", "zhihu", "baidu"):
                con.execute("insert into crawl_source_status values (?,?,?)",
                            (cur.lastrowid, pid, "failed" if pid in failed else "success"))
        con.executemany(
            "insert into news_items(title,platform_id,rank,url,first_crawl_time,last_crawl_time,crawl_count) values (?,?,?,?,?,?,?)",
            rows)
        con.commit()


class KeywordTests(unittest.TestCase):
    def setUp(self):
        self.kw = mod.load_keywords(KEYWORDS)

    def groups(self, title):
        return [g for g, _ in mod.match_groups(title, self.kw)]

    def test_shipped_keywords_load_and_have_core_groups(self):
        names = [g["name"] for g in self.kw["groups"]]
        for expected in ("AI/大模型", "纳斯达克/美股", "黄金", "低空经济", "消费电子"):
            self.assertIn(expected, names)

    def test_ai_is_a_standalone_token_not_a_substring(self):
        self.assertEqual(self.groups("AI 助手火了"), ["AI/大模型"])
        self.assertEqual(self.groups("老师带学生做AI短剧"), ["AI/大模型"])
        self.assertEqual(self.groups("Said the Email from Thailand"), [])
        self.assertEqual(mod.match_groups("全民AI时代", self.kw)[0][1], "AI")

    def test_apple_fruit_is_not_consumer_electronics(self):
        self.assertEqual(self.groups("今年苹果丰收价格下跌"), [])
        self.assertEqual(self.groups("苹果发布新款 iPad"), ["消费电子"])
        self.assertEqual(self.groups("iPhone 销量创新高"), ["消费电子"])

    def test_group_and_global_excludes(self):
        self.assertEqual(self.groups("国庆黄金周出游人次创新高"), [])
        self.assertEqual(self.groups("黄金价格创历史新高"), ["黄金"])
        self.assertEqual(self.groups("震惊！英伟达市值暴涨"), [])

    def test_bad_regex_is_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            bad = Path(tmp, "kw.json")
            bad.write_text(json.dumps({"groups": [{"name": "x", "include": ["/(unclosed/"]}]}), encoding="utf-8")
            with self.assertRaises(mod.KeywordError):
                mod.load_keywords(bad)
            bad.write_text(json.dumps({"groups": []}), encoding="utf-8")
            with self.assertRaises(mod.KeywordError):
                mod.load_keywords(bad)


class UrlTests(unittest.TestCase):
    def test_only_https_matching_platform_without_credentials(self):
        self.assertEqual(mod.safe_url("https://s.weibo.com/weibo?q=AI", "weibo"), "https://s.weibo.com/weibo?q=AI")
        self.assertEqual(mod.safe_url("http://s.weibo.com/x", "weibo"), "")
        self.assertEqual(mod.safe_url("https://evil.example/weibo.com", "weibo"), "")
        self.assertEqual(mod.safe_url("https://weibo.com.evil.example/", "weibo"), "")
        self.assertEqual(mod.safe_url("https://s.weibo.com/x?access_token=abc", "weibo"), "")
        self.assertEqual(mod.safe_url("https://u:p@s.weibo.com/x", "weibo"), "")
        self.assertEqual(mod.safe_url("https://s.weibo.com/a b", "weibo"), "")

    def test_clean_title_strips_controls_and_links(self):
        self.assertEqual(mod.clean_title("AI\u200b  新闻\nhttps://x.example/y 结束"), "AI 新闻 结束")


class BuildTests(unittest.TestCase):
    NOW = datetime(2026, 12, 4, 10, 5, tzinfo=mod.TZ)

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name, "news")
        self.dir.mkdir()
        self.kw = mod.load_keywords(KEYWORDS)
        make_db(self.dir / "2026-12-03.db", ["08-00", "09-30", "22-30"], [
            ("昨天上午的AI新闻已出窗口", "weibo", 3, "https://s.weibo.com/a", "08-00", "09-30", 2),
            ("英伟达昨晚大涨", "zhihu", 1, "https://www.zhihu.com/q/1", "22-30", "22-30", 1),
            ("跨天仍在榜的黄金价格新高", "baidu", 2, "https://www.baidu.com/s?wd=gold", "22-30", "22-30", 1),
        ])
        make_db(self.dir / "2026-12-04.db", ["09-30", "10-00"], [
            ("跨天仍在榜的黄金价格新高", "baidu", 4, "https://www.baidu.com/s?wd=gold", "09-30", "10-00", 2),
            ("DeepSeek 新模型发布", "zhihu", 2, "https://www.zhihu.com/q/2", "10-00", "10-00", 1),
            ("与关键词无关的娱乐新闻", "weibo", 1, "https://s.weibo.com/b", "10-00", "10-00", 1),
            ("芯片股走强但链接不是https", "weibo", 5, "http://s.weibo.com/c", "10-00", "10-00", 1),
            ("AI 泄露 sk-ABCDEFGHIJKLMNOPQRSTU 测试", "weibo", 6, "https://s.weibo.com/d", "10-00", "10-00", 1),
        ], failed=("weibo",))

    def tearDown(self):
        self.tmp.cleanup()

    def test_incremental_window_dedupe_and_contract(self):
        p = mod.build(self.dir, self.kw, now=self.NOW)
        self.assertEqual(p["schema"], "trend_radar_v1")
        self.assertEqual(mod.validate(p), [])
        titles = [i["title"] for i in p["items"]]
        self.assertEqual(titles[0], "DeepSeek 新模型发布")
        self.assertTrue(p["items"][0]["is_new"])
        self.assertEqual(titles.count("跨天仍在榜的黄金价格新高"), 1)
        gold = next(i for i in p["items"] if i["category"] == "黄金")
        self.assertEqual(gold["last_seen"], "2026-12-04T10:00:00+08:00")
        self.assertFalse(gold["is_new"])
        self.assertIn("英伟达昨晚大涨", titles)
        self.assertNotIn("与关键词无关的娱乐新闻", titles)
        self.assertNotIn("昨天上午的AI新闻已出窗口", titles)
        s = p["summary"]
        self.assertEqual(s["last_crawl"], "2026-12-04T10:00:00+08:00")
        self.assertEqual((s["platforms_ok"], s["platforms_failed"], s["platforms"]), (2, 1, 3))
        self.assertEqual(s["new_items"], 1)
        self.assertEqual(s["matched_items"], len(p["items"]))
        self.assertEqual(s["dropped"]["no_https"], 1)
        self.assertEqual(s["dropped"]["sensitive"], 1)
        self.assertEqual(s["dropped"]["stale"], 1)
        self.assertNotIn("sk-", json.dumps(p, ensure_ascii=False))
        self.assertEqual(len({i["id"] for i in p["items"]}), len(p["items"]))
        for item in p["items"]:
            self.assertTrue(item["url"].startswith("https://"))
            self.assertRegex(item["first_seen"], r"^2026-12-0[34]T\d{2}:\d{2}:00\+08:00$")

    def test_window_drops_stale_items(self):
        p = mod.build(self.dir, self.kw, now=self.NOW, window_hours=1)
        titles = [i["title"] for i in p["items"]]
        self.assertNotIn("英伟达昨晚大涨", titles)
        self.assertGreaterEqual(p["summary"]["dropped"]["stale"], 1)

    def test_validate_catches_contract_breaks(self):
        p = mod.build(self.dir, self.kw, now=self.NOW)
        broken = dict(p, items=p["items"] + [dict(p["items"][0])])
        self.assertIn("dup_id", mod.validate(broken))
        broken = dict(p, items=[dict(p["items"][0], url="http://x")])
        self.assertIn("non_https", mod.validate(broken))
        broken = dict(p, items=[dict(p["items"][0], title="")])
        self.assertIn("missing:title", mod.validate(broken))
        broken = dict(p, source="api_key=abc")
        self.assertIn("sensitive", mod.validate(broken))

    def test_long_numeric_article_ids_in_urls_are_not_false_positives(self):
        p = mod.build(self.dir, self.kw, now=self.NOW)
        p["items"][0]["url"] = "https://www.zhihu.com/question/123456789012345678"
        self.assertEqual(mod.validate(p), [])

    def test_main_writes_atomically_without_network(self):
        out = Path(self.tmp.name, "vault", "outputs", "trend_radar.json")
        out.parent.mkdir(parents=True)
        out.write_text('{"old": true}', encoding="utf-8")
        with mock.patch.object(socket, "socket", side_effect=AssertionError("network used")), \
                contextlib.redirect_stdout(io.StringIO()) as stdout:
            rc = mod.main(["--db-dir", str(self.dir), "--out", str(out)])
        self.assertTrue(stdout.getvalue().startswith("ok matched="))
        self.assertEqual(rc, 0)
        data = json.loads(out.read_text(encoding="utf-8"))
        self.assertEqual(data["schema"], "trend_radar_v1")
        self.assertEqual(oct(out.stat().st_mode & 0o777), "0o644")
        self.assertEqual([p.name for p in out.parent.iterdir()], ["trend_radar.json"])

    def test_main_keeps_previous_output_when_no_db(self):
        out = Path(self.tmp.name, "trend_radar.json")
        out.write_text('{"old": true}', encoding="utf-8")
        empty = Path(self.tmp.name, "empty")
        empty.mkdir()
        with contextlib.redirect_stderr(io.StringIO()) as err:
            self.assertEqual(mod.main(["--db-dir", str(empty), "--out", str(out)]), 2)
        self.assertIn("FileNotFoundError", err.getvalue())
        self.assertEqual(json.loads(out.read_text(encoding="utf-8")), {"old": True})

    def test_ignores_non_daily_db_names_and_symlinks(self):
        Path(self.dir, "notes.db").write_bytes(b"")
        os.symlink(self.dir / "2026-12-04.db", self.dir / "2026-12-05.db")
        self.assertEqual([d for d, _ in mod.pick_dbs(self.dir)], ["2026-12-04", "2026-12-03"])


class DashboardWiringTests(unittest.TestCase):
    def test_registry_and_intel_tab_reference_trend_radar(self):
        modules = json.loads((ROOT / "config" / "dashboard_modules.json").read_text(encoding="utf-8"))
        entry = next(m for m in modules if m["id"] == "trend-radar")
        self.assertEqual(entry["entry_type"], "native_data")
        self.assertEqual(entry["source"], "outputs/trend_radar.json")
        self.assertTrue(re.fullmatch(r"(?:outputs|archives)/(?:[\w-]+/)*[\w.-]+\.json", entry["source"], re.ASCII))
        html = (ROOT / "dashboard-legacy.html").read_text(encoding="utf-8")
        self.assertIn('data-imode="trend">热榜雷达<', html)
        self.assertIn("state.moduleData['trend-radar']", html)

    @unittest.skipUnless(NODE, "Node is needed to run the browser's JavaScript")
    def test_trend_radar_summary_line(self):
        html = (ROOT / "dashboard-legacy.html").read_text(encoding="utf-8")
        fmt = re.search(r"^const fmtTime = .*$", html, re.M).group(0)
        obj = re.search(r"^const object = .*$", html, re.M).group(0)
        start = html.index("function trendRadarSummary(")
        end = html.index("\n}\n", start) + 3
        code = "\n".join([fmt, obj, html[start:end], """
        const out = [
          trendRadarSummary({summary: {last_crawl: '2026-12-04T10:00:00+08:00', matched_items: 0, new_items: 0, platforms: 10, platforms_ok: 9}}),
          trendRadarSummary(null), trendRadarSummary({summary: 'x'})
        ];
        console.log(JSON.stringify(out));
        """])
        result = subprocess.run([NODE, "-e", code], capture_output=True, text=True, check=True, timeout=10,
                                env={**os.environ, "TZ": "Asia/Shanghai"})
        line, none, bad = json.loads(result.stdout)
        self.assertTrue(line.startswith("最新抓取："))
        self.assertIn("命中 0", line)
        self.assertIn("本轮新增 0", line)
        self.assertIn("源 9/10", line)
        self.assertEqual((none, bad), ("", ""))


if __name__ == "__main__":
    unittest.main()
