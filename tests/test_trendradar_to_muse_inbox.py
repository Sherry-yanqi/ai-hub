#!/usr/bin/env python3
import contextlib
import importlib.util
import io
import json
import os
import re
import sqlite3
import tempfile
import types
import unittest
from unittest.mock import patch
from pathlib import Path
from urllib.parse import parse_qsl, urlsplit

ROOT = Path(__file__).resolve().parents[1]
SCRIPT_PATH = ROOT / "ops" / "scripts" / "trendradar_to_muse_inbox.py"
FIXTURE_PATH = ROOT / "tests" / "fixtures" / "trendradar_increment.sample.json"

spec = importlib.util.spec_from_file_location("trendradar_to_muse_inbox", SCRIPT_PATH)
tr = importlib.util.module_from_spec(spec)
spec.loader.exec_module(tr)


def _install_pack_stub_if_missing():
    pack_path = ROOT / "ops" / "scripts" / "pack_muse_handoff.py"
    if pack_path.exists():
        return

    class HandoffError(Exception):
        def __init__(self, code, message):
            super().__init__(message)
            self.code = code

    SECRET_PATTERNS = [
        re.compile(r"sk-[A-Za-z0-9]{20}", re.IGNORECASE),
        re.compile(r"\b\d{17}[0-9Xx]\b"),
        re.compile(r"api[_\-]?key", re.IGNORECASE),
        re.compile(r"access[_\-]?token", re.IGNORECASE),
    ]
    SENSITIVE_PATTERNS = [
        "银行卡",
        "身份证",
        "证件号",
        "订单号",
        "保单",
        "私人账单",
        "伴侣档案",
        "公司内部",
    ]
    HTML_PATTERN = re.compile(r"<[a-zA-Z/!?]")
    FORBIDDEN_PATTERNS = list(SECRET_PATTERNS) + list(SENSITIVE_PATTERNS) + [HTML_PATTERN]

    def _match_any(patterns, text):
        for pattern in patterns:
            try:
                if hasattr(pattern, "search"):
                    if pattern.search(text):
                        return True
                else:
                    if re.search(str(pattern), text):
                        return True
            except re.error:
                if str(pattern) in text:
                    return True
        return False

    def _bad_source_param(key):
        k = str(key or "").lower()
        if not k:
            return True
        if k in {"key", "token", "secret", "password", "auth", "sig", "signature", "access_token"}:
            return True
        return any(item in k for item in ("key", "token", "secret", "password", "auth", "sig"))

    def _source_url_ok(url):
        if not isinstance(url, str) or not url.startswith("https://"):
            return False
        parts = urlsplit(url)
        if "@" in parts.netloc:
            return False
        try:
            items = parse_qsl(parts.query, keep_blank_values=True)
        except ValueError:
            return False
        for key, _ in items:
            if _bad_source_param(key):
                return False
        return True

    def pack_muse_handoff(task_id, result_text, sources=None, version="1"):
        if not re.fullmatch(r"[A-Za-z0-9._-]{1,64}", str(task_id or "")):
            raise HandoffError("bad_task_id", "invalid task_id")
        if version != "1":
            raise HandoffError("bad_version", "invalid version")
        if not isinstance(result_text, str) or not result_text.strip():
            raise HandoffError("bad_result_text", "empty result_text")
        if any((ord(ch) < 32 and ch not in "\r\n\t") or ord(ch) == 127 for ch in result_text):
            raise HandoffError("bad_result_text", "control chars")
        if _match_any(FORBIDDEN_PATTERNS, result_text):
            raise HandoffError("sensitive_result_text", "sensitive result_text")

        sources = list(sources or [])
        for source in sources:
            if not isinstance(source, dict):
                raise HandoffError("bad_source", "source not object")
            title = source.get("title", "")
            url = source.get("url", "")
            if not isinstance(title, str) or len(title) > 120:
                raise HandoffError("bad_source_title", "invalid source title")
            if not _source_url_ok(url):
                raise HandoffError("bad_source_url", "invalid source url")

        payload = {
            "schema": "muse_inbox_v1",
            "task_id": task_id,
            "version": version,
            "result_text": result_text,
            "sources": sources,
        }
        raw = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        if len(raw) > 64 * 1024:
            raise HandoffError("too_large", "payload too large")
        return payload, raw

    def write_handoff(path, raw):
        p = Path(path)
        parts = [part.lower() for part in p.absolute().parts]
        if "outputs" in parts or p.name.lower() in {"dashboard.html", "sector_cards.json", "agents.md"}:
            raise HandoffError("forbidden_path", "forbidden path")
        data = raw.encode("utf-8") if isinstance(raw, str) else raw
        p.parent.mkdir(parents=True, exist_ok=True)
        tmp = Path(str(p) + ".tmp")
        tmp.write_bytes(data)
        os.replace(tmp, p)

    stub = types.ModuleType("pack_muse_handoff_stub")
    stub.HandoffError = HandoffError
    stub.SECRET_PATTERNS = SECRET_PATTERNS
    stub.SENSITIVE_PATTERNS = SENSITIVE_PATTERNS
    stub.HTML_PATTERN = HTML_PATTERN
    stub.pack_muse_handoff = pack_muse_handoff
    stub.write_handoff = write_handoff

    tr._pack_cache = stub
    tr._pack_module = lambda: stub


_install_pack_stub_if_missing()

PLATFORM_NAMES = {
    "toutiao": "今日头条",
    "baidu": "百度热搜",
    "wallstreetcn-hot": "华尔街见闻",
    "thepaper": "澎湃新闻",
    "cls-hot": "财联社",
    "ifeng": "凤凰网",
    "weibo": "微博",
    "zhihu": "知乎热榜",
    "bilibili-hot-search": "B站热搜",
    "douyin": "抖音",
    "tieba": "贴吧",
}


def make_db(path, rows, crawl_times, failed=None):
    failed_map = {}
    if failed:
        if isinstance(failed, dict):
            for key, value in failed.items():
                failed_map[key] = list(value)
        else:
            for item in failed:
                if isinstance(item, (list, tuple)) and len(item) >= 2:
                    failed_map.setdefault(item[0], []).append(item[1])

    default_slot = crawl_times[-1] if crawl_times else "00-00"
    conn = sqlite3.connect(str(path))
    try:
        conn.executescript(
            """
            CREATE TABLE platforms(
                id TEXT PRIMARY KEY,
                name TEXT NOT NULL,
                is_active INTEGER DEFAULT 1,
                updated_at TIMESTAMP
            );
            CREATE TABLE news_items(
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                title TEXT NOT NULL,
                platform_id TEXT NOT NULL,
                rank INTEGER NOT NULL,
                url TEXT DEFAULT '',
                mobile_url TEXT DEFAULT '',
                first_crawl_time TEXT NOT NULL,
                last_crawl_time TEXT NOT NULL,
                crawl_count INTEGER DEFAULT 1,
                created_at TEXT,
                updated_at TEXT
            );
            CREATE TABLE crawl_records(
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                crawl_time TEXT NOT NULL UNIQUE,
                total_items INTEGER DEFAULT 0,
                created_at TEXT
            );
            CREATE TABLE crawl_source_status(
                crawl_record_id INTEGER,
                platform_id TEXT,
                status TEXT CHECK(status IN ('success','failed')),
                PRIMARY KEY(crawl_record_id, platform_id)
            );
            """
        )

        def ensure_platform(platform_id, name=None):
            if not platform_id:
                return
            platform_id = str(platform_id)
            platform_name = name or PLATFORM_NAMES.get(platform_id, platform_id)
            conn.execute(
                "INSERT OR IGNORE INTO platforms(id, name, is_active, updated_at) VALUES(?,?,1,CURRENT_TIMESTAMP)",
                (platform_id, str(platform_name)),
            )

        for row in rows:
            ensure_platform(row.get("platform_id"), row.get("platform_name"))
        for platform_ids in failed_map.values():
            for platform_id in platform_ids:
                ensure_platform(platform_id)

        for crawl_time in crawl_times:
            total = sum(1 for row in rows if row.get("first_crawl_time", default_slot) == crawl_time)
            cur = conn.execute(
                "INSERT INTO crawl_records(crawl_time, total_items, created_at) VALUES(?,?,CURRENT_TIMESTAMP)",
                (crawl_time, total),
            )
            record_id = cur.lastrowid
            platform_ids = set()
            for row in rows:
                if row.get("first_crawl_time", default_slot) == crawl_time and row.get("platform_id"):
                    platform_ids.add(str(row["platform_id"]))
            platform_ids.update(str(item) for item in failed_map.get(crawl_time, []))
            for platform_id in sorted(platform_ids):
                status = "failed" if platform_id in failed_map.get(crawl_time, []) else "success"
                conn.execute(
                    "INSERT OR IGNORE INTO crawl_source_status(crawl_record_id, platform_id, status) VALUES(?,?,?)",
                    (record_id, platform_id, status),
                )

        for row in rows:
            platform_id = str(row.get("platform_id") or "unknown")
            ensure_platform(platform_id, row.get("platform_name"))
            first = row.get("first_crawl_time") or default_slot
            last = row.get("last_crawl_time") or first
            try:
                rank = int(row.get("rank", 1))
            except (TypeError, ValueError):
                rank = 1
            conn.execute(
                "INSERT INTO news_items(title, platform_id, rank, url, mobile_url, first_crawl_time, "
                "last_crawl_time, crawl_count, created_at, updated_at) "
                "VALUES(?,?,?,?,?,?,?,?,CURRENT_TIMESTAMP,CURRENT_TIMESTAMP)",
                (
                    str(row.get("title") or ""),
                    platform_id,
                    rank,
                    str(row.get("url") or ""),
                    str(row.get("mobile_url") or ""),
                    first,
                    last,
                    int(row.get("crawl_count", 1)),
                ),
            )
        conn.commit()
    finally:
        conn.close()
    return Path(path)


class TrendRadarToMuseInboxTests(unittest.TestCase):
    def test_missing_rules_use_local_filters_without_logging_input(self):
        with (
            patch.object(tr, "_pack_module", side_effect=ImportError("private\ncredential")),
            contextlib.redirect_stderr(io.StringIO()) as log,
        ):
            self.assertTrue(tr.is_sensitive_title("私人账单 private"))
            self.assertTrue(tr._url_contains_secret("https://example.invalid/access_token"))
        self.assertEqual(log.getvalue().splitlines(), [
            "sensitive title rules: ImportError", "secret URL rules: ImportError",
        ])

    def test_invalid_pattern_logs_type_and_uses_literal_fallback(self):
        with contextlib.redirect_stderr(io.StringIO()) as log:
            self.assertTrue(tr._patterns_match(["[private"], "prefix [private"))
        self.assertEqual(log.getvalue(), f"sensitive pattern compile: {re.error.__name__}\n")

    def test_outbound_scan_error_drops_row_without_logging_value(self):
        with (
            patch("guards.outbound_guard.scan_outbound_payload", side_effect=ValueError("private\ncredential")),
            contextlib.redirect_stderr(io.StringIO()) as log,
        ):
            result = tr._prepare_row({"title": "private", "platform_id": "test"})
        self.assertEqual(result, (None, "sensitive"))
        self.assertEqual(log.getvalue(), "dropped_sensitive field=title rule=scan_error error=ValueError\n")

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)

    def db_path(self, name="2025-01-02.db"):
        return self.root / name

    def test_load_increment_only_latest_slot(self):
        path = self.db_path()
        rows = [
            {"title": "旧闻A", "platform_id": "thepaper", "rank": 1, "url": "https://example.thepaper.cn/1", "first_crawl_time": "09-00"},
            {"title": "新增B", "platform_id": "thepaper", "rank": 1, "url": "https://example.thepaper.cn/2", "first_crawl_time": "12-00"},
        ]
        make_db(path, rows, ["09-00", "12-00"])
        conn = sqlite3.connect(str(path))
        data = tr.load_increment(conn, None)
        conn.close()
        self.assertEqual(data["slot"], "12-00")
        self.assertEqual(len(data["rows"]), 1)
        self.assertEqual(data["rows"][0]["title"], "新增B")

    def test_load_increment_specified_slot(self):
        path = self.db_path()
        rows = [
            {"title": "旧闻A", "platform_id": "thepaper", "rank": 1, "url": "https://example.thepaper.cn/1", "first_crawl_time": "09-00"},
            {"title": "新增B", "platform_id": "thepaper", "rank": 1, "url": "https://example.thepaper.cn/2", "first_crawl_time": "12-00"},
        ]
        make_db(path, rows, ["09-00", "12-00"])
        conn = sqlite3.connect(str(path))
        data = tr.load_increment(conn, "09-00")
        conn.close()
        self.assertEqual(data["slot"], "09-00")
        self.assertEqual(len(data["rows"]), 1)
        self.assertEqual(data["rows"][0]["title"], "旧闻A")

    def test_main_no_increment(self):
        path = self.db_path()
        make_db(path, [], [])
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = tr.main(["--db", str(path), "--dry-run"])
        self.assertEqual(rc, 0)
        self.assertIn("no_increment", buf.getvalue())

    def test_main_bad_db_name(self):
        path = self.root / "bad.db"
        path.write_text("x")
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            rc = tr.main(["--db", str(path), "--dry-run"])
        self.assertEqual(rc, 1)
        self.assertIn("bad_db_name", err.getvalue())

    def test_normalize_url_removes_tracking(self):
        url = tr.normalize_url(
            "thepaper",
            "https://example.thepaper.cn/detail?utm_source=a&spm=b&from=c&id=9",
            "",
        )
        self.assertIsNotNone(url)
        self.assertNotIn("utm_source", url)
        self.assertNotIn("spm", url)
        self.assertNotIn("from=", url)
        self.assertIn("id=9", url)

    def test_normalize_url_removes_fragment(self):
        url = tr.normalize_url("thepaper", "https://example.thepaper.cn/detail?id=1#section", "")
        self.assertIsNotNone(url)
        self.assertNotIn("#", url)

    def test_normalize_url_rejects_http(self):
        url = tr.normalize_url("thepaper", "http://example.thepaper.cn/detail", "")
        self.assertIsNone(url)

    def test_normalize_url_rejects_non_whitelist(self):
        url = tr.normalize_url("thepaper", "https://example.com/detail", "")
        self.assertIsNone(url)

    def test_normalize_url_rejects_userinfo(self):
        url = tr.normalize_url("thepaper", "https://user:pass@example.thepaper.cn/detail", "")
        self.assertIsNone(url)

    def test_normalize_url_mobile_fallback(self):
        url = tr.normalize_url("thepaper", "", "https://example.thepaper.cn/mobile?id=2")
        self.assertIsNotNone(url)
        self.assertIn("/mobile", url)

    def test_normalize_url_removes_credentials(self):
        url = tr.normalize_url(
            "thepaper",
            "https://example.thepaper.cn/x?key=1&token=2&secret=3&password=4&auth=5&sig=6&signature=7&access_token=8&id=9",
            "",
        )
        self.assertIsNotNone(url)
        self.assertIn("id=9", url)
        for bad in ("key=", "token=", "secret=", "password=", "auth=", "sig=", "signature=", "access_token="):
            self.assertNotIn(bad, url)

    def test_same_url_dedupe(self):
        rows = [
            {"title": "事件A", "platform_id": "baidu", "rank": 1, "url": "https://example.baidu.com/s?wd=1&utm_source=x"},
            {"title": "事件B", "platform_id": "tieba", "rank": 2, "url": "https://example.baidu.com/s?wd=1"},
        ]
        events = tr.build_events(rows)
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0]["platforms"], ["baidu", "tieba"])

    def test_similar_titles_merge_multi_platform(self):
        rows = [
            {"title": "央行宣布降准零点五个百分点", "platform_id": "thepaper", "rank": 2, "url": "https://example.thepaper.cn/1"},
            {"title": "央行宣布降准零点五个百分点，释放资金", "platform_id": "baidu", "rank": 3, "url": "https://example.baidu.com/s?wd=2"},
        ]
        payload, raw, stats = tr.build_payload("2025-01-02", "12-00", rows, [], 60, 16)
        self.assertEqual(stats["events"], 1)
        self.assertIn("[多平台×2]", payload["result_text"])

    def test_policy_priority_sorting(self):
        rows = [
            {"title": "苹果发布新产品", "platform_id": "toutiao", "rank": 1, "url": "https://example.toutiao.com/a"},
            {"title": "证监会发布新规", "platform_id": "zhihu", "rank": 2, "url": "https://example.zhihu.com/q/1"},
        ]
        payload, raw, stats = tr.build_payload("2025-01-02", "12-00", rows, [], 60, 16)
        lines = payload["result_text"].splitlines()
        policy_idx = next(i for i, line in enumerate(lines) if "证监会" in line)
        normal_idx = next(i for i, line in enumerate(lines) if "苹果" in line)
        self.assertLess(policy_idx, normal_idx)

    def test_sensitive_title_dropped_and_counted(self):
        fake_key = "sk-" + "a" * 20
        rows = [
            {"title": "正常新闻", "platform_id": "thepaper", "rank": 1, "url": "https://example.thepaper.cn/ok"},
            {"title": "内部流出 身份证 " + fake_key, "platform_id": "thepaper", "rank": 2, "url": "https://example.thepaper.cn/bad"},
        ]
        payload, raw, stats = tr.build_payload("2025-01-02", "12-00", rows, [], 60, 16)
        self.assertEqual(stats["dropped_sensitive"], 1)
        self.assertNotIn("身份证", payload["result_text"])
        self.assertNotIn(fake_key, payload["result_text"])

    def test_public_toutiao_trending_url_is_not_dropped(self):
        luhn_19 = "1800000000000000002"
        rows = [
            {"title": "正常澎湃新闻", "platform_id": "thepaper", "rank": 1, "url": "https://example.thepaper.cn/ok"},
            {
                "title": "头条热榜公开事件",
                "platform_id": "toutiao",
                "rank": 2,
                "url": f"https://www.toutiao.com/trending/{luhn_19}/",
            },
        ]
        payload, raw, stats = tr.build_payload("2025-01-02", "12-00", rows, [], 60, 16)
        self.assertEqual(stats["dropped_sensitive"], 0)
        self.assertIn("头条热榜公开事件", payload["result_text"])
        self.assertTrue(any(luhn_19 in src.get("url", "") for src in payload["sources"]))

    def test_public_zhihu_question_url_is_not_dropped(self):
        luhn_19 = "1900000000000000000"
        rows = [
            {
                "title": "知乎公开问题",
                "platform_id": "zhihu",
                "rank": 1,
                "url": f"https://www.zhihu.com/question/{luhn_19}",
            },
        ]
        payload, raw, stats = tr.build_payload("2025-01-02", "12-00", rows, [], 60, 16)
        self.assertEqual(stats["dropped_sensitive"], 0)
        self.assertIn("知乎公开问题", payload["result_text"])
        self.assertTrue(any(luhn_19 in src.get("url", "") for src in payload["sources"]))

    def test_title_with_test_card_is_dropped_without_failing_batch(self):
        card = "4111 1111 1111 1111"
        rows = [
            {"title": "正常新闻", "platform_id": "thepaper", "rank": 1, "url": "https://example.thepaper.cn/ok"},
            {
                "title": f"含测试卡号 {card}",
                "platform_id": "toutiao",
                "rank": 2,
                "url": "https://www.toutiao.com/trending/ok",
            },
        ]
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            payload, raw, stats = tr.build_payload("2025-01-02", "12-00", rows, [], 60, 16)
        self.assertEqual(stats["dropped_sensitive"], 1)
        self.assertIn("正常新闻", payload["result_text"])
        self.assertNotIn("含测试卡号", payload["result_text"])
        self.assertNotIn(card, payload["result_text"])
        self.assertNotIn(card, raw.decode("utf-8"))
        warning = err.getvalue()
        self.assertIn("dropped_sensitive", warning)
        self.assertIn("bank_card", warning)
        self.assertIn("field=title", warning)
        self.assertIn("platform=toutiao", warning)
        self.assertNotIn(card, warning)
        self.assertNotIn("含测试卡号", warning)

    def test_clean_title_html_chars(self):
        cleaned = tr.clean_title("<img src=x>`code`")
        self.assertNotIn("<", cleaned)
        self.assertNotIn(">", cleaned)
        self.assertNotIn("`", cleaned)

    def test_clean_title_truncate(self):
        cleaned = tr.clean_title("字" * 100)
        self.assertEqual(len(cleaned), 80)

    def test_failed_platform_line(self):
        rows = [
            {"title": "正常新闻", "platform_id": "thepaper", "rank": 1, "url": "https://example.thepaper.cn/ok"},
        ]
        payload, raw, stats = tr.build_payload("2025-01-02", "12-00", rows, ["Weibo", "Baidu"], 60, 16)
        self.assertIn("失败平台：Baidu、Weibo", payload["result_text"])

    def test_fixture_payload_passes_pack_schema(self):
        self.assertTrue(FIXTURE_PATH.exists())
        data = json.loads(FIXTURE_PATH.read_text(encoding="utf-8"))
        path = self.db_path(data["day"] + ".db")
        make_db(path, data["rows"], data["crawl_times"], data.get("failed", {}))

        conn = sqlite3.connect(str(path))
        inc = tr.load_increment(conn, None)
        conn.close()
        self.assertTrue(inc["rows"])

        payload, raw, stats = tr.build_payload(
            inc.get("day") or data["day"],
            inc.get("slot"),
            inc["rows"],
            inc.get("failed", []),
            60,
            16,
        )
        obj = json.loads(raw.decode("utf-8"))
        self.assertEqual(obj["schema"], "muse_inbox_v1")
        self.assertEqual(obj["task_id"], stats["task_id"])

        pack = tr._pack_module()
        pack.pack_muse_handoff(obj["task_id"], obj["result_text"], obj.get("sources"), obj.get("version", "1"))

    def test_main_write_and_skip_duplicate(self):
        path = self.db_path()
        rows = [
            {"title": "测试新闻", "platform_id": "thepaper", "rank": 1, "url": "https://example.thepaper.cn/1", "first_crawl_time": "12-00"},
        ]
        make_db(path, rows, ["12-00"])
        out_dir = self.root / "out"

        rc = tr.main(["--db", str(path), "--out-dir", str(out_dir)])
        self.assertEqual(rc, 0)
        handoff_dir = out_dir / "handoff"
        self.assertTrue(handoff_dir.exists())
        files = list(handoff_dir.glob("*.json"))
        self.assertEqual(len(files), 1)

        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc2 = tr.main(["--db", str(path), "--out-dir", str(out_dir)])
        self.assertEqual(rc2, 0)
        self.assertIn("skip_duplicate", buf.getvalue())

    def test_main_dry_run_no_write(self):
        path = self.db_path()
        rows = [
            {"title": "测试新闻", "platform_id": "thepaper", "rank": 1, "url": "https://example.thepaper.cn/1", "first_crawl_time": "12-00"},
        ]
        make_db(path, rows, ["12-00"])
        rc = tr.main(["--db", str(path), "--dry-run"])
        self.assertEqual(rc, 0)
        self.assertFalse((self.root / "handoff").exists())
        self.assertFalse((self.root / "out" / "handoff").exists())

    def test_main_rejects_outputs_dir(self):
        path = self.db_path()
        rows = [
            {"title": "测试新闻", "platform_id": "thepaper", "rank": 1, "url": "https://example.thepaper.cn/1", "first_crawl_time": "12-00"},
        ]
        make_db(path, rows, ["12-00"])
        out_dir = self.root / "outputs"
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            rc = tr.main(["--db", str(path), "--out-dir", str(out_dir)])
        self.assertEqual(rc, 1)
        self.assertFalse((out_dir / "handoff").exists())

    def test_task_id_format(self):
        rows = [
            {"title": "测试新闻", "platform_id": "thepaper", "rank": 1, "url": "https://example.thepaper.cn/1"},
        ]
        payload, raw, stats = tr.build_payload("2025-01-02", "12-00", rows, [], 60, 16)
        self.assertRegex(stats["task_id"], r"^tr-\d{8}-\d{4}-[0-9a-f]{8}$")
        self.assertEqual(payload["task_id"], stats["task_id"])

    def test_result_text_48k_truncation(self):
        fake_events = []
        for i in range(900):
            fake_events.append(
                {
                    "title": f"事件{i}" + "x" * 70,
                    "url": None,
                    "rank": i,
                    "platforms": ["P"],
                    "policy": False,
                }
            )
        text, kept = tr.render_result_text("2025-01-02", "12-00", len(fake_events), 0, [], fake_events)
        self.assertLessEqual(len(text.encode("utf-8")), tr.RESULT_BYTE_LIMIT)
        self.assertLess(len(kept), len(fake_events))


if __name__ == "__main__":
    unittest.main()
