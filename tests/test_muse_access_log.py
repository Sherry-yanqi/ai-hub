import io
import json
import os
from contextlib import redirect_stderr
from datetime import datetime, timezone
from http.server import ThreadingHTTPServer
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Thread
import unittest
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from scripts import dashboard_api

SECRET = "super-secret-bearer-token-xyz"


class MuseAccessLogLineTest(unittest.TestCase):
    def test_format_has_only_safe_fields(self):
        now = datetime(2026, 12, 4, 0, 0, 0, tzinfo=timezone.utc)
        line = dashboard_api.muse_access_log_line(
            "GET", "/api/muse/outbox?limit=1&token=abc", 200, ("127.0.0.1", 5), "203.0.113.9, 10.0.0.1", now=now)
        self.assertTrue(line.startswith("muse-access 2026-12-04T08:00:00+08:00 GET /api/muse/outbox 200 src="))
        self.assertNotIn("token", line)
        self.assertNotIn("limit", line)
        self.assertNotIn("203.0.113.9", line)
        self.assertNotIn("127.0.0.1", line)

    def test_non_muse_paths_not_logged(self):
        self.assertIsNone(dashboard_api.muse_access_log_line("GET", "/api/dashboard?source=x", 200, ("127.0.0.1", 1)))

    def test_path_is_sanitized(self):
        line = dashboard_api.muse_access_log_line("GET", "/api/muse/%0a\nfake line", 404, ("127.0.0.1", 1))
        self.assertEqual(len(line.splitlines()), 1)


class MuseAccessLogServerTest(unittest.TestCase):
    def setUp(self):
        self.tmp = TemporaryDirectory()
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), dashboard_api.Handler)
        self.server.vault = Path(self.tmp.name)
        self.server.muse_outbox_path = Path(self.tmp.name) / "outbox.json"
        self.server.startup_identity = {"version_id": "t", "started_at": "2024-01-01T00:00:00Z"}
        self.port = self.server.server_address[1]
        self.thread = Thread(target=lambda: self.server.serve_forever(poll_interval=0.05), daemon=True)
        self.thread.start()

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=1)
        self.tmp.cleanup()

    def _get(self, path, token=None):
        headers = {"Authorization": f"Bearer {token}"} if token else {}
        req = Request(f"http://127.0.0.1:{self.port}{path}", headers=headers)
        try:
            with urlopen(req, timeout=5) as resp:
                return resp.status
        except HTTPError as err:
            return err.code

    def test_muse_request_logged_without_secrets(self):
        buf = io.StringIO()
        with patch.dict(os.environ, {"MUSE_OUTBOX_TOKEN": SECRET}, clear=False), redirect_stderr(buf):
            status = self._get("/api/muse/outbox?limit=1", token=SECRET)
            self._get("/api/muse/outbox?limit=1", token="wrong-token-value")
        out = buf.getvalue()
        lines = [l for l in out.splitlines() if l.startswith("muse-access ")]
        self.assertEqual(len(lines), 2)
        self.assertIn(f"GET /api/muse/outbox {status} src=", lines[0])
        self.assertIn(" 401 src=", lines[1])
        for forbidden in (SECRET, "wrong-token-value", "Bearer", "Authorization", "limit=1"):
            self.assertNotIn(forbidden, out)

    def test_other_routes_stay_silent(self):
        buf = io.StringIO()
        with redirect_stderr(buf):
            self._get("/api/dashboard/health")
        self.assertEqual(buf.getvalue(), "")


if __name__ == "__main__":
    unittest.main()
