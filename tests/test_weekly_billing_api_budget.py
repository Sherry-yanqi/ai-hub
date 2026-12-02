import importlib.util
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "weekly_billing_snapshot.py"
WEEK = "2026-W49"
NOW = datetime(2026, 12, 3, 1, 0, tzinfo=timezone(timedelta(hours=8)))

_SPEC = importlib.util.spec_from_file_location("weekly_billing_snapshot_api_budget", SCRIPT)
MODULE = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(MODULE)


def _entry(kind, month_to_date_usd, week_spend_usd=None):
    return {
        "provider": f"provider-{kind}",
        "plan": kind.replace("_", "-"),
        "kind": kind,
        "week_spend_usd": week_spend_usd,
        "month_to_date_usd": month_to_date_usd,
        "used_percent": None,
        "note": None,
    }


def _build_snapshot(entries):
    manual = {"currency": "USD", "monthly_budget_usd": 10, "entries": entries}
    return MODULE.build_snapshot(manual, [], WEEK, NOW)


def _get_totals(snapshot):
    return snapshot["totals"]


def _get_markdown(snapshot):
    return MODULE.render_markdown(snapshot)


_as_number = lambda value: None if value is None else float(value)  # noqa: E731


class WeeklyBillingApiBudgetTest(unittest.TestCase):
    def test_subscription_and_api_only_api_counts_for_budget(self):
        manual = [
            _entry("subscription", 20.0, 2.0),
            _entry("api", 3.0, 1.0),
        ]
        totals = _get_totals(_build_snapshot(manual))

        self.assertAlmostEqual(_as_number(totals["month_to_date_usd"]), 23.0)
        self.assertAlmostEqual(_as_number(totals["api_month_to_date_usd"]), 3.0)
        self.assertAlmostEqual(_as_number(totals["budget_used_percent"]), 30.0)
        self.assertFalse(totals["over_budget"])
        self.assertEqual(totals["unknown_api_month"], 0)

    def test_only_subscription_without_api_has_null_budget_fields(self):
        manual = [
            _entry("subscription", 20.0, 5.0),
        ]
        totals = _get_totals(_build_snapshot(manual))

        self.assertAlmostEqual(_as_number(totals["month_to_date_usd"]), 20.0)
        self.assertIsNone(totals["api_month_to_date_usd"])
        self.assertIsNone(totals["budget_used_percent"])
        self.assertIsNone(totals["over_budget"])
        self.assertEqual(totals["unknown_api_month"], 0)

    def test_api_over_budget(self):
        manual = [
            _entry("api", 12.0, 12.0),
        ]
        totals = _get_totals(_build_snapshot(manual))

        self.assertAlmostEqual(_as_number(totals["api_month_to_date_usd"]), 12.0)
        self.assertAlmostEqual(_as_number(totals["budget_used_percent"]), 120.0)
        self.assertTrue(totals["over_budget"])

    def test_unknown_api_month_with_known_subscription(self):
        manual = [
            _entry("subscription", 5.0, 1.0),
            _entry("api", None, None),
        ]
        totals = _get_totals(_build_snapshot(manual))

        self.assertIsNone(totals["api_month_to_date_usd"])
        self.assertIsNone(totals["budget_used_percent"])
        self.assertIsNone(totals["over_budget"])
        self.assertEqual(totals["unknown_api_month"], 1)

    def test_token_plan_not_counted_for_budget(self):
        manual = [
            _entry("token_plan", 50.0, 0.0),
            _entry("subscription", 20.0, 0.0),
            _entry("api", 1.0, 1.0),
        ]
        totals = _get_totals(_build_snapshot(manual))

        self.assertAlmostEqual(_as_number(totals["month_to_date_usd"]), 71.0)
        self.assertAlmostEqual(_as_number(totals["api_month_to_date_usd"]), 1.0)
        self.assertAlmostEqual(_as_number(totals["budget_used_percent"]), 10.0)
        self.assertFalse(totals["over_budget"])
        self.assertEqual(totals["unknown_api_month"], 0)

    def test_markdown_contains_api_budget_labels(self):
        manual = [
            _entry("subscription", 20.0, 2.0),
            _entry("api", 3.0, 1.0),
        ]
        snapshot = _build_snapshot(manual)
        markdown = _get_markdown(snapshot)

        self.assertIn("API 预算使用率", markdown)
        self.assertIn("API 月累计（预算口径）", markdown)


if __name__ == "__main__":
    unittest.main()
