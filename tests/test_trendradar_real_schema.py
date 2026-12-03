import contextlib
import hashlib
import importlib.util
import io
import json
import unicodedata
import os
import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "ops" / "scripts" / "trendradar_to_muse_inbox.py"
PACK_SCRIPT = ROOT / "ops" / "scripts" / "pack_muse_handoff.py"

REAL_DDL = """
CREATE TABLE platforms (id TEXT PRIMARY KEY, name TEXT NOT NULL, is_active INTEGER DEFAULT 1, updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP);
CREATE TABLE news_items (id INTEGER PRIMARY KEY AUTOINCREMENT, title TEXT NOT NULL, platform_id TEXT NOT NULL, rank INTEGER NOT NULL, url TEXT DEFAULT '', mobile_url TEXT DEFAULT '', first_crawl_time TEXT NOT NULL, last_crawl_time TEXT NOT NULL, crawl_count INTEGER DEFAULT 1, created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP, updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP, FOREIGN KEY (platform_id) REFERENCES platforms(id));
CREATE TABLE title_changes (id INTEGER PRIMARY KEY AUTOINCREMENT, news_item_id INTEGER NOT NULL, old_title TEXT NOT NULL, new_title TEXT NOT NULL, changed_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP, FOREIGN KEY (news_item_id) REFERENCES news_items(id));
CREATE TABLE rank_history (id INTEGER PRIMARY KEY AUTOINCREMENT, news_item_id INTEGER NOT NULL, rank INTEGER NOT NULL, crawl_time TEXT NOT NULL, created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP, FOREIGN KEY (news_item_id) REFERENCES news_items(id));
CREATE TABLE crawl_records (id INTEGER PRIMARY KEY AUTOINCREMENT, crawl_time TEXT NOT NULL UNIQUE, total_items INTEGER DEFAULT 0, created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP);
CREATE TABLE crawl_source_status (crawl_record_id INTEGER NOT NULL, platform_id TEXT NOT NULL, status TEXT NOT NULL CHECK(status IN ('success','failed')), PRIMARY KEY (crawl_record_id, platform_id), FOREIGN KEY (crawl_record_id) REFERENCES crawl_records(id), FOREIGN KEY (platform_id) REFERENCES platforms(id));
CREATE TABLE period_executions (id INTEGER PRIMARY KEY AUTOINCREMENT, execution_date TEXT NOT NULL, period_key TEXT NOT NULL, action TEXT NOT NULL, executed_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP, UNIQUE(execution_date, period_key, action));
CREATE TABLE ai_filter_tags (id INTEGER PRIMARY KEY AUTOINCREMENT, tag TEXT NOT NULL, description TEXT DEFAULT '', priority INTEGER NOT NULL DEFAULT 9999, status TEXT DEFAULT 'active', deprecated_at TEXT, version INTEGER NOT NULL, prompt_hash TEXT NOT NULL, interests_file TEXT NOT NULL DEFAULT 'ai_interests.txt', created_at TEXT NOT NULL);
CREATE UNIQUE INDEX idx_news_url_platform ON news_items(url, platform_id) WHERE url != '';
CREATE INDEX idx_news_crawl_time ON news_items(last_crawl_time);
"""

PLATFORMS = [
    ("toutiao", "今日头条"),
    ("baidu", "百度热搜"),
    ("wallstreetcn-hot", "华尔街见闻"),
    ("thepaper", "澎湃新闻"),
    ("cls-hot", "财联社热门"),
    ("ifeng", "凤凰网"),
    ("weibo", "微博"),
    ("zhihu", "知乎"),
]

_OLD_PERSIST_TITLE = "虚构旧闻：持续在榜示例事件"
_OLD_DROPPED_TITLE = "虚构旧闻：已下线示例事件"
_NEW_POLICY_TITLE_A = "虚构测试：国办发布示例政策（平台A版）"
_NEW_POLICY_TITLE_B = "虚构测试：国办发布示例政策（平台B版）"


def _load_module(path, name):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


MODULE = _load_module(SCRIPT, "trendradar_to_muse_inbox_under_test")
_PACK_MODULE = None


def _pack_module():
    global _PACK_MODULE
    if _PACK_MODULE is None:
        _PACK_MODULE = _load_module(PACK_SCRIPT, "pack_muse_handoff_under_test")
    return _PACK_MODULE


def _create_db(directory):
    db_path = Path(directory) / "2026-12-03.db"
    with sqlite3.connect(db_path) as conn:
        conn.executescript(REAL_DDL)
        conn.executemany(
            "INSERT INTO platforms (id, name, is_active) VALUES (?, ?, 1)",
            PLATFORMS,
        )

        cur = conn.cursor()
        cur.execute("INSERT INTO crawl_records (crawl_time, total_items) VALUES ('00-28', 2)")
        old_record_id = cur.lastrowid
        cur.execute("INSERT INTO crawl_records (crawl_time, total_items) VALUES ('00-30', 8)")
        new_record_id = cur.lastrowid

        old_items = [
            (_OLD_PERSIST_TITLE, "toutiao", 5, "https://www.toutiao.com/item/old-1001", "", "00-28", "00-30", 2),
            (_OLD_DROPPED_TITLE, "baidu", 6, "https://www.baidu.com/item/old-1002", "", "00-28", "00-28", 1),
        ]
        cur.executemany(
            """
            INSERT INTO news_items (
                title, platform_id, rank, url, mobile_url,
                first_crawl_time, last_crawl_time, crawl_count
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            old_items,
        )

        new_items = [
            (_NEW_POLICY_TITLE_A, "toutiao", 1, "https://www.toutiao.com/item/9001", "", "00-30", "00-30", 1),
            (_NEW_POLICY_TITLE_B, "baidu", 1, "https://www.baidu.com/item/9001", "", "00-30", "00-30", 1),
            ("虚构市场动态：示例公司发布季度数据", "wallstreetcn-hot", 2, "", "", "00-30", "00-30", 1),
            ("虚构政策解读：示例研究院发布报告", "thepaper", 3, "https://www.thepaper.cn/item/9001", "", "00-30", "00-30", 1),
            ("虚构财经快讯：示例行业会议纪要", "cls-hot", 4, "https://www.cls.cn/item/9001", "", "00-30", "00-30", 1),
            ("虚构热搜：示例话题引发讨论", "weibo", 5, "https://www.weibo.com/item/9001", "", "00-30", "00-30", 1),
            ("虚构问答：示例技术趋势讨论", "zhihu", 6, "https://www.zhihu.com/item/9001", "", "00-30", "00-30", 1),
        ]
        cur.executemany(
            """
            INSERT INTO news_items (
                title, platform_id, rank, url, mobile_url,
                first_crawl_time, last_crawl_time, crawl_count
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            new_items,
        )

        for platform_id, _name in PLATFORMS:
            conn.execute(
                "INSERT INTO crawl_source_status (crawl_record_id, platform_id, status) VALUES (?, ?, 'success')",
                (old_record_id, platform_id),
            )
            status = "failed" if platform_id == "ifeng" else "success"
            conn.execute(
                "INSERT INTO crawl_source_status (crawl_record_id, platform_id, status) VALUES (?, ?, ?)",
                (new_record_id, platform_id, status),
            )

        conn.commit()
    return db_path


def _file_hash(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def _ro_uri(path):
    uri = Path(path).as_uri()
    return uri + ("&" if "?" in uri else "?") + "mode=ro"


def _run_main(args):
    stdout = io.StringIO()
    stderr = io.StringIO()
    with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
        try:
            code = MODULE.main(args)
        except SystemExit as exc:
            code = exc.code
    return (0 if code is None else code), stdout.getvalue(), stderr.getvalue()


def _parse_json(text):
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        start = text.find("{")
        end = text.rfind("}")
        if start != -1 and end != -1:
            return json.loads(text[start:end + 1])
        raise


def _extract_schema(payload):
    if isinstance(payload, dict):
        for key in ("schema", "schema_name", "schema_version", "@schema"):
            if key in payload:
                return payload[key]

    queue = [payload]
    while queue:
        current = queue.pop()
        if isinstance(current, dict):
            for key, value in current.items():
                if key in ("schema", "schema_name", "schema_version", "@schema"):
                    return value
                if isinstance(value, (dict, list)):
                    queue.append(value)
        elif isinstance(current, list):
            queue.extend(current)
    return None


def _extract_result_text(payload):
    queue = [payload]
    keys = ("result_text", "resultText", "text", "summary", "markdown")

    while queue:
        current = queue.pop()
        if isinstance(current, dict):
            for key in keys:
                value = current.get(key)
                if isinstance(value, str) and value.strip():
                    return value
            for value in current.values():
                if isinstance(value, (dict, list)):
                    queue.append(value)
        elif isinstance(current, list):
            queue.extend(current)
    return ""


def _validate_with_pack(out_dir, workdir):
    """Re-validate every written handoff file through the repository packer."""
    pack = _pack_module()
    json_files = sorted(Path(out_dir).rglob("*.json"))
    if not json_files:
        raise AssertionError("no handoff json written")
    for path in json_files:
        data = json.loads(path.read_text(encoding="utf-8"))
        payload, _raw = pack.pack_muse_handoff(
            data["task_id"], data["result_text"], data.get("sources"), data["version"]
        )
        if payload != data:
            raise AssertionError("repacked payload differs from written handoff")


class TrendRadarRealSchemaTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.db = _create_db(self.tmp)

    def tearDown(self):
        self._tmp.cleanup()

    def test_dry_run_increment_only_and_output(self):
        before_files = sorted(p.name for p in self.tmp.iterdir())
        before_hash = _file_hash(self.db)

        with closing(sqlite3.connect(_ro_uri(self.db), uri=True)) as conn:
            before_count = conn.execute("SELECT COUNT(*) FROM news_items").fetchone()[0]
        self.assertGreater(before_count, 0)

        code, out, err = _run_main(["--db", str(self.db), "--dry-run"])
        self.assertEqual(code, 0)

        after_files = sorted(p.name for p in self.tmp.iterdir())
        self.assertEqual(before_files, after_files)
        self.assertEqual(before_hash, _file_hash(self.db))

        payload = _parse_json(out)
        schema = _extract_schema(payload)
        self.assertEqual(schema, "muse_inbox_v1")

        raw_payload = json.dumps(payload, ensure_ascii=False)
        self.assertNotIn(_OLD_PERSIST_TITLE, raw_payload)
        self.assertNotIn(_OLD_DROPPED_TITLE, raw_payload)
        self.assertIn(unicodedata.normalize("NFKC", _NEW_POLICY_TITLE_A), raw_payload)
        self.assertTrue(payload.get("sources"), "expected whitelisted-domain sources")

        result_text = _extract_result_text(payload)
        self.assertTrue(result_text.strip(), "payload 中缺少 result_text 文本")
        first_line = result_text.strip().splitlines()[0]
        self.assertIn("00:30", first_line)
        self.assertIn("[政策]", result_text)
        self.assertIn("失败平台", result_text)

        self.assertIn("dry_run task_id=", err)

    def test_out_dir_handoff_pack_validation_and_read_only_db(self):
        out_dir = self.tmp / "out"
        before_hash = _file_hash(self.db)

        with closing(sqlite3.connect(_ro_uri(self.db), uri=True)) as conn:
            before_count = conn.execute("SELECT COUNT(*) FROM news_items").fetchone()[0]
        self.assertGreater(before_count, 0)

        code, _out, _err = _run_main(["--db", str(self.db), "--out-dir", str(out_dir)])
        self.assertEqual(code, 0)

        self.assertTrue(out_dir.exists())
        self.assertTrue(any(path.is_file() for path in out_dir.rglob("*")))

        _validate_with_pack(out_dir, self.tmp)

        self.assertEqual(before_hash, _file_hash(self.db))
        with closing(sqlite3.connect(_ro_uri(self.db), uri=True)) as conn:
            after_count = conn.execute("SELECT COUNT(*) FROM news_items").fetchone()[0]
        self.assertEqual(before_count, after_count)


if __name__ == "__main__":
    unittest.main()
