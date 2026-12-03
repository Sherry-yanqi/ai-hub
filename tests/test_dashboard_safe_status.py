"""Safe-status card: last whitelist summary, fixed unconfirmed sentence, no false green."""

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
import shutil
import subprocess
import unittest

import collect_status


ROOT = Path(__file__).resolve().parents[1]
NODE = shutil.which("node")
DASHBOARD = ROOT / "dashboard-legacy.html"
UNCONFIRMED = "上次状态，当前无法确认"
CACHE_KEY = "ai-hub-last-safe-summary-v1"
SUMMARY_SOURCE = "outputs/system_status.summary.json"
SUMMARY_KEYS = [
    "module_code", "collected_at", "freshness", "consistency", "reason_code",
    "stale_count", "unresolved_count", "disk_used_pct", "mem_avail_mib",
]
NOW = datetime(2026, 12, 2, 8, 0, tzinfo=timezone.utc)


def between(html, start, end):
    begin = html.index(start)
    finish = html.index(end, begin + len(start))
    return html[begin:finish]


def summary(**overrides):
    payload = {
        "module_code": "ai-hub",
        "collected_at": "2026-12-02T03:06:42+00:00",
        "freshness": "fresh",
        "consistency": "unknown",
        "reason_code": "running_version_unverified",
        "stale_count": 0,
        "unresolved_count": 3,
        "disk_used_pct": 41,
        "mem_avail_mib": 512,
    }
    payload.update(overrides)
    return payload


class DashboardSafeStatusSourceTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.html = DASHBOARD.read_text(encoding="utf-8")

    def test_sentence_source_and_cache_key_are_present(self):
        html = self.html
        self.assertIn(UNCONFIRMED, html)
        self.assertIn(SUMMARY_SOURCE, html)
        self.assertIn(CACHE_KEY, html)
        self.assertIn('id="safe-status"', html)
        self.assertIn('id="safe-status-sentence"', html)
        self.assertIn("sysStatus: ['outputs/system_status.json']", html)
        self.assertNotIn("log_tail", html)
        self.assertNotIn('data-opsdoc="LOG"', html)
        self.assertEqual(html.count(UNCONFIRMED), 1)
        self.assertEqual(html.count(CACHE_KEY), 1)

    def test_status_card_render_does_not_read_logs_or_paint_ok(self):
        card = between(self.html, "function renderSafeStatus()", "function renderSync()")
        sync = between(self.html, "function renderSync()", "function renderCurrent()")
        refresh = between(self.html, "async function refreshSources(", "function showPage(")
        loader = between(self.html, "async function loadSafeSummary()", "function formatSafeField(")
        self.assertIn("safeStatusView(", card)
        self.assertIn("已过期", card)
        self.assertIn("时间未知", card)
        self.assertIn("未过期", card)
        self.assertIn("fmtTime(", card)
        self.assertIn("badge('stale'", card)
        self.assertIn("badge('unknown'", card)
        self.assertIn("badge('fresh'", card)
        self.assertNotIn("badge('ok'", card)
        self.assertNotIn("离线", card)
        self.assertNotIn("log_tail", card)
        self.assertNotIn("sysStatus", card)
        self.assertNotIn("system_status.json", card)
        self.assertIn("离线", sync)
        self.assertIn("applySafeSummaryFetch(", refresh)
        self.assertIn("loadSafeSummary()", refresh)
        self.assertIn("readAPI(SAFE_SUMMARY_SOURCE)", loader)
        self.assertIn("applySafeSummaryFetch(", loader)
        self.assertNotIn("localStorage.removeItem", self.html)


@unittest.skipUnless(NODE, "Node is needed to run the dashboard status card")
class DashboardSafeStatusBehaviorTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        html = DASHBOARD.read_text(encoding="utf-8")
        start = html.index("/* --- Safe summary card (tested) --- */")
        start = html.index("\n", start) + 1
        end = html.index("/* --- End safe summary card --- */", start)
        cls.block = html[start:end]

    def evaluate(self, expression, payload=None):
        script = """
        const object = value => value !== null && typeof value === 'object' && !Array.isArray(value);
        function memoryStorage(seed) {
          const data = new Map(Object.entries(seed || {}));
          let writes = 0;
          return {
            get writes() { return writes; },
            getItem(key) { return data.has(key) ? data.get(key) : null; },
            setItem(key, value) { writes += 1; data.set(key, String(value)); },
            snapshot() { return Object.fromEntries(data); }
          };
        }
        """ + self.block + """
        const fs = require('node:fs');
        const input = JSON.parse(fs.readFileSync(0, 'utf8'));
        try {
          console.log(JSON.stringify(""" + expression + """));
        } catch (error) {
          console.log(JSON.stringify({ error: String(error && error.message || error) }));
        }
        """
        completed = subprocess.run(
            [NODE, "-e", script],
            input=json.dumps(payload),
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=10,
        )
        self.assertEqual(completed.returncode, 0, completed.stderr)
        result = json.loads(completed.stdout)
        self.assertNotIn("error", result if isinstance(result, dict) else {})
        return result

    def test_contract_constants_match_the_whitelist(self):
        self.assertEqual(self.evaluate("UNCONFIRMED_STATUS_TEXT"), UNCONFIRMED)
        self.assertEqual(self.evaluate("SAFE_SUMMARY_CACHE_KEY"), CACHE_KEY)
        self.assertEqual(self.evaluate("SAFE_SUMMARY_SOURCE"), SUMMARY_SOURCE)
        self.assertEqual(self.evaluate("SAFE_SUMMARY_KEYS"), SUMMARY_KEYS)
        labels = self.evaluate("SAFE_FIELD_LABELS")
        self.assertEqual(sorted(item[0] for item in labels), sorted(SUMMARY_KEYS))

    def test_failed_fetch_after_reload_keeps_cache_and_sentence(self):
        result = self.evaluate("""
          (() => {
            const storage = memoryStorage();
            const savedAt = '2026-12-02T03:07:00.000Z';
            const first = applySafeSummaryFetch(storage, null, { ok: true, summary: input.summary }, savedAt);
            const saved = { writes: storage.writes, snapshot: storage.snapshot() };
            const poisoned = applySafeSummaryFetch(
              storage, null, { ok: true, summary: input.poison }, '2026-12-02T04:00:00.000Z'
            );
            const afterPoison = { writes: storage.writes, snapshot: storage.snapshot() };
            const reloaded = applySafeSummaryFetch(
              storage, null, { ok: false }, '2026-12-02T12:00:00.000Z'
            );
            const view = safeStatusView({
              attempted: reloaded.attempted,
              reachable: false,
              failed: reloaded.failed,
              summary: reloaded.summary,
              savedAt: reloaded.savedAt
            });
            const emptyStorage = memoryStorage();
            const missed = applySafeSummaryFetch(emptyStorage, null, { ok: false }, savedAt);
            const emptyView = safeStatusView({
              attempted: missed.attempted,
              reachable: false,
              failed: missed.failed,
              summary: missed.summary,
              savedAt: missed.savedAt
            });
            return {
              firstFailed: first.failed,
              saved,
              poisonedFailed: poisoned.failed,
              afterPoison,
              writes: storage.writes,
              snapshot: storage.snapshot(),
              view,
              emptyWrites: emptyStorage.writes,
              emptySnapshot: emptyStorage.snapshot(),
              emptyView
            };
          })()
        """, {
            "summary": {
                **summary(consistency="consistent"),
                "log_tail": "SECRET_LOG",
                "secret_path": "/tmp/secret",
                "pipeline_status": "ok",
            },
            "poison": {
                "freshness": "fresh",
                "pipeline_status": "ok",
                "log_tail": "SECRET_LOG",
                "generated_at": "2026-12-02T03:06:42+00:00",
            },
        })
        self.assertIs(result["firstFailed"], False)
        self.assertEqual(result["saved"]["writes"], 1)
        self.assertEqual(result["afterPoison"]["writes"], 1)
        self.assertEqual(result["afterPoison"]["snapshot"], result["saved"]["snapshot"])
        self.assertEqual(result["writes"], 1)
        self.assertEqual(result["snapshot"], result["saved"]["snapshot"])
        self.assertIs(result["poisonedFailed"], True)
        stored = json.loads(result["snapshot"][CACHE_KEY])
        self.assertEqual(set(stored), {"summary", "saved_at"})
        self.assertEqual(list(stored["summary"]), SUMMARY_KEYS)
        self.assertEqual(stored["saved_at"], "2026-12-02T03:07:00.000Z")
        self.assertEqual(stored["summary"]["collected_at"], "2026-12-02T03:06:42+00:00")
        self.assertNotEqual(stored["saved_at"], stored["summary"]["collected_at"])
        self.assertEqual(stored["summary"]["module_code"], "ai-hub")
        self.assertEqual(stored["summary"]["consistency"], "unknown")
        self.assertEqual(stored["summary"]["disk_used_pct"], 41)
        self.assertEqual(stored["summary"]["mem_avail_mib"], 512)
        self.assertEqual(stored["summary"]["unresolved_count"], 3)
        encoded = result["snapshot"][CACHE_KEY]
        self.assertNotIn("SECRET_LOG", encoded)
        self.assertNotIn("/tmp/secret", encoded)
        self.assertNotIn("pipeline_status", encoded)
        self.assertNotIn("consistent", encoded)
        self.assertNotIn("log_tail", encoded)
        view = result["view"]
        self.assertEqual(view["sentence"], UNCONFIRMED)
        self.assertEqual(view["tone"], "unconfirmed")
        self.assertEqual(view["kind"], "cached")
        self.assertIs(view["showSummary"], True)
        self.assertNotIn(view["tone"], ("ok", "fresh", "active", "done"))
        self.assertEqual(view["summary"]["collected_at"], stored["summary"]["collected_at"])
        self.assertEqual(view["summary"]["disk_used_pct"], 41)
        self.assertEqual(view["summary"]["mem_avail_mib"], 512)
        self.assertEqual(view["savedAt"], stored["saved_at"])
        self.assertEqual(result["emptyWrites"], 0)
        self.assertEqual(result["emptySnapshot"], {})
        empty = result["emptyView"]
        self.assertEqual(empty["sentence"], UNCONFIRMED)
        self.assertEqual(empty["tone"], "unconfirmed")
        self.assertEqual(empty["kind"], "empty")
        self.assertIs(empty["showSummary"], False)
        self.assertIsNone(empty["summary"])

    def test_summary_older_than_six_hours_is_stale_not_green(self):
        self.assertEqual(collect_status.SNAPSHOT_FRESH_HOURS, 6.0)
        collected = (NOW - timedelta(hours=collect_status.SNAPSHOT_FRESH_HOURS, seconds=1)).isoformat(timespec="seconds")
        presented = collect_status.present_public_summary(summary(
            collected_at=collected,
            freshness="fresh",
            consistency="consistent",
            stale_count=0,
            log_tail="SECRET_LOG",
            secret_path="/tmp/secret",
        ), NOW)
        self.assertEqual(presented["freshness"], "stale")
        self.assertEqual(presented["reason_code"], "snapshot_stale")
        self.assertEqual(presented["collected_at"], collected)
        self.assertGreaterEqual(presented["stale_count"], 1)
        view = self.evaluate("safeStatusView(input)", {
            "attempted": True,
            "reachable": True,
            "failed": False,
            "summary": presented,
            "savedAt": None,
        })
        self.assertEqual(view["tone"], "stale")
        self.assertEqual(view["kind"], "stale")
        self.assertEqual(view["sentence"], "")
        self.assertIs(view["showSummary"], True)
        self.assertNotIn(view["tone"], ("ok", "fresh", "active", "done"))
        self.assertEqual(view["summary"]["freshness"], "stale")
        self.assertEqual(view["summary"]["reason_code"], "snapshot_stale")
        self.assertEqual(view["summary"]["collected_at"], collected)
        self.assertEqual(view["summary"]["consistency"], "unknown")
        self.assertEqual(view["summary"]["disk_used_pct"], 41)
        self.assertEqual(view["summary"]["mem_avail_mib"], 512)
        encoded = json.dumps(view, ensure_ascii=False)
        self.assertNotIn("SECRET_LOG", encoded)
        self.assertNotIn("/tmp/secret", encoded)
        self.assertNotIn(UNCONFIRMED, encoded)

    def test_fresh_summary_omits_unconfirmed_sentence(self):
        collected = (NOW - timedelta(hours=1)).isoformat(timespec="seconds")
        presented = collect_status.present_public_summary(summary(collected_at=collected, freshness="fresh"), NOW)
        self.assertEqual(presented["freshness"], "fresh")
        view = self.evaluate("safeStatusView(input)", {
            "attempted": True,
            "reachable": True,
            "failed": False,
            "summary": presented,
        })
        self.assertEqual(view["tone"], "fresh")
        self.assertEqual(view["sentence"], "")
        self.assertEqual(view["summary"]["collected_at"], presented["collected_at"])
        self.assertEqual(view["summary"]["module_code"], "ai-hub")
        self.assertNotEqual(view["tone"], "ok")
        self.assertNotIn(UNCONFIRMED, json.dumps(view, ensure_ascii=False))

    def test_unknown_or_invalid_summary_does_not_look_healthy(self):
        presented = collect_status.present_public_summary(summary(
            collected_at=None,
            freshness="fresh",
            disk_used_pct=8,
            mem_avail_mib=128,
        ), NOW)
        self.assertEqual(presented["freshness"], "unknown")
        unknown = self.evaluate("safeStatusView(input)", {
            "attempted": True,
            "reachable": True,
            "failed": False,
            "summary": presented,
        })
        self.assertEqual(unknown["tone"], "unknown")
        self.assertEqual(unknown["sentence"], "")
        self.assertIs(unknown["showSummary"], True)
        self.assertIsNone(unknown["summary"]["collected_at"])
        self.assertEqual(unknown["summary"]["disk_used_pct"], 8)
        self.assertEqual(unknown["summary"]["mem_avail_mib"], 128)
        self.assertEqual(unknown["summary"]["reason_code"], "snapshot_time_unknown")
        self.assertNotEqual(unknown["tone"], "fresh")

        downgraded = self.evaluate("safeStatusView(input)", {
            "attempted": True,
            "reachable": True,
            "failed": False,
            "summary": summary(collected_at=None, freshness="fresh", disk_used_pct=0, mem_avail_mib=0),
        })
        self.assertEqual(downgraded["tone"], "unknown")
        self.assertEqual(downgraded["summary"]["freshness"], "unknown")
        self.assertEqual(downgraded["summary"]["disk_used_pct"], 0)
        self.assertEqual(downgraded["summary"]["mem_avail_mib"], 0)
        self.assertEqual(downgraded["sentence"], "")

        rejected = self.evaluate("projectSafeSummary(input)", {
            "generated_at": "2026-12-02T03:06:42+00:00",
            "freshness": "fresh",
            "pipeline_status": "ok",
            "log_tail": "SECRET_LOG",
            "consistency": "consistent",
        })
        self.assertIsNone(rejected)
        invalid = self.evaluate("safeStatusView(input)", {
            "attempted": True,
            "reachable": True,
            "failed": False,
            "summary": {
                "freshness": "fresh",
                "pipeline_status": "ok",
                "log_tail": "SECRET_LOG",
            },
        })
        self.assertEqual(invalid["tone"], "unconfirmed")
        self.assertEqual(invalid["sentence"], UNCONFIRMED)
        self.assertEqual(invalid["kind"], "empty")
        self.assertIs(invalid["showSummary"], False)
        self.assertIsNone(invalid["summary"])
        self.assertNotIn("SECRET_LOG", json.dumps(invalid))
        self.assertNotIn("ok", json.dumps(invalid))

        pending = self.evaluate("safeStatusView(input)", {
            "attempted": False,
            "reachable": False,
            "failed": False,
            "summary": summary(),
        })
        self.assertEqual(pending["kind"], "pending")
        self.assertEqual(pending["sentence"], "")
        self.assertIs(pending["showSummary"], False)
        self.assertIsNone(pending["summary"])
