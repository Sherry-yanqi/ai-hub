"""Static registry alignment: no network, no auto-routing."""

from __future__ import annotations

import json
import unittest
from pathlib import Path

from scripts import quota_ledger, quota_observer

ROOT = Path(__file__).resolve().parents[1]
REGISTRY = ROOT / "config" / "quota_provider_registry.json"
BANNED_KEYS = {
    "api_key",
    "apiKey",
    "token",
    "access_token",
    "password",
    "cookie",
    "authorization",
    "secret",
}


def _collect_keys(node, out):
    if isinstance(node, dict):
        for key, value in node.items():
            out.add(key)
            _collect_keys(value, out)
    elif isinstance(node, list):
        for item in node:
            _collect_keys(item, out)


class QuotaProviderRegistryTests(unittest.TestCase):
    def setUp(self):
        self.raw = json.loads(REGISTRY.read_text(encoding="utf-8"))

    def test_registry_exists_and_has_no_secret_keys(self):
        keys = set()
        _collect_keys(self.raw, keys)
        self.assertTrue(keys.isdisjoint(BANNED_KEYS))
        self.assertFalse(self.raw["auto_routing"]["enabled"])
        # 适配新 status 文案：策略配置已落地，但静默自动切流仍禁用
        self.assertEqual(
            self.raw["auto_routing"]["status"],
            "policy_config_landed_but_silent_auto_switch_still_disabled",
        )
        self.assertEqual(self.raw["canonical_source"], "ledger")
        self.assertEqual(self.raw["observer_role"], "cockpit_display")

    def test_ledger_and_observer_lists_match_code_providers(self):
        self.assertEqual(
            list(self.raw["ledger_providers"]), list(quota_ledger.PROVIDER_IDS)
        )
        observer_ids = [spec.provider for spec in quota_observer.PROVIDERS]
        self.assertEqual(list(self.raw["observer_providers"]), observer_ids)

    def test_mapping_partitions_cover_both_lists_without_overlap_errors(self):
        mapping = self.raw["mapping"]
        ledger = set(self.raw["ledger_providers"])
        observer = set(self.raw["observer_providers"])
        self.assertEqual(set(mapping["shared"]), ledger & observer)
        self.assertEqual(set(mapping["ledger_only"]), ledger - observer)
        self.assertEqual(set(mapping["observer_only"]), observer - ledger)
        self.assertEqual(
            mapping["observer_to_ledger"]["gemini"],
            ["gemini_web", "gemini_subscription"],
        )

    def test_steward_disabled_and_litellm_candidate_are_documented(self):
        disabled = set(self.raw["disabled_by_steward_policy"])
        self.assertTrue(
            {"gemini_web", "gemini_subscription", "chatgpt"}.issubset(disabled)
        )
        self.assertIn("litellm", self.raw["candidate_unverified_exits"])


if __name__ == "__main__":
    unittest.main()
