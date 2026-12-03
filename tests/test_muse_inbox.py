import importlib.util
import json
import os
import stat
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

try:
    from scripts import dashboard_api
except ImportError:
    if str(ROOT / "scripts") not in sys.path:
        sys.path.insert(0, str(ROOT / "scripts"))
    import dashboard_api


_PULL_MODULE = None


def _load_pull_module():
    global _PULL_MODULE
    if _PULL_MODULE is None:
        script = ROOT / "ops" / "scripts" / "inbox_muse_pull.py"
        spec = importlib.util.spec_from_file_location("inbox_muse_pull_for_tests", str(script))
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        _PULL_MODULE = module
    return _PULL_MODULE


class _QuietHandler(dashboard_api.Handler):
    def log_message(self, fmt, *args):
        pass


class MuseInboxTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)

        self.base = Path(self.tmp.name)
        self.root = self.base / "root"
        self.vault = self.base / "vault"
        self.root.mkdir()
        self.vault.mkdir()

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), _QuietHandler)
        self.server.vault = str(self.vault)
        self.server.root = str(self.root)

        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.port = self.server.server_address[1]
        self.base_url = "http://127.0.0.1:{}".format(self.port)

        self._old_env = os.environ.copy()
        self.addCleanup(self._restore_env)

    def tearDown(self):
        try:
            self.server.shutdown()
            self.server.server_close()
        except Exception:
            pass
        try:
            self.thread.join(timeout=5)
        except Exception:
            pass

    def _restore_env(self):
        os.environ.clear()
        os.environ.update(self._old_env)

    def _env_context(self, remove=(), defaults=True, **extra):
        env = os.environ.copy()
        if defaults:
            env.update({
                "MUSE_OUTBOX_TOKEN": "reader-token-test",
                "MUSE_OUTBOX_WRITE_TOKEN": "writer-token-test",
                "SECTOR_WEBHOOK_TOKEN": "sector-token-test",
            })
        for key in remove:
            env.pop(key, None)
        env.update(extra)
        return patch.dict(os.environ, env, clear=True)

    def _parse_json(self, body):
        if not body:
            return {}
        try:
            return json.loads(body.decode("utf-8"))
        except Exception:
            return {}

    def _request(self, method, path, data=None, headers=None):
        req = urllib.request.Request(self.base_url + path, data=data, headers=headers or {}, method=method)
        try:
            with urllib.request.urlopen(req, timeout=10) as resp:
                body = resp.read()
                return resp.status, self._parse_json(body), body.decode("utf-8", "replace"), dict(resp.headers)
        except urllib.error.HTTPError as err:
            body = err.read()
            return err.code, self._parse_json(body), body.decode("utf-8", "replace"), dict(err.headers)

    def _post_json(self, path, payload, token="reader-token-test", headers=None):
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        hdrs = {"Content-Type": "application/json"}
        if token is not None:
            hdrs["Authorization"] = "Bearer " + token
        if headers:
            hdrs.update(headers)
        return self._request("POST", path, data=data, headers=hdrs)

    def _valid_payload(self):
        return {
            "schema": "muse_inbox_v1",
            "task_id": "muse-20261203-demo",
            "version": "1",
            "result_text": "这里只放已经脱敏的结论。",
            "sources": [
                {
                    "title": "公开来源",
                    "url": "https://example.com/report",
                }
            ],
        }

    def _canonical_bytes(self, payload):
        pull = _load_pull_module()
        data = pull.canonicalize(payload)
        if isinstance(data, (bytes, bytearray)):
            return bytes(data)
        return str(data).encode("utf-8")

    def _pending_dir(self):
        return self.vault / "inbox" / "muse" / "pending"

    def _pending_files(self):
        pending = self._pending_dir()
        if not pending.exists() or pending.is_symlink():
            return []
        names = []
        for entry in pending.iterdir():
            if entry.is_file() and not entry.is_symlink():
                names.append(entry.name)
        return sorted(names)

    def _assert_pending_empty(self):
        self.assertEqual([], self._pending_files())

    def _make_symlink(self, target, link):
        try:
            os.symlink(str(target), str(link))
            return True
        except (OSError, NotImplementedError, AttributeError):
            return False

    def test_auth_required(self):
        payload = self._valid_payload()

        with self._env_context():
            status, body, raw, _ = self._post_json("/api/muse/inbox", payload, token=None)
            self.assertEqual(status, 401)
            self.assertEqual(body.get("error"), "unauthorized")

            status, body, raw, _ = self._post_json("/api/muse/inbox", payload, token="wrong-token")
            self.assertEqual(status, 401)
            self.assertEqual(body.get("error"), "unauthorized")

            data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            headers = {
                "Authorization": "Token reader-token-test",
                "Content-Type": "application/json",
            }
            status, body, raw, _ = self._request("POST", "/api/muse/inbox", data=data, headers=headers)
            self.assertEqual(status, 401)
            self.assertEqual(body.get("error"), "unauthorized")

        self._assert_pending_empty()

    def test_sector_token_fallback(self):
        with self._env_context(remove=("MUSE_OUTBOX_TOKEN",)):
            status, body, raw, _ = self._post_json(
                "/api/muse/inbox",
                self._valid_payload(),
                token="sector-token-test",
            )
            self.assertEqual(status, 201)
            self.assertEqual(body.get("status"), "accepted")

    def test_unconfigured_tokens(self):
        remove = ("MUSE_OUTBOX_TOKEN", "MUSE_OUTBOX_WRITE_TOKEN", "SECTOR_WEBHOOK_TOKEN")
        with self._env_context(defaults=False, remove=remove):
            status, body, raw, _ = self._post_json("/api/muse/inbox", self._valid_payload())
            self.assertEqual(status, 503)
            self.assertEqual(body.get("error"), "outbox_unconfigured")

        self._assert_pending_empty()

    def test_methods_and_unknown_routes(self):
        with self._env_context():
            for method in ("GET", "PUT", "DELETE", "PATCH"):
                status, body, raw, _ = self._request(method, "/api/muse/inbox")
                self.assertEqual(status, 405, method)
                self.assertEqual(body.get("error"), "method_not_allowed")

            status, body, raw, _ = self._request("GET", "/api/muse/unknown")
            self.assertEqual(status, 404)
            self.assertEqual(body.get("error"), "not_found")

            status, body, raw, _ = self._request(
                "POST",
                "/api/muse/unknown",
                data=b"{}",
                headers={"Authorization": "Bearer reader-token-test"},
            )
            self.assertEqual(status, 404)
            self.assertEqual(body.get("error"), "not_found")

    def test_body_size_and_json_errors(self):
        headers = {
            "Authorization": "Bearer reader-token-test",
            "Content-Type": "application/json",
        }

        with self._env_context():
            large = b'{"x":"' + b"a" * 70000 + b'"}'
            status, body, raw, _ = self._request("POST", "/api/muse/inbox", data=large, headers=headers)
            self.assertEqual(status, 413)
            self.assertEqual(body.get("error"), "invalid_body_size")

            status, body, raw, _ = self._request("POST", "/api/muse/inbox", data=b"", headers=headers)
            self.assertEqual(status, 400)
            self.assertEqual(body.get("error"), "invalid_body_size")

            status, body, raw, _ = self._request("POST", "/api/muse/inbox", data=b"{", headers=headers)
            self.assertEqual(status, 400)
            self.assertEqual(body.get("error"), "invalid_json")

            status, body, raw, _ = self._request("POST", "/api/muse/inbox", data=b"\xff", headers=headers)
            self.assertEqual(status, 400)
            self.assertEqual(body.get("error"), "invalid_json")

            status, body, raw, _ = self._request("POST", "/api/muse/inbox", data=b"[]", headers=headers)
            self.assertEqual(status, 422)
            self.assertEqual(body.get("error"), "invalid_field")

        self._assert_pending_empty()

    def test_payload_validation_reasons(self):
        cases = []

        payload = self._valid_payload()
        del payload["result_text"]
        cases.append((payload, "missing_field"))

        payload = self._valid_payload()
        payload["unknown_field"] = "x"
        cases.append((payload, "unknown_field"))

        payload = self._valid_payload()
        payload["schema"] = "muse_inbox_v2"
        cases.append((payload, "invalid_schema"))

        payload = self._valid_payload()
        payload["task_id"] = ""
        cases.append((payload, "invalid_task_id"))

        payload = self._valid_payload()
        payload["version"] = "??"
        cases.append((payload, "invalid_version"))

        payload = self._valid_payload()
        payload["result_text"] = None
        cases.append((payload, "invalid_result_text"))

        payload = self._valid_payload()
        payload["sources"] = [{"title": "公开来源", "url": "http://example.com/report"}]
        cases.append((payload, "invalid_sources"))

        payload = self._valid_payload()
        payload["sources"] = [{"title": "公开来源", "url": "https://user@example.com/report"}]
        cases.append((payload, "invalid_sources"))

        payload = self._valid_payload()
        payload["sources"] = [{"title": "公开来源", "url": "https://example.com/report", "extra": "x"}]
        cases.append((payload, "invalid_sources"))

        payload = self._valid_payload()
        payload["sources"] = [{"title": "公开来源", "url": "https://example.com/"} for _ in range(17)]
        cases.append((payload, "invalid_sources"))

        with self._env_context():
            for item, expected in cases:
                status, body, raw, _ = self._post_json("/api/muse/inbox", item)
                self.assertEqual(status, 400, expected)
                self.assertEqual(body.get("error"), expected)

        self._assert_pending_empty()

    def test_sensitive_content_blocked(self):
        payload = self._valid_payload()

        secret = "sk-" + "a" * 32
        id_part1 = "110105"
        id_part2 = "1949"
        id_part3 = "10"
        id_part4 = "01"
        id_number = id_part1 + id_part2 + id_part3 + id_part4

        payload["result_text"] = "密钥 " + secret + " 证件 " + id_number

        with self._env_context():
            status, body, raw, _ = self._post_json("/api/muse/inbox", payload)
            self.assertEqual(status, 400)
            self.assertEqual(body.get("error"), "sensitive_content")
            self.assertNotIn(secret, raw)
            self.assertNotIn(id_number, raw)

        self._assert_pending_empty()

    def test_accept_duplicate_and_summary(self):
        payload = self._valid_payload()

        with self._env_context():
            status, body, raw, _ = self._post_json("/api/muse/inbox", payload)
            self.assertEqual(status, 201)
            self.assertTrue(body.get("ok"))
            self.assertEqual(body.get("status"), "accepted")

            filename = body.get("filename", "")
            self.assertEqual(Path(filename).name, filename)
            self.assertRegex(filename, r"^\d{8}T\d{6}Z_[0-9a-f]{12}\.json$")

            sha = body.get("sha256", "")
            self.assertEqual(len(sha), 12)
            self.assertEqual(sha, filename.split("_")[1].split(".")[0])

            self.assertNotIn(str(self.vault), raw)
            self.assertNotIn(str(self.vault.resolve()), raw)

            pending = self._pending_dir()
            self.assertEqual([filename], self._pending_files())

            file_path = pending / filename
            self.assertTrue(file_path.is_file())
            if os.name != "nt":
                self.assertEqual(stat.S_IMODE(file_path.stat().st_mode), 0o600)

            expected = self._canonical_bytes(payload)
            self.assertEqual(file_path.read_bytes(), expected)

            summary = dashboard_api.DashboardData(self.root, self.vault, Mock()).inbox_pending_summary()
            self.assertEqual(summary.get("count"), 1)

            summary_raw = json.dumps(summary, ensure_ascii=False)
            self.assertNotIn(payload["result_text"], summary_raw)
            self.assertNotIn(str(self.vault), summary_raw)
            self.assertNotIn(str(self.vault.resolve()), summary_raw)

            status2, body2, raw2, _ = self._post_json("/api/muse/inbox", payload)
            self.assertEqual(status2, 200)
            self.assertTrue(body2.get("ok"))
            self.assertEqual(body2.get("status"), "duplicate")
            self.assertEqual(body2.get("filename"), filename)
            self.assertEqual(body2.get("sha256"), sha)

            self.assertEqual([filename], self._pending_files())

            summary2 = dashboard_api.DashboardData(self.root, self.vault, Mock()).inbox_pending_summary()
            self.assertEqual(summary2.get("count"), 1)

    def test_task_id_conflict(self):
        first = self._valid_payload()
        second = self._valid_payload()
        second["result_text"] = "另一个脱敏结论。"

        with self._env_context():
            status, body, raw, _ = self._post_json("/api/muse/inbox", first)
            self.assertEqual(status, 201)

            status, body, raw, _ = self._post_json("/api/muse/inbox", second)
            self.assertEqual(status, 409)
            self.assertEqual(body.get("error"), "task_id_conflict")

            self.assertEqual(1, len(self._pending_files()))

    def test_pending_symlink_blocked(self):
        outside = self.base / "outside_pending"
        outside.mkdir()

        inbox = self.vault / "inbox" / "muse"
        inbox.mkdir(parents=True, exist_ok=True)

        link = inbox / "pending"
        if not self._make_symlink(outside, link):
            self.skipTest("symlink not supported")

        with self._env_context():
            status, body, raw, _ = self._post_json("/api/muse/inbox", self._valid_payload())
            self.assertEqual(status, 503)
            self.assertEqual(body.get("error"), "inbox_unavailable")

        self.assertEqual([], list(outside.iterdir()))

    def test_inbox_root_symlink_blocked(self):
        outside = self.base / "outside_inbox"
        outside.mkdir()

        inbox_parent = self.vault / "inbox"
        inbox_parent.mkdir(parents=True, exist_ok=True)

        link = inbox_parent / "muse"
        if not self._make_symlink(outside, link):
            self.skipTest("symlink not supported")

        with self._env_context():
            status, body, raw, _ = self._post_json("/api/muse/inbox", self._valid_payload())
            self.assertEqual(status, 503)
            self.assertEqual(body.get("error"), "inbox_unavailable")

        self.assertEqual([], list(outside.iterdir()))


if __name__ == "__main__":
    unittest.main()
