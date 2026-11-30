import io
import json
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch
from urllib.parse import urlencode

from scripts import dashboard_api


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

    def test_probe_reuses_snapshot_time_but_reads_current_log_and_host(self):
        self.fixture("outputs/system_status.json",'{"generated_at":"snapshot", "log_tail":"old"}')
        self.fixture("logs/cron_radar.log","first\nlatest\n",root=self.vault)
        self.fixture("outputs/curated_candidates.json",'{"candidates":[]}')
        with patch.object(dashboard_api, "host_metrics", return_value={"mem_avail_mb":2048}):
            status, _, body = self.request("outputs/system_status.json")
        self.assertEqual(status,200)
        self.assertEqual(body["data"]["generated_at"],"snapshot")
        self.assertEqual(body["data"]["log_tail"],"first\nlatest")
        self.assertEqual(body["data"]["host"]["mem_avail_mb"],2048)
        self.assertTrue(body["data"]["cron"]["active"])
        self.assertIn("runtime_sampled_at", body["data"])
        self.assertEqual(body["data"]["artifacts"]["curated_candidates"]["status"],"ok")


class GithubStatusTests(unittest.TestCase):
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
