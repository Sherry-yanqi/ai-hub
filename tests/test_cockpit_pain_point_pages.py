import io
import json
import re
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import urlencode, urlsplit

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "scripts"
for path in (str(SCRIPTS), str(ROOT)):
    if path not in sys.path:
        sys.path.insert(0, path)

try:
    import dashboard_api
except ImportError:
    import scripts.dashboard_api as dashboard_api

DashboardData = dashboard_api.DashboardData
Handler = dashboard_api.Handler

SENSITIVE_TITLE = 'Traceback (most recent call last): File "/home/person/app.py", line 1, in <module>'


def invoke_dashboard_api(dashboard, source):
    handler = Handler.__new__(Handler)
    handler.server = SimpleNamespace(dashboard=dashboard)
    handler.path = "/api/dashboard?" + urlencode({"source": source})
    handler.requestline = f"GET {handler.path} HTTP/1.1"
    handler.request_version = "HTTP/1.1"
    handler.protocol_version = "HTTP/1.1"
    handler.wfile = io.BytesIO()
    handler.do_GET()

    raw = handler.wfile.getvalue()
    head, _, body = raw.partition(b"\r\n\r\n")
    status_line = head.split(b"\r\n", 1)[0].decode("latin-1")
    status = int(status_line.split()[1])
    payload = {}
    if body:
        payload = json.loads(body.decode("utf-8"))
    return status, payload


def strip_tags(fragment):
    return re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", fragment)).strip()


def nav_button_text(html, tab):
    pattern = r'<(?:button|a)[^>]*data-tab="' + tab + r'"[^>]*>(.*?)</(?:button|a)>'
    match = re.search(pattern, html, re.S)
    return strip_tags(match.group(1)) if match else None


def main_section_ids(html):
    match = re.search(r"<main[^>]*>(.*?)</main>", html, re.S)
    if not match:
        return []
    return re.findall(r'<section[^>]*id="([^"]+)"', match.group(1))


def section_content(html, section_id):
    pattern = (
        r'<section[^>]*id="' + section_id + r'"[^>]*>'
        r"(.*?)(?=<section[^>]*id=\"|</main>|$)"
    )
    match = re.search(pattern, html, re.S)
    return match.group(1) if match else ""


def id_snippet(html, element_id, limit=20000):
    marker = f'id="{element_id}"'
    index = html.find(marker)
    if index < 0:
        return ""
    return html[index:index + limit]


class FakeReviewQueue:
    def __init__(self, records=None):
        self.records = list(records or [])

    def list_items(self, root):
        items = []
        for index, record in enumerate(self.records):
            items.append((Path("fake"), Path("fake") / f"item-{index}.json", dict(record)))
        return items

    def pending_records(self, records):
        pending = []
        for entry in records:
            record = entry[2] if isinstance(entry, (tuple, list)) and len(entry) == 3 else entry
            if not isinstance(record, dict):
                continue
            status = record.get("status")
            if status is not None and (not isinstance(status, str) or status.strip().lower() != "pending"):
                continue
            if record.get("decided_at") or record.get("approved_at") or record.get("rejected_at"):
                continue
            pending.append(dict(record))
        return pending

    def normalize_url(self, url):
        if not isinstance(url, str):
            return None
        text = url.strip()
        if not text:
            return None
        parts = urlsplit(text)
        if parts.username or parts.password or "@" in parts.netloc:
            return None
        return text

    def health_summary(self, root, now):
        return {
            "schema": "review_health_v1",
            "pending_count": len(self.records),
            "max_dwell_hours": None,
            "alert_over_12h": False,
            "digested_24h": 0,
            "timeout_rejected_24h": 0,
        }


class FrontendPainPointContractTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.html_path = ROOT / "dashboard-legacy.html"
        cls.html = cls.html_path.read_text(encoding="utf-8")
        cls.api_source = (ROOT / "scripts" / "dashboard_api.py").read_text(encoding="utf-8")

    def test_main_navigation_five_chinese_buttons_in_order(self):
        expected = [
            ("arch", "当前架构"),
            ("gaps", "目标与缺口"),
            ("steps", "推进步骤"),
            ("progress", "具体进展"),
            ("review", "本次待审"),
        ]
        positions = []
        for tab, label in expected:
            self.assertIn(f'data-tab="{tab}"', self.html)
            positions.append(self.html.index(f'data-tab="{tab}"'))
            text = nav_button_text(self.html, tab)
            self.assertIsNotNone(text, f"missing nav button for {tab}")
            self.assertIn(label, text)
        self.assertEqual(positions, sorted(positions))

    def test_default_page_is_gaps_not_cockpit(self):
        self.assertIn("showPage('gaps')", self.html)
        calls = re.findall(r"showPage\('([^']+)'\)", self.html)
        self.assertTrue(calls)
        self.assertEqual(calls[-1], "gaps")
        self.assertNotEqual(calls[-1], "cockpit")

    def test_arch_tab_and_historical_disclaimer(self):
        self.assertIn('data-tab="arch"', self.html)
        self.assertIn("可能落后，不是当前架构", self.html)

    def test_sources_include_required_readonly_projections(self):
        self.assertIn("const SOURCES = {", self.html)
        start = self.html.index("const SOURCES = {")
        end = self.html.find("};", start)
        self.assertGreater(end, start)
        block = self.html[start:end + 2]

        for key in ("review_queue_health", "inbox_pending_summary", "review_queue_preview"):
            self.assertIn(key, block)
        self.assertNotIn("my_architecture", block)

    def test_missing_report_filter_exists(self):
        has_filter = (
            'data-sfilter="missing"' in self.html
            or 'data-sfilter="missing-report"' in self.html
            or re.search(r'<button[^>]*data-sfilter[^>]*>[^<]*缺研报', self.html, re.S)
            or re.search(r"<button[^>]*>[^<]*缺研报", self.html, re.S)
        )
        self.assertTrue(has_filter)

    def test_missing_report_marker_text_present(self):
        self.assertIn("缺研报", self.html)
        self.assertGreaterEqual(self.html.count("缺研报"), 1)

    def test_review_page_has_stable_ids_and_empty_copy(self):
        for element_id in ("review", "review-health", "review-gaps"):
            self.assertIn(f'id="{element_id}"', self.html)
        self.assertTrue("本轮无待审" in self.html or "本轮无缺研报" in self.html)

    def test_safe_status_clickable_and_no_preview_leaks(self):
        safe = id_snippet(self.html, "safe-status", 20000)
        self.assertTrue(safe)
        self.assertTrue('data-jump="review"' in safe or 'data-jump="gaps"' in safe)
        for bad in (".body", "${item.title}", "{{item.title}}", "item.body"):
            self.assertNotIn(bad, safe)

    def test_no_new_write_endpoints(self):
        for text in ("/api/review/approve", 'data-act="approve"', 'data-act="reject"'):
            self.assertNotIn(text, self.html)
        self.assertNotIn("/api/review/approve", self.api_source)

    def test_refresh_logic_before_show_page(self):
        exact = "if (!silent) results.push(await loadQuotaSnapshot())"
        self.assertIn(exact, self.html)
        self.assertIn("function showPage", self.html)
        self.assertLess(self.html.index(exact), self.html.index("function showPage"))
        self.assertIn("Object.keys(SOURCES).map(loadSource)", self.html)

    def test_render_intel_before_update_log(self):
        self.assertIn("function renderIntel", self.html)
        self.assertIn("function renderUpdateLog", self.html)
        self.assertLess(self.html.index("function renderIntel"), self.html.index("function renderUpdateLog"))

    def test_main_sections_are_five_pain_point_pages(self):
        ids = main_section_ids(self.html)
        self.assertEqual(len(ids), 5)
        self.assertEqual(set(ids), {"arch", "gaps", "steps", "progress", "review"})

    def test_domain_content_placements(self):
        arch = section_content(self.html, "arch")
        self.assertIn("ops-services-tbody", arch)

        progress = section_content(self.html, "progress")
        for word in ("工作账本", "PR", "CI", "产物新鲜度", "功能更新记录"):
            self.assertIn(word, progress)

        steps = section_content(self.html, "steps")
        self.assertTrue("roadmap" in steps.lower() or "路线图" in steps)

        gaps = section_content(self.html, "gaps")
        for word in ("投研图", "板块", "额度"):
            self.assertIn(word, gaps)


# 缺研报/待抓取规则：若前端尚未实现同名函数，本 Python 复述必须先存在；
# 前端后续实现必须与以下规则完全一致。
def is_missing_report(sector):
    date = sector.get("last_report_date")
    evidence = sector.get("evidence_chain")
    return (not date) or (not isinstance(evidence, list) or not evidence)


def is_pending_fetch(sector_name, preview_items):
    if not sector_name or not isinstance(preview_items, list):
        return False
    return any(
        sector_name in str(item.get("title", ""))
        for item in preview_items
        if isinstance(item, dict)
    )


class MissingReportRuleTests(unittest.TestCase):
    def test_missing_report_rules(self):
        self.assertTrue(is_missing_report({}))
        self.assertTrue(is_missing_report({"last_report_date": "", "evidence_chain": ["x"]}))
        self.assertTrue(is_missing_report({"last_report_date": "2026-01-01", "evidence_chain": []}))
        self.assertFalse(is_missing_report({"last_report_date": "2026-01-01", "evidence_chain": ["x"]}))

    def test_pending_fetch_requires_item_evidence(self):
        self.assertTrue(is_pending_fetch("机器人", [{"title": "机器人行业研报预览"}]))
        self.assertFalse(is_pending_fetch("机器人", [{"title": "其他行业"}]))
        self.assertFalse(is_pending_fetch("机器人", []))

    def test_dashboard_has_baseline_placeholders_not_hardcoded_numbers(self):
        html = (ROOT / "dashboard-legacy.html").read_text(encoding="utf-8")
        self.assertTrue("待建基线" in html or "缺测" in html)
        self.assertNotRegex(html, r"11\s*个板块")


class ReviewPreviewApiTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        base = Path(self._tmp.name)
        self.root = base / "hub"
        self.vault = base / "vault"
        self.root.mkdir()
        self.vault.mkdir()
        self.dashboard = DashboardData(self.root, self.vault, SimpleNamespace(latest=lambda: {}))

    def get(self, source="review_queue_preview"):
        return invoke_dashboard_api(self.dashboard, source)

    def ensure_queue_root(self):
        root = self.vault / "inbox" / "review"
        root.mkdir(parents=True, exist_ok=True)
        return root

    def record(self, **overrides):
        base = {
            "item_id": "item-1",
            "source": "rss",
            "title": "公开研报预览",
            "url": "https://example.com/item",
            "enqueued_at": (datetime.now(timezone.utc) - timedelta(hours=1)).isoformat(timespec="seconds"),
            "status": "pending",
        }
        base.update(overrides)
        return base

    def test_visible_https_item_is_projected(self):
        queue_root = self.ensure_queue_root()
        queue = dashboard_api.load_review_queue()
        now = datetime.now(timezone.utc) - timedelta(hours=1)
        enqueue_payload = {
            "source": "rss",
            "title": "公开研报预览",
            "url": "https://example.com/visible",
            "body": "internal-body-must-not-appear",
            "external_id": "visible-1",
        }
        queue.enqueue(queue_root, enqueue_payload, now)

        status, response_payload = self.get()
        self.assertEqual(status, 200)
        data = response_payload["data"]
        self.assertEqual(set(data), {"schema", "items", "skipped_count"})
        self.assertEqual(data["schema"], "review_preview_v1")

        matches = [
            item for item in data["items"]
            if item.get("title") == enqueue_payload["title"] and item.get("url") == enqueue_payload["url"]
        ]
        self.assertTrue(matches)
        item = matches[0]
        self.assertEqual(
            set(item),
            {"item_id", "source", "title", "url", "enqueued_at", "dwell_hours", "status"},
        )
        self.assertTrue(item["item_id"])
        self.assertEqual(item["url"], "https://example.com/visible")
        self.assertEqual(item["status"], "pending")
        self.assertIsInstance(item["enqueued_at"], str)
        self.assertNotIsInstance(item["dwell_hours"], bool)
        self.assertIsInstance(item["dwell_hours"], (int, float))
        self.assertGreaterEqual(item["dwell_hours"], 0)

        body_text = json.dumps(response_payload, ensure_ascii=False)
        self.assertNotIn("internal-body-must-not-appear", body_text)

    def test_sensitive_record_is_skipped_not_failed(self):
        self.ensure_queue_root()
        bad = self.record(
            item_id="bad-1",
            title=SENSITIVE_TITLE,
            url="https://example.com/bad",
        )
        self.dashboard._review_queue_mod = FakeReviewQueue([bad])

        status, response_payload = self.get()
        self.assertEqual(status, 200)
        data = response_payload["data"]
        self.assertEqual(data["items"], [])
        self.assertGreaterEqual(data["skipped_count"], 1)

        body_text = json.dumps(response_payload, ensure_ascii=False)
        for forbidden in ("/home/person", "Traceback (most recent call last)", "/home/lixianrui", "/vault"):
            self.assertNotIn(forbidden, body_text)

    def test_non_https_or_userinfo_urls_are_skipped(self):
        self.ensure_queue_root()
        good = self.record(item_id="good", url="https://example.com/good")
        http = self.record(item_id="http", url="http://example.com/")
        userinfo = self.record(item_id="userinfo", url="https://user:pass@example.com/")
        self.dashboard._review_queue_mod = FakeReviewQueue([http, userinfo, good])

        status, response_payload = self.get()
        self.assertEqual(status, 200)
        data = response_payload["data"]
        self.assertEqual([item["item_id"] for item in data["items"]], ["good"])
        self.assertGreaterEqual(data["skipped_count"], 2)
        self.assertNotIn("user:pass", json.dumps(response_payload, ensure_ascii=False))

    def test_empty_or_missing_queue_returns_empty_and_does_not_create_inbox(self):
        status, response_payload = self.get()
        self.assertEqual(status, 200)
        data = response_payload["data"]
        self.assertEqual(data["items"], [])
        self.assertEqual(data["skipped_count"], 0)
        self.assertFalse((self.vault / "inbox").exists())

    def test_symlink_queue_root_is_not_followed(self):
        outside = Path(self._tmp.name) / "outside"
        outside.mkdir()
        secret = outside / "secret.txt"
        secret.write_text("TOPSECRET", encoding="utf-8")

        review = self.vault / "inbox" / "review"
        review.parent.mkdir(parents=True, exist_ok=True)
        try:
            review.symlink_to(outside)
        except OSError:
            self.skipTest("symlink unavailable on this platform")

        status, response_payload = self.get()
        self.assertEqual(status, 200)
        self.assertEqual(response_payload["data"]["items"], [])
        self.assertNotIn("TOPSECRET", json.dumps(response_payload))

    def test_preview_response_shape(self):
        status, response_payload = self.get()
        self.assertEqual(status, 200)
        self.assertEqual(set(response_payload), {"data"})
        self.assertEqual(set(response_payload["data"]), {"schema", "items", "skipped_count"})

    def test_guard_blocked_record_is_counted_and_api_ok(self):
        self.ensure_queue_root()
        blocked = self.record(
            item_id="guard-1",
            title=SENSITIVE_TITLE,
            url="https://example.com/guard",
        )
        self.dashboard._review_queue_mod = FakeReviewQueue([blocked])

        status, response_payload = self.get()
        self.assertEqual(status, 200)
        data = response_payload["data"]
        self.assertEqual(data["items"], [])
        self.assertGreaterEqual(data["skipped_count"], 1)

        body_text = json.dumps(response_payload, ensure_ascii=False)
        for forbidden in ("/home/person", "Traceback (most recent call last)", "/home/lixianrui", "/vault"):
            self.assertNotIn(forbidden, body_text)

    def test_health_contract_remains_closed(self):
        record = self.record(item_id="visible-2", title="公开研报预览")
        self.ensure_queue_root()
        self.dashboard._review_queue_mod = FakeReviewQueue([record])

        status, response_payload = self.get("review_queue_health")
        self.assertEqual(status, 200)
        data = response_payload["data"]
        self.assertEqual(
            set(data),
            {
                "schema",
                "pending_count",
                "max_dwell_hours",
                "alert_over_12h",
                "digested_24h",
                "timeout_rejected_24h",
            },
        )
        self.assertNotIn("公开研报预览", json.dumps(response_payload, ensure_ascii=False))


if __name__ == "__main__":
    unittest.main()
