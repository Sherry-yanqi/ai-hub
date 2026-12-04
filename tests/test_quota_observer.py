"""Quota observer: local fixtures only. No live provider calls."""

import io
import json
import shutil
import subprocess
from datetime import datetime, timedelta, timezone
from email.message import Message
from pathlib import Path
import tempfile
from unittest.mock import Mock, patch
from urllib.parse import urlencode
import unittest

from scripts import dashboard_api, quota_observer


ROOT = Path(__file__).resolve().parents[1]
NODE = shutil.which("node")
NOW = datetime(2026, 12, 2, 8, 0, tzinfo=timezone.utc)
ISO = "2026-12-02T08:00:00+00:00"
KEY = "sk-testkey1"
FIELDS = set(quota_observer.PUBLIC_FIELDS)
PROVIDERS = (
    "deepseek",
    "qwen_token_plan",
    "codex",
    "grok",
    "gemini",
    "antigravity",
)


def stamp(moment):
    return moment.astimezone(timezone.utc).isoformat(timespec="seconds")


class QuotaObserverTests(unittest.TestCase):
    def setUp(self):
        self.opener = Mock(side_effect=AssertionError("network"))
        self.enterContext(patch.object(quota_observer._OPENER, "open", self.opener))
        self.workspace = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.root = self.workspace / "repo"
        self.vault = self.workspace / "vault"
        self.root.mkdir()
        self.vault.mkdir()
        self.snapshots = self.vault / "outputs" / "quota"
        self.snapshots.mkdir(parents=True)

    def write_snapshot(self, name, payload):
        path = self.snapshots / name
        path.write_text(json.dumps(payload), encoding="utf-8")
        return path

    def read(self, **kwargs):
        options = {
            "root": self.root,
            "vault": self.vault,
            "now": NOW,
            "env": {},
            "snapshot_dir": self.snapshots,
        }
        options.update(kwargs)
        return quota_observer.read_quota_status(**options)

    def refresh(self, trigger="operator_click", **kwargs):
        options = {
            "root": self.root,
            "vault": self.vault,
            "now": NOW,
            "env": {},
            "snapshot_dir": self.snapshots,
            "qwen_query": lambda directory: quota_observer._load_snapshot(directory, "qwen_token_plan.json"),
        }
        options.update(kwargs)
        return quota_observer.refresh_quota_status(trigger, **options)

    def row(self, board, provider):
        return next(item for item in board["providers"] if item["provider"] == provider)

    def test_board_is_limited_to_the_public_fields_and_known_providers(self):
        self.write_snapshot("codex.json", {
            "used_percent": 12.5,
            "remaining_display": "87.5%",
            "reset_at": "2026-12-02T16:00:00+08:00",
            "collected_at": "2026-12-02T08:00:00Z",
            "api_key": KEY,
            "cookie": "session=SECRETCOOKIE",
            "path": "/home/lixianrui/vault/secret",
            "traceback": "Traceback SECRETSTACK",
            "display_name": "/tmp/evil",
        })
        board = self.read()
        encoded = json.dumps(board, ensure_ascii=False)
        self.assertEqual(set(board), {"providers"})
        self.assertEqual([item["provider"] for item in board["providers"]], list(PROVIDERS))
        for item in board["providers"]:
            self.assertEqual(set(item), FIELDS)
        codex = self.row(board, "codex")
        self.assertEqual(codex["display_name"], "Codex")
        self.assertEqual(codex["status"], "ok")
        self.assertEqual(codex["used_percent"], 12.5)
        self.assertEqual(codex["remaining_display"], "87.5%")
        self.assertEqual(codex["reset_at"], ISO)
        self.assertEqual(codex["collected_at"], ISO)
        self.assertEqual(codex["refresh_mode"], "snapshot")
        self.assertNotIn("cursor", encoded)
        self.assertNotIn(KEY, encoded)
        self.assertNotIn("SECRETCOOKIE", encoded)
        self.assertNotIn("SECRETSTACK", encoded)
        self.assertNotIn("/tmp/evil", encoded)
        self.assertNotIn("/home/lixianrui", encoded)
        self.opener.assert_not_called()

    def test_missing_usage_stays_null_and_explicit_zero_is_kept(self):
        self.write_snapshot("grok.json", {
            "remaining_display": "尚有余额",
            "collected_at": ISO,
        })
        self.write_snapshot("gemini.json", {
            "used_percent": "0",
            "remaining_display": "100%",
            "collected_at": ISO,
        })
        self.write_snapshot("antigravity.json", {
            "used_percent": True,
            "collected_at": ISO,
        })
        self.write_snapshot("codex.json", {
            "used_percent": 0,
            "remaining_display": "100%",
            "collected_at": ISO,
        })
        board = self.read()
        self.assertIsNone(self.row(board, "grok")["used_percent"])
        self.assertIsNone(self.row(board, "gemini")["used_percent"])
        self.assertIsNone(self.row(board, "antigravity")["used_percent"])
        self.assertEqual(self.row(board, "codex")["used_percent"], 0)
        self.assertIsNone(self.row(board, "deepseek")["used_percent"])
        self.assertEqual(self.row(board, "deepseek")["status"], "unconfigured")
        encoded = json.dumps(board)
        self.assertNotIn('"used_percent": 0.0', encoded)
        self.assertIn('"used_percent": 0', encoded)

    def test_stale_snapshot_keeps_its_number_and_a_future_stamp_does_not(self):
        self.write_snapshot("codex.json", {
            "used_percent": 15,
            "remaining_display": "85%",
            "collected_at": stamp(NOW - timedelta(hours=6, seconds=1)),
        })
        stale = self.row(self.read(), "codex")
        self.assertEqual(stale["status"], "stale")
        self.assertEqual(stale["used_percent"], 15)
        self.write_snapshot("codex.json", {
            "used_percent": 40,
            "collected_at": stamp(NOW + timedelta(minutes=6)),
        })
        future = self.row(self.read(), "codex")
        self.assertEqual(future["status"], "unavailable")
        self.assertIsNone(future["used_percent"])

    def test_qwen_is_not_polled_while_the_board_is_read(self):
        self.write_snapshot("qwen_token_plan.json", {
            "used_percent": 20,
            "remaining_display": "80%",
            "collected_at": ISO,
        })
        with patch.object(quota_observer, "_default_qwen_query", side_effect=AssertionError("polled")) as query:
            first = self.read()
            second = self.read()
        query.assert_not_called()
        self.opener.assert_not_called()
        qwen = self.row(first, "qwen_token_plan")
        self.assertEqual(qwen["refresh_mode"], "manual_only")
        self.assertEqual(qwen["status"], "ok")
        self.assertEqual(qwen["used_percent"], 20)
        self.assertEqual(self.row(second, "qwen_token_plan")["used_percent"], 20)
        self.assertFalse(quota_observer.allows_automatic_polling("qwen_token_plan"))
        for provider in PROVIDERS:
            self.assertFalse(quota_observer.allows_automatic_polling(provider))

    def test_unattended_refresh_stops_before_any_provider_query(self):
        deepseek = Mock(side_effect=AssertionError("deepseek"))
        qwen = Mock(side_effect=AssertionError("qwen"))
        with self.assertRaises(quota_observer.InteractiveOnly):
            self.refresh("cron", env={"DEEPSEEK_API_KEY": KEY}, deepseek_query=deepseek, qwen_query=qwen)
        deepseek.assert_not_called()
        qwen.assert_not_called()
        self.opener.assert_not_called()

    def test_click_queries_deepseek_once_and_keeps_unknown_percent_null(self):
        seen = []

        def query(key):
            seen.append(key)
            return {
                "is_available": True,
                "balance_infos": [
                    {"currency": "USD", "total_balance": "1.00"},
                    {"currency": "CNY", "total_balance": "12.50", "granted_balance": "0", "topped_up_balance": "12.50"},
                ],
            }

        board = self.refresh(env={"DEEPSEEK_API_KEY": KEY}, deepseek_query=query)
        row = self.row(board, "deepseek")
        self.assertEqual(seen, [KEY])
        self.assertEqual(row["status"], "ok")
        self.assertEqual(row["refresh_mode"], "on_demand")
        self.assertEqual(row["remaining_display"], "12.50 CNY")
        self.assertIsNone(row["used_percent"])
        self.assertIsNone(row["reset_at"])
        self.assertEqual(row["collected_at"], ISO)
        self.assertNotIn(KEY, json.dumps(board))
        self.opener.assert_not_called()

    def test_deepseek_without_a_key_or_after_a_failure_does_not_invent_zero(self):
        query = Mock(side_effect=AssertionError("called"))
        missing = self.refresh(deepseek_query=query)
        row = self.row(missing, "deepseek")
        query.assert_not_called()
        self.assertEqual(row["status"], "unconfigured")
        self.assertIsNone(row["used_percent"])
        self.assertIsNone(row["remaining_display"])

        def boom(key):
            raise OSError("boom " + key + " /var/secret/stack")

        failed = self.refresh(env={"DEEPSEEK_API_KEY": KEY}, deepseek_query=boom)
        row = self.row(failed, "deepseek")
        encoded = json.dumps(failed)
        self.assertEqual(row["status"], "unavailable")
        self.assertIsNone(row["used_percent"])
        self.assertIsNone(row["remaining_display"])
        self.assertNotIn(KEY, encoded)
        self.assertNotIn("/var/secret/stack", encoded)
        self.assertNotIn("Traceback", encoded)

        empty = self.refresh(
            env={"DEEPSEEK_API_KEY": KEY},
            deepseek_query=lambda key: {"is_available": True, "balance_infos": []},
        )
        self.assertIsNone(self.row(empty, "deepseek")["used_percent"])
        self.assertEqual(self.row(empty, "deepseek")["status"], "unavailable")

        zero = self.refresh(
            env={"DEEPSEEK_KEY": KEY},
            deepseek_query=lambda key: {"balance_infos": [{"currency": "CNY", "total_balance": "0.00"}]},
        )
        self.assertEqual(self.row(zero, "deepseek")["remaining_display"], "0.00 CNY")
        self.assertIsNone(self.row(zero, "deepseek")["used_percent"])
        self.assertEqual(self.row(zero, "deepseek")["status"], "ok")

    def test_reading_deepseek_does_not_call_the_balance_endpoint(self):
        with patch.object(quota_observer, "default_deepseek_query", side_effect=AssertionError("network")) as query:
            board = self.read(env={"DEEPSEEK_API_KEY": KEY, "GEMINI_API_KEY": "gemini-secret", "DASHSCOPE_API_KEY": "qwen-secret"})
        query.assert_not_called()
        self.opener.assert_not_called()
        encoded = json.dumps(board)
        self.assertEqual(self.row(board, "deepseek")["status"], "unavailable")
        self.assertIsNone(self.row(board, "deepseek")["used_percent"])
        self.assertEqual(self.row(board, "gemini")["status"], "unconfigured")
        self.assertNotIn(KEY, encoded)
        self.assertNotIn("gemini-secret", encoded)
        self.assertNotIn("qwen-secret", encoded)

    def test_click_reads_the_qwen_summary_once_and_a_bad_read_stays_unavailable(self):
        calls = []

        def query(directory):
            calls.append(directory)
            return {"used_percent": 33, "remaining_display": "67%", "collected_at": ISO}

        board = self.refresh(qwen_query=query)
        self.assertEqual(len(calls), 1)
        self.assertEqual(self.row(board, "qwen_token_plan")["status"], "ok")
        self.assertEqual(self.row(board, "qwen_token_plan")["refresh_mode"], "manual_only")
        self.assertEqual(self.row(board, "qwen_token_plan")["used_percent"], 33)

        def broken(directory):
            raise RuntimeError("SECRET_QWEN /tmp/qwen-stack")

        failed = self.refresh(qwen_query=broken)
        encoded = json.dumps(failed)
        self.assertEqual(self.row(failed, "qwen_token_plan")["status"], "unavailable")
        self.assertIsNone(self.row(failed, "qwen_token_plan")["used_percent"])
        self.assertNotIn("SECRET_QWEN", encoded)
        self.assertNotIn("/tmp/qwen-stack", encoded)
        self.opener.assert_not_called()

    def test_config_key_is_used_once_and_never_returned(self):
        config_dir = self.vault / "outputs"
        config_path = config_dir / "quota-config.json"
        config_path.write_text(json.dumps({
            "deepseek_api_key": "sk-fromconfig",
            "cookie": "SECRET_COOKIE",
            "path": "/tmp/config-secret",
        }), encoding="utf-8")
        seen = []

        def query(key):
            seen.append(key)
            return {"balance_infos": [{"currency": "CNY", "total_balance": "8"}]}

        board = self.refresh(
            env={"AI_HUB_QUOTA_CONFIG": "outputs/quota-config.json"},
            config=None,
            snapshot_dir=self.snapshots,
            deepseek_query=query,
        )
        self.assertEqual(seen, ["sk-fromconfig"])
        encoded = json.dumps(board)
        self.assertEqual(self.row(board, "deepseek")["remaining_display"], "8 CNY")
        self.assertIsNone(self.row(board, "deepseek")["used_percent"])
        self.assertNotIn("sk-fromconfig", encoded)
        self.assertNotIn("SECRET_COOKIE", encoded)
        self.assertNotIn("/tmp/config-secret", encoded)
        self.assertNotIn("quota-config", encoded)

        seen.clear()
        preferred = self.refresh(
            env={"DEEPSEEK_API_KEY": "sk-envkey99", "AI_HUB_QUOTA_CONFIG": "outputs/quota-config.json"},
            config=None,
            deepseek_query=query,
        )
        self.assertEqual(seen, ["sk-envkey99"])
        self.assertNotIn("sk-fromconfig", json.dumps(preferred))
        self.assertNotIn("sk-envkey99", json.dumps(preferred))

    def test_secret_stores_and_escaped_files_are_not_read(self):
        blocked = self.workspace / "Chrome Safe Storage"
        blocked.mkdir()
        (blocked / "codex.json").write_text(json.dumps({
            "used_percent": 77,
            "remaining_display": "SECRET_BLOCKED",
            "collected_at": ISO,
        }), encoding="utf-8")
        refused = self.read(snapshot_dir=blocked)
        self.assertTrue(all(item["status"] == "unconfigured" for item in refused["providers"]))
        self.assertNotIn("77", json.dumps(refused))
        self.assertNotIn("SECRET_BLOCKED", json.dumps(refused))

        (self.snapshots / "auth.json").write_text('{"used_percent": 88, "token": "SECRET_AUTH_JSON"}', encoding="utf-8")
        (self.snapshots / "Cookies").write_text("SECRET_BROWSER_COOKIE", encoding="utf-8")
        ignored = self.read()
        encoded = json.dumps(ignored)
        self.assertNotIn("SECRET_AUTH_JSON", encoded)
        self.assertNotIn("SECRET_BROWSER_COOKIE", encoded)
        self.assertNotIn("88", encoded)

        outside = self.workspace / "outside.json"
        outside.write_text(json.dumps({
            "used_percent": 66,
            "remaining_display": "SECRET_LINK",
            "collected_at": ISO,
        }), encoding="utf-8")
        link = self.snapshots / "codex.json"
        link.symlink_to(outside)
        linked = self.row(self.read(), "codex")
        self.assertEqual(linked["status"], "unavailable")
        self.assertIsNone(linked["used_percent"])
        encoded = json.dumps(self.read())
        self.assertNotIn("SECRET_LINK", encoded)
        self.assertNotIn("66", encoded)

    def test_balance_request_uses_the_official_endpoint_and_hides_the_key(self):
        class Opener:
            def open(self, request, timeout=None):
                self.request = request
                self.timeout = timeout
                body = json.dumps({"balance_infos": [{"currency": "USD", "total_balance": "3.00"}]}).encode()
                return io.BytesIO(body)

        opener = Opener()
        payload = quota_observer.default_deepseek_query(KEY, opener=opener)
        self.assertEqual(opener.request.full_url, "https://api.deepseek.com/user/balance")
        self.assertEqual(opener.request.get_header("Authorization"), "Bearer " + KEY)
        self.assertNotIn(KEY, opener.request.full_url)
        self.assertEqual(opener.timeout, 5)
        self.assertEqual(payload["balance_infos"][0]["total_balance"], "3.00")
        self.assertIsNone(quota_observer._NoRedirect().redirect_request(
            opener.request, None, 302, "moved", {}, "https://evil.example/collect",
        ))
        self.assertNotIn("platform.deepseek.com", quota_observer.DEEPSEEK_BALANCE_URL)

        class Boom:
            def open(self, request, timeout=None):
                raise OSError(request.get_header("Authorization"))

        with self.assertRaises(quota_observer.Unavailable) as raised:
            quota_observer.default_deepseek_query(KEY, opener=Boom())
        self.assertEqual(str(raised.exception), "unavailable")
        self.assertNotIn(KEY, str(raised.exception))

    def test_refresh_gate_blocks_a_second_call_inside_the_interval(self):
        clock = {"now": 100.0}
        gate = quota_observer.RefreshGate(min_interval=30, clock=lambda: clock["now"])
        self.assertTrue(gate.allow())
        self.assertFalse(gate.allow())
        clock["now"] = 130
        self.assertTrue(gate.allow())

    def test_module_source_does_not_reach_for_browser_secrets_or_proxies(self):
        text = (ROOT / "scripts" / "quota_observer.py").read_text(encoding="utf-8")
        for banned in ("browser_cookie", "keyring", "litellm", "platform.deepseek.com", "Safe Storage", "Chrome", "time.sleep"):
            self.assertNotIn(banned, text)
        self.assertNotIn("0.0.0.0", text)


class QuotaApiTests(unittest.TestCase):
    def setUp(self):
        self.opener = Mock(side_effect=AssertionError("network"))
        self.enterContext(patch.object(quota_observer._OPENER, "open", self.opener))
        self.workspace = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.root = self.workspace / "repo"
        self.vault = self.workspace / "vault"
        self.root.mkdir()
        self.vault.mkdir()
        self.snapshots = self.vault / "outputs" / "quota"
        self.snapshots.mkdir(parents=True)
        self.env = self.enterContext(patch.dict("os.environ", {}, clear=True))
        self.data = dashboard_api.DashboardData(self.root, self.vault, Mock())
        self.clock = {"now": 10.0}
        self.data.quota_gate = quota_observer.RefreshGate(min_interval=30, clock=lambda: self.clock["now"])

    def write_snapshot(self, name, payload):
        (self.snapshots / name).write_text(json.dumps(payload), encoding="utf-8")

    def request(self, source):
        handler = dashboard_api.Handler.__new__(dashboard_api.Handler)
        handler.server = type("Server", (), {"dashboard": self.data})()
        handler.path = "/api/dashboard?" + urlencode({"source": source})
        handler.send_response = Mock()
        handler.send_header = Mock()
        handler.end_headers = Mock()
        handler.wfile = io.BytesIO()
        handler.do_GET()
        return handler.send_response.call_args.args[0], json.loads(handler.wfile.getvalue())

    def post(self, payload=None, raw=None):
        body = raw if raw is not None else json.dumps(payload).encode("utf-8")
        handler = dashboard_api.Handler.__new__(dashboard_api.Handler)
        handler.server = type("Server", (), {"dashboard": self.data})()
        handler.path = "/api/quota-refresh"
        headers = Message()
        headers["Content-Length"] = str(len(body))
        handler.headers = headers
        handler.rfile = io.BytesIO(body)
        handler.send_response = Mock()
        handler.send_header = Mock()
        handler.end_headers = Mock()
        handler.wfile = io.BytesIO()
        handler.do_POST()
        return handler.send_response.call_args.args[0], json.loads(handler.wfile.getvalue())

    def test_get_is_a_local_snapshot_and_omits_secrets(self):
        fresh = stamp(datetime.now(timezone.utc))
        self.write_snapshot("codex.json", {
            "used_percent": 0,
            "remaining_display": "/home/lixianrui/vault/secret",
            "collected_at": fresh,
            "api_key": KEY,
        })
        self.write_snapshot("qwen_token_plan.json", {
            "remaining_display": "尚有余额",
            "collected_at": fresh,
        })
        with patch.object(quota_observer, "_default_qwen_query", side_effect=AssertionError("polled")) as query:
            status, body = self.request("quota_status")
            self.request("quota_status")
        query.assert_not_called()
        self.opener.assert_not_called()
        self.assertEqual(status, 200)
        self.assertEqual(set(body["data"]), {"providers", "ledger"})
        rows = body["data"]["providers"]
        self.assertEqual([item["provider"] for item in rows], list(PROVIDERS))
        codex = rows[2]
        qwen = rows[1]
        self.assertEqual(set(codex), FIELDS)
        self.assertEqual(codex["used_percent"], 0)
        self.assertIsNone(codex["remaining_display"])
        self.assertIsNone(qwen["used_percent"])
        self.assertEqual(qwen["refresh_mode"], "manual_only")
        self.assertEqual(qwen["status"], "ok")
        encoded = json.dumps(body, ensure_ascii=False)
        self.assertNotIn(KEY, encoded)
        self.assertNotIn("/home/lixianrui", encoded)

    def test_refresh_requires_a_click_and_ignores_a_key_in_the_body(self):
        self.data.deepseek_query = Mock(side_effect=AssertionError("body key was used"))
        self.data.qwen_query = Mock(return_value=None)
        status, body = self.post({"trigger": "cron", "api_key": KEY})
        self.assertEqual(status, 403)
        self.assertEqual(body, {"error": "interactive_only"})
        self.data.deepseek_query.assert_not_called()
        self.data.qwen_query.assert_not_called()
        status, body = self.post({"trigger": "operator_click", "api_key": KEY, "cookie": "SECRET_BODY"})
        self.assertEqual(status, 200)
        self.data.deepseek_query.assert_not_called()
        self.assertEqual(self.data.qwen_query.call_count, 1)
        encoded = json.dumps(body)
        self.assertNotIn(KEY, encoded)
        self.assertNotIn("SECRET_BODY", encoded)
        self.assertIsNone(body["data"]["providers"][0]["used_percent"])
        self.opener.assert_not_called()

    def test_one_click_queries_deepseek_and_a_second_click_is_limited(self):
        seen = []

        def query(key):
            seen.append(key)
            return {"balance_infos": [{"currency": "USD", "total_balance": "3.00"}]}

        self.data.deepseek_query = query
        self.data.qwen_query = lambda directory: None
        with patch.dict("os.environ", {"DEEPSEEK_API_KEY": "sk-envkey99"}, clear=True):
            status, body = self.post({"trigger": "operator_click"})
            again, limited = self.post({"trigger": "operator_click"})
            follow, cached = self.request("quota_status")
        self.assertEqual(status, 200)
        self.assertEqual(again, 429)
        self.assertEqual(limited, {"error": "rate_limited"})
        self.assertEqual(seen, ["sk-envkey99"])
        self.assertEqual(body["data"]["providers"][0]["remaining_display"], "3.00 USD")
        self.assertIsNone(body["data"]["providers"][0]["used_percent"])
        self.assertEqual(follow, 200)
        self.assertEqual(cached["data"]["providers"][0]["remaining_display"], "3.00 USD")
        encoded = json.dumps({"body": body, "limited": limited, "cached": cached})
        self.assertNotIn("sk-envkey99", encoded)
        self.assertNotIn("Traceback", encoded)
        self.opener.assert_not_called()

    def test_rejected_click_does_not_consume_the_rate_limit(self):
        self.data.qwen_query = Mock(return_value=None)
        self.assertEqual(self.post({"trigger": "schedule"})[0], 403)
        self.assertEqual(self.post({"trigger": "operator_click"})[0], 200)
        self.assertEqual(self.data.qwen_query.call_count, 1)


class QuotaDashboardContractTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.html = (ROOT / "dashboard-legacy.html").read_text(encoding="utf-8")

    def test_card_is_manual_and_the_timer_does_not_refresh_it(self):
        html = self.html
        refresh = html[html.index("async function refreshSources("):html.index("function showPage(")]
        self.assertIn("额度观测", html)
        self.assertIn('id="quota-refresh"', html)
        self.assertIn("按需刷新", html)
        self.assertIn("千问不自动轮询", html)
        self.assertIn("if (!silent) results.push(await loadQuotaSnapshot())", refresh)
        self.assertNotIn("quota-refresh", refresh)
        self.assertNotIn("/api/quota-refresh", refresh)
        self.assertEqual(html.count("./api/quota-refresh"), 1)
        intervals = [line for line in html.splitlines() if "setInterval(" in line]
        self.assertTrue(intervals)
        for line in intervals:
            self.assertIn("refreshSources('all', true)", line)
            self.assertNotIn("quota", line)
        registry = json.loads((ROOT / "config/dashboard_modules.json").read_text(encoding="utf-8"))
        quota = next(item for item in registry if item["id"] == "quota")
        self.assertEqual(quota["entry_type"], "virtual_readonly")
        self.assertEqual(quota["source"], "quota_status")
        self.assertNotIn("template", quota)

    @unittest.skipUnless(NODE, "Node is needed to parse the dashboard script")
    def test_dashboard_script_parses_and_projection_drops_secrets(self):
        html = self.html
        script = html[html.index("const MARKS_KEY"):html.rindex("</script>")]
        parsed = self.workspace_check(script)
        self.assertEqual(parsed, 0)
        start = html.index("/* --- Quota observer (tested) --- */")
        start = html.index("\n", start) + 1
        end = html.index("/* --- End quota observer --- */", start)
        block = html[start:end]
        projected = self.evaluate(block, "projectQuotaBoard(input)", {
            "providers": [
                {
                    "provider": "deepseek",
                    "display_name": "/tmp/secret",
                    "status": "ok",
                    "used_percent": 0,
                    "remaining_display": "12.50 CNY",
                    "api_key": KEY,
                    "refresh_mode": "snapshot",
                },
                {
                    "provider": "qwen_token_plan",
                    "status": "ok",
                    "used_percent": "0",
                    "remaining_display": "/home/lixianrui/vault",
                    "refresh_mode": "on_demand",
                },
                {"provider": "cursor", "used_percent": 9, "cookie": "SECRET_CURSOR"},
            ]
        })
        encoded = json.dumps(projected, ensure_ascii=False)
        self.assertEqual([item["provider"] for item in projected["providers"]], list(PROVIDERS))
        deepseek = projected["providers"][0]
        qwen = projected["providers"][1]
        self.assertEqual(set(deepseek), FIELDS)
        self.assertEqual(deepseek["display_name"], "DeepSeek")
        self.assertEqual(deepseek["used_percent"], 0)
        self.assertEqual(deepseek["refresh_mode"], "on_demand")
        self.assertEqual(qwen["refresh_mode"], "manual_only")
        self.assertIsNone(qwen["used_percent"])
        self.assertIsNone(qwen["remaining_display"])
        self.assertNotIn(KEY, encoded)
        self.assertNotIn("SECRET_CURSOR", encoded)
        self.assertNotIn("/tmp/secret", encoded)
        self.assertNotIn("/home/lixianrui", encoded)
        self.assertNotIn("cursor", encoded)
        empty = self.evaluate(block, "projectQuotaBoard(input)", None)
        self.assertTrue(all(item["used_percent"] is None and item["status"] == "unconfigured" for item in empty["providers"]))

    def workspace_check(self, script):
        path = self.enterClassWorkspace() / "dashboard.js"
        path.write_text(script, encoding="utf-8")
        completed = subprocess.run([NODE, "--check", str(path)], capture_output=True, text=True, timeout=20)
        self.assertEqual(completed.returncode, 0, completed.stderr)
        return completed.returncode

    def enterClassWorkspace(self):
        if not hasattr(self, "_workspace"):
            self._workspace = Path(self.enterContext(tempfile.TemporaryDirectory()))
        return self._workspace

    def evaluate(self, block, expression, payload):
        program = """
        const object = value => value !== null && typeof value === 'object' && !Array.isArray(value);
        """ + block + """
        const fs = require('node:fs');
        const input = JSON.parse(fs.readFileSync(0, 'utf8') || 'null');
        try {
          console.log(JSON.stringify(""" + expression + """));
        } catch (error) {
          console.log(JSON.stringify({ error: String(error && error.message || error) }));
        }
        """
        completed = subprocess.run(
            [NODE, "-e", program],
            input=json.dumps(payload),
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=20,
        )
        self.assertEqual(completed.returncode, 0, completed.stderr)
        result = json.loads(completed.stdout)
        if isinstance(result, dict):
            self.assertNotIn("error", result)
        return result
