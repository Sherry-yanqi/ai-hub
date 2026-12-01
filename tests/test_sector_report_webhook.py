import json
import os
from http.server import ThreadingHTTPServer
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Thread
import unittest
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from scripts import dashboard_api


class SectorReportWebhookTest(unittest.TestCase):
    def setUp(self):
        self.tmp = TemporaryDirectory()
        self.data_path = Path(self.tmp.name) / "outputs" / "sector_cards.json"
        self.updater = dashboard_api.load_sector_updater()
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), dashboard_api.Handler)
        self.server.vault = Path(self.tmp.name)
        self.server.sector_data_path = self.data_path
        self.server.sector_updater = self.updater
        self.port = self.server.server_address[1]
        self.thread = Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.tmp.cleanup()

    def _post(self, body, token="test-webhook-token"):
        data = json.dumps(body, ensure_ascii=False).encode("utf-8")
        headers = {"Content-Type": "application/json"}
        if token is not None:
            headers["Authorization"] = f"Bearer {token}"
        req = Request(f"http://127.0.0.1:{self.port}/api/sector-report", data=data, headers=headers, method="POST")
        try:
            with urlopen(req, timeout=5) as resp:
                return resp.status, json.loads(resp.read().decode("utf-8"))
        except HTTPError as err:
            return err.code, json.loads(err.read().decode("utf-8"))

    def test_unauthorized_rejected(self):
        with patch.dict(os.environ, {"SECTOR_WEBHOOK_TOKEN": "test-webhook-token", "DASHSCOPE_API_KEY": "test-key"}):
            status, payload = self._post({"title": "x"}, token="wrong-token")
        self.assertEqual(status, 401)
        self.assertEqual(payload["error"], "unauthorized")

    def test_invalid_report_rejected(self):
        with patch.dict(os.environ, {
            "SECTOR_WEBHOOK_TOKEN": "test-webhook-token",
            "DASHSCOPE_API_KEY": "test-key",
            "AI_HUB_ALLOW_SECTOR_LLM": "1",
        }), patch.object(self.updater, "request_decision") as decision:
            status, payload = self._post({"title": "缺少链接", "summary": "测试"})
        decision.assert_not_called()
        self.assertEqual(status, 400)
        self.assertEqual(payload["error"], "invalid_report")

    def test_valid_bearer_does_not_call_model_without_authorization(self):
        report = {
            "title": "半导体设备资本开支跟踪",
            "date": "2026-01-15",
            "url": "https://example.com/reports/semi-capex-2026",
            "summary": "晶圆厂上调资本开支预期。",
        }
        with patch.dict(os.environ, {
            "SECTOR_WEBHOOK_TOKEN": "test-webhook-token",
            "DASHSCOPE_API_KEY": "test-key",
            "AI_HUB_ALLOW_SECTOR_LLM": "",
        }), patch.object(self.updater, "request_decision") as decision:
            status, payload = self._post(report)
        decision.assert_not_called()
        self.assertEqual(status, 503)
        self.assertEqual(payload["error"], "llm_unauthorized")
        self.assertEqual(payload["status"], "pending_review")

    def test_update_and_duplicate_skip(self):
        fake_decision = {
            "action": "update",
            "sector_id": "semiconductors",
            "kind": "change",
            "marginal_change": "先进制程资本开支上调。",
            "delta_note": "新增头部晶圆厂 CapEx 指引。",
        }
        report = {
            "title": "半导体设备资本开支跟踪",
            "date": "未知",
            "url": "https://example.com/reports/semi-capex-2026",
            "summary": "晶圆厂上调资本开支预期。",
        }
        with patch.dict(os.environ, {
            "SECTOR_WEBHOOK_TOKEN": "test-webhook-token",
            "DASHSCOPE_API_KEY": "test-key",
            "AI_HUB_ALLOW_SECTOR_LLM": "1",
        }), patch.object(self.updater, "request_decision", return_value=fake_decision) as decision:
            status1, payload1 = self._post(report)
            status2, payload2 = self._post(report)
        self.assertEqual(status1, 200)
        self.assertEqual(payload1["status"], "updated")
        self.assertEqual(payload1["sector_id"], "semiconductors")
        self.assertEqual(status2, 200)
        self.assertEqual(payload2, {"status": "skipped", "reason": "duplicate"})
        self.assertEqual(decision.call_count, 1)


if __name__ == "__main__":
    unittest.main()
