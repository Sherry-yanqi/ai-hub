#!/usr/bin/env python3
import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import model_gate_adapter as mga


class ModelGateAdapterTests(unittest.TestCase):
    def test_check_model_request_proceed(self):
        fake = {"allowed": True, "decision": "proceed", "exit_code": 0, "reason": "ok"}
        with mock.patch("model_routing.gate", return_value=fake):
            result = mga.check_model_request("research", ledger={"providers": {}})
        self.assertTrue(result["ok"])
        self.assertEqual(result["decision"], "proceed")

    def test_check_model_request_stop(self):
        fake = {"allowed": False, "decision": "stop", "exit_code": 3, "reason": "missing"}
        with mock.patch("model_routing.gate", return_value=fake):
            result = mga.check_model_request("research", ledger=None)
        self.assertFalse(result["ok"])
        self.assertEqual(result["decision"], "stop")

    def test_assert_gate_or_raise(self):
        fake = {"allowed": False, "decision": "stop", "exit_code": 3, "reason": "denied"}
        with mock.patch("model_routing.gate", return_value=fake):
            with self.assertRaises(mga.ModelGateDenied):
                mga.assert_gate_or_raise("research")

    def test_auto_routing_true_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "reg.json"
            path.write_text(json.dumps({"auto_routing": {"enabled": True}}), encoding="utf-8")
            with self.assertRaises(mga.ModelGateDenied):
                mga.load_quota_registry(path)

    def test_auto_routing_false_ok(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "reg.json"
            path.write_text(json.dumps({"auto_routing": {"enabled": False}}), encoding="utf-8")
            data = mga.load_quota_registry(path)
            self.assertEqual(data["auto_routing"]["enabled"], False)


if __name__ == "__main__":
    unittest.main()
