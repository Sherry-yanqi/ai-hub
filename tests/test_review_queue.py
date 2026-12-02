"""Review queue: capacity, timeout rejection, cross-source dedup, and the retry spool."""

import ast
from contextlib import redirect_stderr, redirect_stdout
import fcntl
import importlib.util
import io
import json
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path
import shutil
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch
from urllib.parse import urlencode

from scripts import dashboard_api

ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location("review_queue_lib", ROOT / "ops/scripts/review_queue.py")
review = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(review)

BASE = datetime(2026, 12, 1, 0, 0, tzinfo=timezone.utc)
SECRET_TITLE = "SECRET_TITLE_SENTINEL"
SECRET_BODY = "SECRET_BODY_SENTINEL"


def moment(hours=0, seconds=0):
    return BASE + timedelta(hours=hours, seconds=seconds)


class ReviewQueueTestCase(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.root = self.tmp / "inbox" / "review"
        self.outputs = self.tmp / "outputs"
        self.outputs.mkdir()
        self.cards = self.outputs / "sector_cards.json"
        self.cards.write_text("PROD_SENTINEL", encoding="utf-8")
        self.card_bytes = self.cards.read_bytes()
        self.card_mtime = self.cards.stat().st_mtime_ns

    def item(self, number, source="muse", **extra):
        payload = {
            "source": source,
            "title": f"条目 {number}",
            "url": f"https://example.com/items/{number}",
        }
        payload.update(extra)
        return payload

    def files(self, folder):
        directory = self.root / folder
        if not directory.is_dir():
            return []
        return sorted(path for path in directory.iterdir() if path.is_file() and not path.is_symlink())

    def assert_production_untouched(self):
        self.assertEqual(self.cards.read_bytes(), self.card_bytes)
        self.assertEqual(self.cards.stat().st_mtime_ns, self.card_mtime)
        self.assertFalse(self.outputs.joinpath("inbox").exists())
        released = []
        if self.root.exists():
            for path in self.root.rglob("*.json"):
                if path.is_symlink() or not path.is_file():
                    continue
                try:
                    record = json.loads(path.read_text(encoding="utf-8"))
                except json.JSONDecodeError:
                    continue
                if isinstance(record, dict) and record.get("dashboard_released") is True:
                    released.append(path.name)
        self.assertEqual(released, [])

    def tree_text(self):
        if not self.root.exists():
            return ""
        parts = []
        for path in sorted(self.root.rglob("*")):
            if path.is_symlink() or not path.is_file():
                continue
            parts.append(path.read_text(encoding="utf-8", errors="replace"))
        return "\n".join(parts)


class ContractTests(ReviewQueueTestCase):
    def test_limits_and_imports_stay_local(self):
        self.assertEqual(review.MAX_PENDING, 50)
        self.assertEqual(review.MAX_SPOOL, 50)
        self.assertEqual(review.DEFAULT_TIMEOUT_HOURS, 24)
        self.assertEqual(review.ALERT_HOURS, 12)
        self.assertEqual(review.DEFAULT_MAX_ATTEMPTS, 5)
        source = (ROOT / "ops/scripts/review_queue.py").read_text(encoding="utf-8")
        modules = set()
        for node in ast.walk(ast.parse(source)):
            if isinstance(node, ast.Import):
                modules.update(alias.name.split(".")[0] for alias in node.names)
            elif isinstance(node, ast.ImportFrom) and node.module:
                modules.add(node.module.split(".", 1)[0])
        self.assertLessEqual(modules, {
            "argparse", "contextlib", "datetime", "fcntl", "hashlib", "json", "os",
            "pathlib", "re", "sys", "threading", "unicodedata", "urllib",
        })
        self.assertNotRegex(source, r"dashboard_released['\"]?\s*[:=]\s*True")
        for snippet in ("urlopen", "dashscope", "openai", "litellm"):
            self.assertNotIn(snippet, source)

    def test_normalize_url_and_title_fingerprint(self):
        self.assertEqual(
            review.normalize_url("https://Example.com/story/?utm_source=muse&id=7#top"),
            "https://example.com/story?id=7",
        )
        self.assertEqual(
            review.normalize_url("https://example.com/story?b=1&a=2"),
            review.normalize_url("https://example.com/story/?a=2&b=1"),
        )
        self.assertEqual(review.normalize_url("https://example.com/"), "https://example.com")
        self.assertIsNone(review.normalize_url("https://user:secret@example.com/a"))
        self.assertNotEqual(
            review.normalize_url("https://www.example.com/a"),
            review.normalize_url("https://example.com/a"),
        )
        self.assertEqual(
            review.fingerprint_title("OpenAI 发布：新模型"),
            review.fingerprint_title("openai 发布 新模型"),
        )
        self.assertNotEqual(
            review.fingerprint_title("OpenAI 发布新模型"),
            review.fingerprint_title("openai 发布 新模型"),
        )


class CapacityTests(ReviewQueueTestCase):
    def test_fiftieth_is_kept_and_the_next_is_rejected(self):
        now = moment(1)
        accepted = []
        for number in range(50):
            result = review.enqueue(self.root, self.item(number), now)
            self.assertEqual(result["status"], "accepted", result)
            self.assertIs(result["dashboard_released"], False)
            accepted.append(result["item_id"])
        names = {path.name for path in self.files("pending")}
        blocked = review.submit(self.root, self.item(50, title="不应入库的新条目"), now)
        self.assertEqual(blocked["status"], "rejected")
        self.assertEqual(blocked["reason"], "capacity_exceeded")
        self.assertIs(blocked["dashboard_released"], False)
        self.assertEqual({path.name for path in self.files("pending")}, names)
        self.assertEqual(len(names), 50)
        self.assertNotIn(f"{blocked['item_id']}.json", names)
        self.assertEqual(self.files("approved"), [])
        self.assertEqual(self.files("rejected"), [])
        self.assertEqual(self.files("spool"), [])
        self.assertNotIn("不应入库的新条目", self.tree_text())
        self.assertEqual((self.root / "pending").stat().st_mode & 0o777, 0o700)
        self.assertEqual(self.files("pending")[0].stat().st_mode & 0o777, 0o600)
        self.assert_production_untouched()

    def test_existing_overflow_archives_the_oldest_without_publishing(self):
        now = moment(10)
        for number in range(50):
            self.assertEqual(review.enqueue(self.root, self.item(number), now)["status"], "accepted")
        planted, reason = review.prepare_item(self.item(99, title="最旧超限项"), moment(0))
        self.assertEqual(reason, "")
        planted["dashboard_released"] = True
        review.write_item(self.root, "pending", planted)
        self.assertEqual(len(self.files("pending")), 51)
        blocked = review.enqueue(self.root, self.item(100, title="后来的新条目"), moment(11))
        self.assertEqual(blocked["reason"], "capacity_exceeded")
        self.assertEqual(len(self.files("pending")), 50)
        self.assertFalse((self.root / "pending" / f"{planted['item_id']}.json").exists())
        archived = json.loads((self.root / "rejected" / f"{planted['item_id']}.json").read_text(encoding="utf-8"))
        self.assertEqual(archived["decision_reason"], "capacity_archived")
        self.assertEqual(archived["status"], "rejected")
        self.assertIs(archived["dashboard_released"], False)
        self.assertNotIn("后来的新条目", self.tree_text())
        self.assertEqual(self.files("approved"), [])
        self.assert_production_untouched()


class TimeoutTests(ReviewQueueTestCase):
    def test_timeout_rejects_without_entering_approved_or_production(self):
        start = moment(0)
        deadline = moment(24)
        overdue = moment(24, 1)
        older = review.enqueue(self.root, self.item(1, title=SECRET_TITLE), start)
        border = review.enqueue(self.root, self.item(2), deadline)
        held = review.expire_overdue(self.root, deadline)
        self.assertEqual(held["expired_count"], 0)
        self.assertEqual(held["dashboard_released"], False)
        self.assertEqual(len(self.files("pending")), 2)

        expired = review.expire_overdue(self.root, overdue)
        self.assertEqual(expired["expired_count"], 1)
        self.assertEqual(expired["item_ids"], [older["item_id"]])
        self.assertIs(expired["dashboard_released"], False)
        self.assertEqual([path.name for path in self.files("pending")], [f"{border['item_id']}.json"])
        self.assertEqual(self.files("approved"), [])
        record = json.loads((self.root / "rejected" / f"{older['item_id']}.json").read_text(encoding="utf-8"))
        self.assertEqual(record["decision_reason"], "timeout_rejected")
        self.assertEqual(record["status"], "rejected")
        self.assertIs(record["dashboard_released"], False)
        self.assertNotIn("reviewer", record)
        again = review.approve(self.root, older["item_id"], "operator", overdue)
        self.assertEqual(again["status"], "already_decided")
        self.assertEqual(self.files("approved"), [])
        self.assert_production_untouched()

    def test_timeout_hours_can_be_shortened_and_exact_boundary_stays_pending(self):
        start = moment(0)
        item = review.enqueue(self.root, self.item(1), start)
        early = review.expire_overdue(self.root, moment(0, 30 * 60), timeout_hours=1)
        self.assertEqual(early["expired_count"], 0)
        self.assertEqual(len(self.files("pending")), 1)
        due = review.expire_overdue(self.root, moment(2), timeout_hours=1)
        self.assertEqual(due["item_ids"], [item["item_id"]])
        self.assertEqual(self.files("pending"), [])
        self.assertEqual(self.files("approved"), [])
        self.assert_production_untouched()


class DedupTests(ReviewQueueTestCase):
    def test_cross_source_url_and_title_collapse_to_the_existing_id(self):
        now = moment(1)
        first = review.enqueue(self.root, {
            "source": "muse",
            "title": "海外标题",
            "url": "https://Example.com/story/?utm_source=muse&utm_medium=rss",
            "body": SECRET_BODY,
        }, now)
        second = review.enqueue(self.root, {
            "source": "trendradar",
            "title": "国内标题",
            "url": "https://example.com/story?utm_campaign=cn#top",
        }, moment(2))
        self.assertEqual(first["status"], "accepted")
        self.assertEqual(second["status"], "duplicate")
        self.assertEqual(second["reason"], "duplicate_url")
        self.assertEqual(second["matched_item_id"], first["item_id"])
        self.assertEqual(second["item_id"], first["item_id"])
        self.assertEqual(second["matched_status"], "pending")
        self.assertIs(second["dashboard_released"], False)
        self.assertEqual(len(self.files("pending")), 1)
        stored = json.loads(self.files("pending")[0].read_text(encoding="utf-8"))
        self.assertEqual(stored["source"], "muse")
        self.assertEqual(stored["title"], "海外标题")
        self.assertNotIn("国内标题", self.tree_text())

        titled = review.enqueue(self.root, {
            "source": "muse",
            "title": "OpenAI 发布：新模型",
            "url": "https://example.com/muse-copy",
        }, now)
        retitled = review.enqueue(self.root, {
            "source": "trendradar",
            "title": "openai 发布 新模型",
            "url": "https://news.example.org/trend",
        }, moment(3))
        self.assertEqual(retitled["status"], "duplicate")
        self.assertEqual(retitled["reason"], "duplicate_title")
        self.assertEqual(retitled["matched_item_id"], titled["item_id"])

        other = review.enqueue(self.root, {
            "source": "trendradar",
            "title": "另一件事",
            "url": "https://www.example.com/story",
        }, now)
        self.assertEqual(other["status"], "accepted")
        ordered = review.enqueue(self.root, {
            "source": "muse",
            "title": "参数顺序不同",
            "url": "https://example.com/sorted?b=1&a=2",
        }, now)
        reordered = review.enqueue(self.root, {
            "source": "trendradar",
            "title": "完全不同的标题",
            "url": "https://example.com/sorted?a=2&b=1",
        }, now)
        self.assertEqual(reordered["reason"], "duplicate_url")
        self.assertEqual(reordered["matched_item_id"], ordered["item_id"])
        self.assertEqual(len(self.files("pending")), 4)

    def test_credential_url_is_rejected_and_not_stored(self):
        result = review.enqueue(self.root, {
            "source": "muse",
            "title": SECRET_TITLE,
            "url": "https://user:secret@example.com/private",
        }, moment(1))
        self.assertEqual(result["status"], "rejected")
        self.assertEqual(result["reason"], "invalid_url")
        self.assertNotIn("secret", self.tree_text())
        self.assertNotIn(SECRET_TITLE, self.tree_text())
        log = (self.root / "review.log").read_text(encoding="utf-8")
        self.assertNotIn("secret", log)
        self.assertNotIn(SECRET_TITLE, log)
        self.assertNotIn(str(self.root), log)


class DigestTests(ReviewQueueTestCase):
    def test_human_decisions_move_items_and_health_counts_only_the_window(self):
        now = moment(48)
        review.enqueue(self.root, self.item(1, title="正好十二小时"), moment(36))
        review.enqueue(self.root, self.item(2, title="十三小时"), moment(35))
        approved = review.enqueue(self.root, self.item(3, title=SECRET_TITLE, body=SECRET_BODY), moment(47))
        rejected = review.enqueue(self.root, self.item(4), moment(46))
        stale = review.enqueue(self.root, self.item(5, title="超时待清"), moment(10))
        outside_approval, reason = review.prepare_item(self.item(6, title="窗口外通过"), moment(0))
        self.assertEqual(reason, "")
        outside_approval.update({
            "status": "approved",
            "decision_reason": "human_approved",
            "decided_at": review.format_time(moment(0)),
            "reviewer": "operator",
            "dashboard_released": False,
        })
        review.write_item(self.root, "approved", outside_approval)
        outside_timeout, reason = review.prepare_item(self.item(7, title="窗口外超时"), moment(0))
        self.assertEqual(reason, "")
        outside_timeout.update({
            "status": "rejected",
            "decision_reason": "timeout_rejected",
            "decided_at": review.format_time(moment(0)),
            "dashboard_released": False,
        })
        review.write_item(self.root, "rejected", outside_timeout)

        missing = review.approve(self.root, approved["item_id"], "", now)
        self.assertEqual(missing["reason"], "invalid_reviewer")
        self.assertTrue((self.root / "pending" / f"{approved['item_id']}.json").exists())
        accepted = review.approve(self.root, approved["item_id"], "宪睿", now)
        refused = review.reject(self.root, rejected["item_id"], "operator", now)
        self.assertEqual(accepted["status"], "approved")
        self.assertEqual(refused["status"], "rejected")
        self.assertIs(accepted["dashboard_released"], False)
        self.assertIs(refused["dashboard_released"], False)
        repeated = review.approve(self.root, approved["item_id"], "宪睿", now)
        self.assertEqual(repeated["status"], "already_decided")

        expired = review.expire_overdue(self.root, now)
        self.assertEqual(expired["item_ids"], [stale["item_id"]])
        summary = review.health_summary(self.root, now)
        self.assertEqual(summary, {
            "schema": "review_health_v1",
            "pending_count": 2,
            "max_dwell_hours": 13.0,
            "alert_over_12h": True,
            "digested_24h": 2,
            "timeout_rejected_24h": 1,
        })
        encoded = json.dumps(summary, ensure_ascii=False)
        self.assertNotIn(SECRET_TITLE, encoded)
        self.assertNotIn(SECRET_BODY, encoded)
        self.assertNotIn("宪睿", encoded)
        self.assertNotIn(str(self.root), encoded)
        approved_record = json.loads(
            (self.root / "approved" / f"{approved['item_id']}.json").read_text(encoding="utf-8")
        )
        self.assertIs(approved_record["dashboard_released"], False)
        self.assertEqual(approved_record["reviewer"], "宪睿")
        self.assert_production_untouched()

    def test_alert_line_is_strictly_over_twelve_hours(self):
        now = moment(20)
        review.enqueue(self.root, self.item(1), now - timedelta(hours=12))
        exact = review.health_summary(self.root, now)
        self.assertEqual(exact["max_dwell_hours"], 12.0)
        self.assertIs(exact["alert_over_12h"], False)
        review.enqueue(self.root, self.item(2), now - timedelta(hours=12, minutes=1))
        over = review.health_summary(self.root, now)
        self.assertEqual(over["pending_count"], 2)
        self.assertEqual(over["max_dwell_hours"], 12.02)
        self.assertIs(over["alert_over_12h"], True)


class SpoolTests(ReviewQueueTestCase):
    def test_pending_write_failure_spools_atomically_and_retries_once(self):
        now = moment(1)
        payload = self.item(1, title=SECRET_TITLE, body=SECRET_BODY)
        original = review.os.replace

        def fail_pending(src, dst):
            if Path(dst).parent.name == "pending":
                raise OSError("pending unavailable")
            return original(src, dst)

        with patch.object(review.os, "replace", side_effect=fail_pending):
            spooled = review.submit(self.root, payload, now)
        self.assertEqual(spooled["status"], "spooled")
        self.assertEqual(spooled["reason"], "io_error")
        self.assertEqual(spooled["attempts"], 0)
        self.assertIs(spooled["dashboard_released"], False)
        self.assertNotIn(SECRET_TITLE, json.dumps(spooled, ensure_ascii=False))
        self.assertEqual(self.files("pending"), [])
        self.assertEqual(list(self.root.joinpath("staging").glob("*.part")), [])
        spool_files = self.files("spool")
        self.assertEqual(len(spool_files), 1)
        self.assertEqual(spool_files[0].stat().st_mode & 0o777, 0o600)
        stored = json.loads(spool_files[0].read_text(encoding="utf-8"))
        self.assertEqual(stored["item"]["title"], SECRET_TITLE)
        self.assertIs(stored["dashboard_released"], False)
        self.assertEqual(stored["attempts"], 0)

        def still_down(*_args):
            raise OSError("still down")

        again = review.submit(self.root, payload, now, writer=still_down)
        self.assertEqual(again["spool_id"], spooled["spool_id"])
        self.assertEqual(len(self.files("spool")), 1)
        self.assertEqual(json.loads(self.files("spool")[0].read_text(encoding="utf-8"))["attempts"], 0)

        delivered = review.retry_spool(self.root, now)
        self.assertEqual(delivered["delivered"], 1)
        self.assertEqual(delivered["duplicate"], 0)
        self.assertIs(delivered["dashboard_released"], False)
        self.assertEqual(len(self.files("pending")), 1)
        self.assertEqual(self.files("spool"), [])
        self.assertNotIn(SECRET_TITLE, json.dumps(delivered, ensure_ascii=False))
        second = review.retry_spool(self.root, moment(2))
        self.assertEqual(second["delivered"], 0)
        self.assertEqual(len(self.files("pending")), 1)
        duplicate = review.enqueue(self.root, payload, moment(3))
        self.assertEqual(duplicate["status"], "duplicate")
        self.assertEqual(duplicate["matched_item_id"], delivered["results"][0]["item_id"])
        self.assertEqual(len(self.files("pending")), 1)
        self.assert_production_untouched()

    def test_downstream_failure_retries_until_the_attempt_limit_without_inserting(self):
        now = moment(1)
        payload = self.item(7, title="下游失败条目")
        calls = {"count": 0}

        def down(_root, _payload, _now):
            calls["count"] += 1
            raise OSError("downstream down")

        spooled = review.submit(self.root, payload, now, writer=down, max_attempts=2)
        self.assertEqual(spooled["status"], "spooled")
        waiting = review.retry_spool(self.root, moment(2), writer=down, max_attempts=2)
        self.assertEqual(waiting["waiting"], 1)
        self.assertEqual(waiting["results"][0]["attempts"], 1)
        self.assertEqual(self.files("pending"), [])
        exhausted = review.retry_spool(self.root, moment(3), writer=down, max_attempts=2)
        self.assertEqual(exhausted["exhausted"], 1)
        self.assertEqual(exhausted["results"][0]["reason"], "retry_exhausted")
        self.assertIs(exhausted["dashboard_released"], False)
        self.assertEqual(self.files("pending"), [])
        self.assertEqual(self.files("spool"), [])
        self.assertEqual(self.files("approved"), [])
        record = json.loads(self.files("rejected")[0].read_text(encoding="utf-8"))
        self.assertEqual(record["title"], "下游失败条目")
        self.assertEqual(record["decision_reason"], "retry_exhausted")
        self.assertIs(record["dashboard_released"], False)
        calls_after = calls["count"]
        review.retry_spool(self.root, moment(4), writer=down, max_attempts=2)
        self.assertEqual(calls["count"], calls_after)
        blocked = review.enqueue(self.root, payload, moment(5))
        self.assertEqual(blocked["status"], "duplicate")
        self.assertEqual(self.files("pending"), [])
        self.assert_production_untouched()

    def test_retry_is_idempotent_when_the_item_was_already_accepted(self):
        now = moment(1)
        payload = self.item(3, title="已入库")

        def down(*_args):
            raise OSError("down")

        review.submit(self.root, payload, now, writer=down)
        accepted = review.enqueue(self.root, payload, now)
        self.assertEqual(accepted["status"], "accepted")
        replay = review.retry_spool(self.root, moment(2))
        self.assertEqual(replay["duplicate"], 1)
        self.assertEqual(replay["delivered"], 0)
        self.assertEqual(len(self.files("pending")), 1)
        self.assertEqual(self.files("spool"), [])

    def test_corrupt_spool_is_left_in_place_and_not_inserted(self):
        self.root.mkdir(parents=True)
        spool = self.root / "spool"
        spool.mkdir(mode=0o700)
        broken = spool / "sp_aaaaaaaaaaaaaaaa.json"
        broken.write_text('{"schema":', encoding="utf-8")
        result = review.retry_spool(self.root, moment(1))
        self.assertEqual(result["corrupt"], 1)
        self.assertEqual(result["delivered"], 0)
        self.assertEqual(broken.read_text(encoding="utf-8"), '{"schema":')
        self.assertEqual(self.files("pending"), [])
        self.assert_production_untouched()

    def test_spool_failure_leaves_no_partial_file(self):
        payload = self.item(1, title=SECRET_TITLE)

        def fail_replace(_src, _dst):
            raise OSError("disk full")

        with patch.object(review.os, "replace", side_effect=fail_replace):
            result = review.submit(self.root, payload, moment(1))
        self.assertEqual(result["status"], "error")
        self.assertEqual(result["reason"], "spool_failed")
        self.assertEqual(self.files("pending"), [])
        self.assertEqual(self.files("spool"), [])
        self.assertEqual(list(self.root.rglob("*.part")), [])
        self.assertNotIn(SECRET_TITLE, self.tree_text())

    def test_full_spool_rejects_the_new_item(self):
        now = moment(1)

        def down(*_args):
            raise OSError("down")

        with patch.object(review, "MAX_SPOOL", 1):
            first = review.submit(self.root, self.item(1), now, writer=down)
            second = review.submit(self.root, self.item(2, title="暂存也满了"), now, writer=down)
        self.assertEqual(first["status"], "spooled")
        self.assertEqual(second["status"], "rejected")
        self.assertEqual(second["reason"], "spool_capacity_exceeded")
        self.assertEqual(len(self.files("spool")), 1)
        self.assertEqual(self.files("pending"), [])
        self.assertNotIn("暂存也满了", self.tree_text())


class HealthApiTests(unittest.TestCase):
    def setUp(self):
        workspace = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.root = workspace / "repo"
        self.vault = workspace / "vault"
        self.root.mkdir()
        self.vault.mkdir()
        self.data = dashboard_api.DashboardData(self.root, self.vault, Mock())

    def request(self, source):
        handler = dashboard_api.Handler.__new__(dashboard_api.Handler)
        handler.server = SimpleNamespace(dashboard=self.data)
        handler.path = "/api/dashboard?" + urlencode({"source": source})
        handler.send_response = Mock()
        handler.send_header = Mock()
        handler.end_headers = Mock()
        handler.wfile = io.BytesIO()
        handler.do_GET()
        return handler.send_response.call_args.args[0], json.loads(handler.wfile.getvalue())

    def test_health_is_counts_only_and_read_does_not_create_the_queue(self):
        status, body = self.request("review_queue_health")
        self.assertEqual(status, 200)
        self.assertEqual(body["data"]["pending_count"], 0)
        self.assertIs(body["data"]["alert_over_12h"], False)
        self.assertFalse((self.vault / "inbox").exists())

        queue = self.vault / "inbox" / "review"
        enqueued_at = datetime.now(timezone.utc).replace(microsecond=0) - timedelta(hours=13)
        review.enqueue(queue, {
            "source": "muse",
            "title": SECRET_TITLE,
            "url": "https://example.com/visible",
            "body": SECRET_BODY,
        }, enqueued_at)
        outside = self.vault.parent / "outside-secret.txt"
        outside.write_text("OUTSIDE_REVIEW_SECRET", encoding="utf-8")
        (queue / "pending" / "linked.json").symlink_to(outside)
        status, body = self.request("review_queue_health")
        encoded = json.dumps(body, ensure_ascii=False)
        self.assertEqual(status, 200)
        self.assertEqual(set(body["data"]), {
            "schema", "pending_count", "max_dwell_hours", "alert_over_12h",
            "digested_24h", "timeout_rejected_24h",
        })
        self.assertEqual(body["data"]["schema"], "review_health_v1")
        self.assertEqual(body["data"]["pending_count"], 1)
        self.assertGreater(body["data"]["max_dwell_hours"], 12)
        self.assertIs(body["data"]["alert_over_12h"], True)
        self.assertNotIn(SECRET_TITLE, encoded)
        self.assertNotIn(SECRET_BODY, encoded)
        self.assertNotIn("OUTSIDE_REVIEW_SECRET", encoded)
        self.assertNotIn(str(self.vault), encoded)
        self.assertNotIn("/home/lixianrui", encoded)

        shutil.rmtree(queue)
        leaked = self.vault.parent / "leaked-review"
        leaked.mkdir()
        (leaked / "secret.json").write_text("LINKED_DIR_SECRET", encoding="utf-8")
        queue.symlink_to(leaked)
        status, body = self.request("review_queue_health")
        encoded = json.dumps(body, ensure_ascii=False)
        self.assertEqual(status, 200)
        self.assertEqual(body["data"]["pending_count"], 0)
        self.assertNotIn("LINKED_DIR_SECRET", encoded)


class CommandTests(ReviewQueueTestCase):
    def invoke(self, *args):
        stdout, stderr = io.StringIO(), io.StringIO()
        with redirect_stdout(stdout), redirect_stderr(stderr):
            code = review.main(list(args))
        return code, stdout.getvalue(), stderr.getvalue()

    def test_cli_accepts_an_item_without_printing_the_text_or_the_root(self):
        code, out, err = self.invoke(
            "--root", str(self.root), "enqueue",
            "--source", "muse", "--title", SECRET_TITLE, "--url", "https://example.com/cli",
            "--body", SECRET_BODY, "--now", "2026-12-02T00:00:00Z",
        )
        payload = json.loads(out)
        self.assertEqual(code, 0, err)
        self.assertEqual(err, "")
        self.assertEqual(payload["status"], "accepted")
        self.assertIs(payload["dashboard_released"], False)
        self.assertNotIn(SECRET_TITLE, out)
        self.assertNotIn(SECRET_BODY, out)
        self.assertNotIn(str(self.root), out)
        self.assertEqual(len(self.files("pending")), 1)

    def test_repository_path_is_rejected_before_any_directory_is_created(self):
        inside = ROOT / "ops" / "review-queue-not-created"
        self.addCleanup(lambda: shutil.rmtree(inside, ignore_errors=True))
        code, out, _err = self.invoke(
            "--root", str(inside), "enqueue",
            "--source", "muse", "--title", "仓库内", "--url", "https://example.com/nope",
        )
        payload = json.loads(out)
        self.assertEqual(code, 1)
        self.assertEqual(payload["reason"], "destination_rejected")
        self.assertFalse(inside.exists())

    def test_lock_busy_does_not_write(self):
        self.root.mkdir(parents=True)
        fd = os.open(self.root, os.O_RDONLY | os.O_DIRECTORY)
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        try:
            with self.assertRaises(review.ReviewError) as raised:
                review.enqueue(self.root, self.item(1), moment(1))
        finally:
            fcntl.flock(fd, fcntl.LOCK_UN)
            os.close(fd)
        self.assertEqual(raised.exception.code, "lock_busy")
        self.assertEqual(self.files("pending"), [])


if __name__ == "__main__":
    unittest.main()
