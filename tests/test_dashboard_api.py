import io
import json
from argparse import ArgumentTypeError
from pathlib import Path
import tempfile
from queue import Queue
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch
from urllib.error import HTTPError
from urllib.parse import urlencode

from scripts import dashboard_api

SHA_A = "a" * 40
SHA_B = "b" * 40


class DashboardConcurrencyTests(unittest.TestCase):
    def test_eight_workers_ninth_rejected_then_capacity_recovers(self):
        entered = Queue()
        release = threading.Event()

        def handler(request, address, server):
            entered.put(threading.current_thread())
            release.wait(timeout=10)

        with dashboard_api.ThreadingHTTPServer(("127.0.0.1", 0), handler, bind_and_activate=False) as server:
            try:
                for _ in range(8):
                    server.process_request(Mock(), ("127.0.0.1", 1))
                workers = [entered.get(timeout=3) for _ in range(8)]
                self.assertTrue(all(worker.daemon for worker in workers))
                overflow = Mock()
                server.process_request(overflow, ("127.0.0.1", 2))
                overflow.sendall.assert_called_once()
                self.assertTrue(overflow.sendall.call_args.args[0].startswith(b"HTTP/1.1 503 "))
                overflow.close.assert_called_once()
                self.assertTrue(entered.empty())
            finally:
                release.set()
            for worker in workers:
                worker.join(timeout=3)
                self.assertFalse(worker.is_alive())
            server.process_request(Mock(), ("127.0.0.1", 3))
            entered.get(timeout=3).join(timeout=3)

    def test_worker_start_failure_does_not_consume_capacity(self):
        with (
            dashboard_api.ThreadingHTTPServer(("127.0.0.1", 0), Mock(), bind_and_activate=False) as server,
            patch.object(threading.Thread, "start", side_effect=RuntimeError("cannot start worker")),
        ):
            for _ in range(9):
                with self.assertRaisesRegex(RuntimeError, "cannot start worker"):
                    server.process_request(Mock(), ("127.0.0.1", 1))


class DashboardApiTests(unittest.TestCase):
    def setUp(self):
        workspace = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.root = workspace / "repo"
        self.vault = workspace / "vault"
        self.root.mkdir()
        self.vault.mkdir()
        self.github = Mock()
        self.data = dashboard_api.DashboardData(self.root, self.vault, self.github)
        self.enterContext(patch.object(dashboard_api, "read_cron_state", return_value=True))
        self.enterContext(patch.object(dashboard_api, "ops_status", return_value={"services":[]}))

    def fixture(self, source, value, *, root=None):
        path = (root or self.root) / source
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(value, encoding="utf-8")
        return path

    def request(self, source=None):
        handler = dashboard_api.Handler.__new__(dashboard_api.Handler)
        handler.server = SimpleNamespace(dashboard=self.data)
        handler.path = "/api/dashboard/health" if source is None else "/api/dashboard?" + urlencode({"source":source, "_t":1})
        handler.send_response = Mock()
        handler.send_header = Mock()
        handler.end_headers = Mock()
        handler.wfile = io.BytesIO()
        handler.do_GET()
        return (
            handler.send_response.call_args.args[0],
            dict(item.args for item in handler.send_header.call_args_list),
            json.loads(handler.wfile.getvalue()),
        )

    def test_health_and_errors_disable_response_caching(self):
        for source, expected in ((None,200), ("outputs/missing.json",404), ("../private.json",404)):
            with self.subTest(source=source):
                status, headers, _ = self.request(source)
                self.assertEqual(status,expected)
                self.assertEqual(headers["Cache-Control"],"no-store, max-age=0")
                self.assertEqual(headers["Content-Type"],"application/json; charset=utf-8")

    def test_next_request_reads_updated_file_and_vault_publication(self):
        source = "outputs/quant_signals.json"
        self.fixture(source,'{"signals":[1]}')
        self.assertEqual(self.request(source)[2]["data"],{"signals":[1]})
        path = self.fixture(source,'{"signals":[2]}',root=self.vault)
        self.assertEqual(self.request(source)[2]["data"],{"signals":[2]})
        path.write_text('{"signals":[3]}',encoding="utf-8")
        status, headers, body = self.request(source)
        self.assertEqual((status, body), (200, {"data":{"signals":[3]}}))
        self.assertEqual(headers["Cache-Control"],dashboard_api.CACHE_CONTROL)

    def test_malformed_source_does_not_break_other_sources(self):
        self.fixture("outputs/curated_candidates.json","{invalid")
        self.fixture("evals/baseline.json",'{"secret":2}')
        self.assertEqual(self.request("outputs/curated_candidates.json")[0],503)
        self.assertEqual(self.request("evals/baseline.json")[2],{"data":{"secret":2}})
        self.assertEqual(self.request()[0],200)

    def test_unregistered_files_and_symlink_aliases_are_not_published(self):
        source = "outputs/module.json"
        private = self.fixture("outputs/other.json",'{"restricted":true}')
        self.fixture("config/dashboard_modules.json",json.dumps([{
            "entry_type":"native_data", "source":source,
        }]))
        (self.root / source).symlink_to(private)
        self.assertEqual(self.request(source)[0],404)
        self.assertEqual(self.request("outputs/other.json")[0],404)
        (self.root / source).unlink()
        self.fixture(source,'{"value":42}')
        self.assertEqual(self.request(source)[2],{"data":{"value":42}})

    def test_registry_paths_with_dot_segments_absolute_paths_or_wrong_root_are_rejected(self):
        self.fixture("outputs/example.json",'{"public":true}')
        sources = ["outputs/../outputs/example.json", "/outputs/example.json",
                   "archives/./example.json", "C:/outputs/example.json",
                   "context/example.json", "outputs/..\\example.json"]
        self.fixture("config/dashboard_modules.json",json.dumps([
            {"entry_type":"native_data","source":source} for source in sources
        ]))
        for source in sources:
            with self.subTest(source=source):
                self.assertEqual(self.request(source)[0],404)

    def test_registered_symlink_cannot_leave_publish_roots(self):
        source = "archives/escaped.json"
        external = self.fixture("private.json",'{"private":true}',root=self.vault.parent)
        (self.root / "archives").mkdir()
        (self.root / source).symlink_to(external)
        self.fixture("config/dashboard_modules.json",json.dumps([
            {"entry_type":"native_data","source":source}
        ]))
        self.assertEqual(self.request(source)[2],{"error":"source_missing"})

    def test_vault_option_accepts_only_relative_contained_directories(self):
        child = self.root / "sandbox"
        child.mkdir()
        (self.root / "escape").symlink_to(self.vault,target_is_directory=True)
        with patch.object(Path,"cwd",return_value=self.root):
            self.assertEqual(dashboard_api.vault_argument("sandbox"),child)
            for value in (str(child),"../vault","sandbox/../sandbox","escape",".","missing"):
                with self.subTest(value=value):
                    with self.assertRaises(ArgumentTypeError):
                        dashboard_api.vault_argument(value)
        self.assertEqual(dashboard_api.BIND_ADDRESS,"127.0.0.1")

    def test_template_and_missing_module_are_local_404s(self):
        template = "outputs/example_business.json"
        missing = "outputs/not-yet-published.json"
        self.fixture(template,'{"value":"template should not be served"}')
        self.fixture("config/dashboard_modules.json",json.dumps([
            {"entry_type":"native_data","source":template,"template":True},
            {"entry_type":"native_data","source":missing},
        ]))
        for source in (template,missing):
            with self.subTest(source=source):
                self.assertEqual(self.request(source)[0],404)
        self.assertEqual(self.request()[0],200)

    def test_status_keeps_snapshot_time_and_host_without_reingesting_logs(self):
        self.fixture("outputs/system_status.json", '{"generated_at":"snapshot", "log_tail":"old log line", "pipeline_status":"ok"}')
        self.fixture("logs/cron_radar.log", "first\nLOG_SENTINEL_BODY\n", root=self.vault)
        self.fixture("logs/cron_radar.log", "first\nLOG_SENTINEL_BODY\n")
        self.fixture("outputs/curated_candidates.json", '{"candidates":[]}')
        with patch.object(dashboard_api, "host_metrics", return_value={"mem_avail_mb":2048}):
            status, _, body = self.request("outputs/system_status.json")
        encoded = json.dumps(body, ensure_ascii=False)
        self.assertEqual(status, 200)
        self.assertEqual(body["data"]["generated_at"], "snapshot")
        self.assertNotIn("log_tail", body["data"])
        self.assertNotIn("LOG_SENTINEL_BODY", encoded)
        self.assertNotIn("old log line", encoded)
        self.assertEqual(body["data"]["host"]["mem_avail_mb"], 2048)
        self.assertIsNone(body["data"]["cron"]["active"])
        self.assertEqual(body["data"]["freshness"], "unknown")
        self.assertEqual(body["data"]["consistency"], "unknown")
        self.assertIn("runtime_sampled_at", body["data"])
        self.assertEqual(body["data"]["artifacts"]["curated_candidates"]["status"], "ok")

    def test_old_snapshot_is_marked_stale_even_when_pipeline_is_ok(self):
        self.fixture("outputs/system_status.json", json.dumps({
            "generated_at": "2020-01-01T00:00:00+00:00",
            "pipeline_status": "ok",
            "consistency": "consistent",
            "log_tail": "stale log",
        }))
        self.fixture("outputs/curated_candidates.json", '{"candidates":[]}')
        self.fixture("outputs/wechat_digest.txt", "digest")
        status, _, body = self.request("outputs/system_status.json")
        self.assertEqual(status, 200)
        self.assertEqual(body["data"]["pipeline_status"], "ok")
        self.assertEqual(body["data"]["freshness"], "stale")
        self.assertEqual(body["data"]["reason_code"], "snapshot_stale")
        self.assertEqual(body["data"]["consistency"], "unknown")
        self.assertNotIn("log_tail", body["data"])
        self.assertNotIn("stale log", json.dumps(body))

    def test_build_log_is_served_as_repo_text(self):
        self.fixture("docs/build-log.md", "### 2026-11-30｜示例记录\n- 问题：公开问题\n")
        self.fixture("docs/build-log.md", "VAULT_DIARY", root=self.vault)
        status, _, body = self.request("docs/build-log.md")
        self.assertEqual(status, 200)
        self.assertEqual(body["data"], "### 2026-11-30｜示例记录\n- 问题：公开问题\n")
        self.assertNotIn("VAULT_DIARY", body["data"])

    def test_summary_source_is_whitelist_and_expires(self):
        self.fixture("outputs/system_status.summary.json", json.dumps({
            "module_code": "employer-secret-name",
            "collected_at": "2020-01-01T00:00:00+00:00",
            "freshness": "fresh",
            "consistency": "consistent",
            "reason_code": "running_version_unverified",
            "stale_count": 0,
            "unresolved_count": 0,
            "disk_used_pct": 10,
            "mem_avail_mib": 100,
            "log_tail": "SECRET_LOG",
            "secret_path": "/tmp/secret",
        }))
        status, _, body = self.request("outputs/system_status.summary.json")
        data = body["data"]
        self.assertEqual(status, 200)
        self.assertEqual(set(data), {
            "module_code", "collected_at", "freshness", "consistency", "reason_code",
            "stale_count", "unresolved_count", "disk_used_pct", "mem_avail_mib",
        })
        self.assertEqual(data["module_code"], "ai-hub")
        self.assertEqual(data["collected_at"], "2020-01-01T00:00:00+00:00")
        self.assertEqual(data["freshness"], "stale")
        self.assertEqual(data["consistency"], "unknown")
        self.assertGreaterEqual(data["stale_count"], 1)
        self.assertEqual(data["disk_used_pct"], 10)
        self.assertEqual(data["mem_avail_mib"], 100)
        encoded = json.dumps(body, ensure_ascii=False)
        self.assertNotIn("SECRET_LOG", encoded)
        self.assertNotIn("/tmp/secret", encoded)
        self.assertNotIn("employer-secret-name", encoded)
        self.assertNotIn("consistent", encoded)

    def test_sector_seed_only_served_when_module_is_registered_and_runtime_is_missing(self):
        source = "outputs/sector_cards.json"
        self.fixture("config/sector_cards.seed.json",'{"sectors":[{"name":"Seed"}]}')
        self.fixture("config/dashboard_modules.json","[]")
        self.assertEqual(self.request(source)[0],404)
        self.fixture("config/dashboard_modules.json", json.dumps([
            {"entry_type":"native_data","source":source}
        ]))
        self.assertEqual(self.request(source)[2]["data"]["sectors"],[{"name":"Seed"}])
        self.fixture(source,'{"sectors":[{"name":"Vault"}]}', root=self.vault)
        self.fixture(source,'{"sectors":[{"name":"Checkout mirror"}]}')
        self.assertEqual(self.request(source)[2]["data"]["sectors"],[{"name":"Vault"}])

    def test_health_returns_startup_identity_without_rereading_head(self):
        started = "2026-12-02T01:00:00+00:00"
        self.data.startup_identity = {"version_id": SHA_A, "started_at": started}
        with patch("collect_status.read_head_sha", side_effect=AssertionError("HEAD was read")):
            status, _, body = self.request()
        self.assertEqual(status, 200)
        self.assertEqual(body["ok"], True)
        self.assertEqual(body["startup_version_id"], SHA_A)
        self.assertEqual(body["started_at"], started)

    def test_health_drops_unreported_or_non_sha_identity(self):
        self.data.startup_identity = {"version_id": "/tmp/secret-version", "started_at": "yesterday"}
        status, _, body = self.request()
        encoded = json.dumps(body)
        self.assertEqual(status, 200)
        self.assertIsNone(body["startup_version_id"])
        self.assertIsNone(body["started_at"])
        self.assertNotIn("/tmp/secret-version", encoded)
        self.assertNotIn("yesterday", encoded)

    def test_running_version_a_does_not_accept_landed_version_b(self):
        """Scenario A: workspace B is not accepted while this process still reports A."""
        self.data.startup_identity = {
            "version_id": SHA_A,
            "started_at": "2026-12-02T03:00:00+00:00",
        }
        self.fixture("outputs/system_status.json", json.dumps({
            "generated_at": "2026-12-02T02:00:00+00:00",
            "release": {
                "target_sha": SHA_B,
                "landed_sha": SHA_B,
                "landed_at": "2026-12-02T02:00:00+00:00",
                "running_state": "match",
                "acceptance_state": "accepted",
                "accepted": True,
                "accepted_version_id": SHA_B,
                "last_accepted_sha": SHA_A,
                "acceptance": {
                    "ok": True,
                    "version_id": SHA_A,
                    "responded_version_id": SHA_A,
                    "accepted_at": "2026-12-02T01:30:00+00:00",
                },
            },
        }))
        status, _, body = self.request("outputs/system_status.json")
        release = body["data"]["release"]
        self.assertEqual(status, 200)
        self.assertEqual(release["workspace_updated"], True)
        self.assertEqual(release["landed_sha"], SHA_B)
        self.assertEqual(release["running_version_id"], SHA_A)
        self.assertEqual(release["running_state"], "not_running")
        self.assertFalse(release["accepted"])
        self.assertIsNone(release["accepted_version_id"])
        self.assertEqual(release["release_step"], 2)
        self.assertEqual(body["data"]["service_identity"]["version_id"], SHA_A)
        self.assertEqual(release["last_accepted_sha"], SHA_A)

        self.fixture("outputs/system_status.json", json.dumps({
            "generated_at": "2026-12-02T02:00:00+00:00",
            "release": {
                "target_sha": SHA_B,
                "landed_sha": SHA_B,
                "landed_at": "2026-12-02T02:00:00+00:00",
                "running_state": "match",
                "acceptance_state": "accepted",
                "acceptance": {
                    "ok": True,
                    "version_id": SHA_B,
                    "responded_version_id": SHA_B,
                    "accepted_at": "2026-12-02T02:30:00+00:00",
                },
            },
        }))
        reused = self.request("outputs/system_status.json")[2]["data"]["release"]
        self.assertFalse(reused["accepted"])
        self.assertIsNone(reused["accepted_version_id"])
        self.assertNotEqual(reused["running_version_id"], SHA_B)

    def test_old_drift_survives_failed_collection_and_expiry(self):
        """Scenario B on the read path: expiry does not clear a confirmed drift."""
        confirmed = "2020-01-01T00:00:00+00:00"
        collected = "2020-01-02T00:00:00+00:00"
        self.fixture("outputs/system_status.json", json.dumps({
            "generated_at": collected,
            "log_tail": "SENTINEL_LOG_TAIL",
            "observations": {
                "uncovered": [],
                "ledger": [{
                    "id": "worktree",
                    "comparison_state": "drift",
                    "comparison_confirmed_at": confirmed,
                    "comparison_reason": "SENTINEL_/tmp/secret",
                    "collection_result": "failed",
                    "collection_at": collected,
                    "collection_reason": "collection_failed",
                }],
            },
        }))
        status, _, body = self.request("outputs/system_status.json")
        encoded = json.dumps(body, ensure_ascii=False)
        observations = body["data"]["observations"]
        item = next(entry for entry in observations["items"] if entry["id"] == "worktree")
        self.assertEqual(status, 200)
        self.assertEqual(item["display_state"], "drift")
        self.assertEqual(item["comparison_state"], "drift")
        self.assertEqual(item["comparison_confirmed_at"], confirmed)
        self.assertEqual(item["collection_result"], "failed")
        self.assertEqual(item["freshness"], "stale")
        self.assertEqual(observations["overall_state"], "drift")
        self.assertEqual(observations["unresolved_drift"][0]["confirmed_at"], confirmed)
        self.assertTrue(observations["uncovered"])
        self.assertNotEqual(observations["overall_state"], "match")
        self.assertEqual(body["data"]["freshness"], "stale")
        self.assertEqual(body["data"]["consistency"], "unknown")
        self.assertNotIn("SENTINEL_LOG_TAIL", encoded)
        self.assertNotIn("SENTINEL_/tmp/secret", encoded)
        self.assertNotIn("log_tail", body["data"])


class GithubStatusTests(unittest.TestCase):
    def test_credential_is_in_outbound_authorization_and_not_projected(self):
        marker = "DASHBOARD_SYNTHETIC_VALUE"
        service = dashboard_api.GithubStatus("example/dashboard",marker)
        body = json.dumps([{"number":7,"title":"reflected " + marker,
                            "authorization":"Bearer " + marker}]).encode()
        with patch.object(service.opener,"open",return_value=io.BytesIO(body)) as opener:
            projected = service._read("pulls")
        request = opener.call_args.args[0]
        self.assertEqual(request.get_header("Authorization"),"Bearer " + marker)
        self.assertNotIn(marker,request.full_url)
        self.assertNotIn(marker,json.dumps(projected))
        self.assertIsNone(dashboard_api.NoRedirect().redirect_request(
            request,None,302,"moved",{},"https://example.org"))

    def test_upstream_error_does_not_include_token_in_exception_or_public_status(self):
        marker = "DASHBOARD_SYNTHETIC_VALUE"
        service = dashboard_api.GithubStatus("example/dashboard",marker)
        failure = HTTPError("https://api.github.com/repos/example/dashboard",403,marker,{},None)
        with patch.object(service.opener,"open",side_effect=failure):
            with self.assertRaisesRegex(dashboard_api.GithubRequestError,"GitHub request unavailable") as raised:
                service.request("pulls")
            public = service.latest()
        self.assertTrue(raised.exception.__suppress_context__)
        self.assertNotIn(marker,str(raised.exception))
        self.assertNotIn(marker,json.dumps(public))
        self.assertEqual(len(public["errors"]),4)
    def test_ttl_and_failed_refresh_preserve_only_the_failed_source(self):
        service = dashboard_api.GithubStatus("example/dashboard","test-token",ttl=30)
        def results(key):
            if key == "pulls":
                return [{"number":10}]
            return {"status":"completed","conclusion":"success"}

        with patch.object(dashboard_api, "monotonic", return_value=100) as clock:
            with patch.object(service, "_read", side_effect=results) as request:
                initial = service.latest()
                self.assertIs(service.latest(),initial)
                self.assertEqual(request.call_count,4)
                clock.return_value = 131
                def partial(key):
                    if key == "pulls":
                        raise OSError("synthetic timeout")
                    return {"status":"queued"}
                request.side_effect = partial
                updated = service.latest()
        self.assertEqual(updated["errors"],["pulls"])
        self.assertEqual(updated["pulls"],[{"number":10}])
        self.assertEqual(updated["validate.yml"],{"status":"queued"})
