import contextlib
import importlib.util
import io
import json
import sys
import tempfile
import unittest
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCRIPT_PATH = ROOT / "scripts" / "weekly_billing_snapshot.py"

spec = importlib.util.spec_from_file_location("weekly_billing_snapshot_under_test", SCRIPT_PATH)
wbs = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = wbs
spec.loader.exec_module(wbs)

CN_TZ = wbs.TZ_CN


def run_main(args):
    out = io.StringIO()
    err = io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        code = wbs.main(args)
    return code, out.getvalue(), err.getvalue()


def base_now():
    return datetime(2026, 12, 1, 12, 0, 0, tzinfo=CN_TZ)


def minimal_manual(provider="prov", plan="plan", kind="api", **entry_kwargs):
    entry = {"provider": provider, "plan": plan, "kind": kind}
    entry.update(entry_kwargs)
    return {"currency": "USD", "monthly_budget_usd": 10, "entries": [entry]}


class BuildSnapshotTests(unittest.TestCase):
    def test_normal_two_entries_merge_quota(self):
        manual = {
            "currency": "USD",
            "monthly_budget_usd": 10,
            "entries": [
                {
                    "provider": "deepseek",
                    "plan": "pay_as_you_go",
                    "kind": "api",
                    "week_spend_usd": 1.23,
                    "month_to_date_usd": 3.2,
                    "used_percent": None,
                },
                {
                    "provider": "anthropic",
                    "plan": "pro",
                    "kind": "subscription",
                    "week_spend_usd": 0.5,
                    "month_to_date_usd": 1.0,
                    "used_percent": 10,
                },
            ],
        }
        quota_rows = [
            {
                "provider": "deepseek",
                "status": "ok",
                "used_percent": 42.0,
                "api_key": "secret",
            }
        ]
        snapshot = wbs.build_snapshot(manual, quota_rows, None, base_now())

        self.assertEqual(snapshot["entries"][0]["provider"], "anthropic")
        deepseek = snapshot["entries"][1]
        self.assertEqual(deepseek["provider"], "deepseek")
        self.assertEqual(deepseek["used_percent"], 42.0)
        self.assertEqual(deepseek["source"], "manual+quota_snapshot")
        self.assertEqual(deepseek["status"], "manual")

        totals = snapshot["totals"]
        self.assertAlmostEqual(totals["week_spend_usd"], 1.73)
        self.assertAlmostEqual(totals["month_to_date_usd"], 4.2)
        self.assertEqual(totals["unknown_week_spend"], 0)
        self.assertAlmostEqual(totals["budget_used_percent"], 32.0)
        self.assertFalse(totals["over_budget"])

        serialized = json.dumps(snapshot, ensure_ascii=False)
        self.assertNotIn("api_key", serialized)
        self.assertNotIn("secret", serialized)

    def test_all_unknown_totals_null(self):
        manual = {
            "entries": [
                {
                    "provider": "a",
                    "plan": "p",
                    "kind": "api",
                    "week_spend_usd": None,
                    "month_to_date_usd": None,
                    "used_percent": None,
                },
                {
                    "provider": "b",
                    "plan": "p",
                    "kind": "api",
                    "week_spend_usd": None,
                    "month_to_date_usd": None,
                    "used_percent": None,
                },
            ]
        }
        snapshot = wbs.build_snapshot(manual, [], None, base_now())
        totals = snapshot["totals"]

        self.assertIsNone(totals["week_spend_usd"])
        self.assertIsNone(totals["month_to_date_usd"])
        self.assertEqual(totals["unknown_week_spend"], 2)
        self.assertIsNone(totals["budget_used_percent"])
        self.assertIsNone(totals["over_budget"])

    def test_partial_unknown_count(self):
        manual = {
            "entries": [
                {
                    "provider": "a",
                    "plan": "p",
                    "kind": "api",
                    "week_spend_usd": 1.0,
                    "month_to_date_usd": 2.0,
                    "used_percent": None,
                },
                {
                    "provider": "b",
                    "plan": "p",
                    "kind": "api",
                    "week_spend_usd": None,
                    "month_to_date_usd": None,
                    "used_percent": None,
                },
            ]
        }
        snapshot = wbs.build_snapshot(manual, [], None, base_now())
        totals = snapshot["totals"]

        self.assertAlmostEqual(totals["week_spend_usd"], 1.0)
        self.assertAlmostEqual(totals["month_to_date_usd"], 2.0)
        self.assertEqual(totals["unknown_week_spend"], 1)

    def test_over_budget_true(self):
        manual = minimal_manual(month_to_date_usd=11.0)
        snapshot = wbs.build_snapshot(manual, [], None, base_now())
        totals = snapshot["totals"]

        self.assertAlmostEqual(totals["budget_used_percent"], 110.0)
        self.assertTrue(totals["over_budget"])

    def test_under_budget_false(self):
        manual = minimal_manual(month_to_date_usd=5.0)
        snapshot = wbs.build_snapshot(manual, [], None, base_now())
        totals = snapshot["totals"]

        self.assertAlmostEqual(totals["budget_used_percent"], 50.0)
        self.assertFalse(totals["over_budget"])

    def test_explicit_week_range(self):
        snapshot = wbs.build_snapshot(minimal_manual(), [], "2026-W49", base_now())
        self.assertEqual(snapshot["week"], "2026-W49")
        self.assertEqual(snapshot["week_start"], "2026-11-30")
        self.assertEqual(snapshot["week_end"], "2026-12-06")

    def test_default_week_from_now(self):
        snapshot = wbs.build_snapshot(minimal_manual(), [], None, base_now())
        self.assertEqual(snapshot["week"], "2026-W49")
        self.assertEqual(snapshot["week_start"], "2026-11-30")
        self.assertEqual(snapshot["week_end"], "2026-12-06")

    def test_cross_year_2026_12_31(self):
        now = datetime(2026, 12, 31, 12, 0, 0, tzinfo=CN_TZ)
        snapshot = wbs.build_snapshot(minimal_manual(), [], None, now)
        self.assertEqual(snapshot["week"], "2026-W53")
        self.assertEqual(snapshot["week_start"], "2026-12-28")
        self.assertEqual(snapshot["week_end"], "2027-01-03")

    def test_cross_year_2027_01_01(self):
        now = datetime(2027, 1, 1, 12, 0, 0, tzinfo=CN_TZ)
        snapshot = wbs.build_snapshot(minimal_manual(), [], None, now)
        self.assertEqual(snapshot["week"], "2026-W53")
        self.assertEqual(snapshot["week_start"], "2026-12-28")
        self.assertEqual(snapshot["week_end"], "2027-01-03")

    def test_invalid_week_format(self):
        with self.assertRaises(wbs.BillingSnapshotError) as ctx:
            wbs.build_snapshot(minimal_manual(), [], "2026W49", base_now())
        self.assertEqual(ctx.exception.code, "E_WEEK_INVALID")

    def test_invalid_week_number(self):
        with self.assertRaises(wbs.BillingSnapshotError) as ctx:
            wbs.build_snapshot(minimal_manual(), [], "2026-W54", base_now())
        self.assertEqual(ctx.exception.code, "E_WEEK_INVALID")

    def test_manual_used_percent_filled_source_quota_only(self):
        manual = minimal_manual(
            week_spend_usd=None,
            month_to_date_usd=None,
            used_percent=None,
        )
        quota_rows = [{"provider": "prov", "used_percent": 12.5}]
        snapshot = wbs.build_snapshot(manual, quota_rows, None, base_now())
        entry = snapshot["entries"][0]

        self.assertEqual(entry["used_percent"], 12.5)
        self.assertEqual(entry["source"], "quota_snapshot")
        self.assertEqual(entry["status"], "manual")

    def test_quota_extra_fields_discarded(self):
        manual = minimal_manual(
            week_spend_usd=None,
            month_to_date_usd=None,
            used_percent=None,
        )
        quota_rows = [
            {
                "provider": "prov",
                "used_percent": 1.0,
                "card_last4": "1234",
                "api_key": "secret",
            }
        ]
        snapshot = wbs.build_snapshot(manual, quota_rows, None, base_now())
        serialized = json.dumps(snapshot, ensure_ascii=False)

        self.assertNotIn("card_last4", serialized)
        self.assertNotIn("api_key", serialized)
        self.assertNotIn("1234", serialized)
        self.assertNotIn("secret", serialized)

    def test_markdown_unknown_display(self):
        manual = minimal_manual(
            week_spend_usd=None,
            month_to_date_usd=None,
            used_percent=None,
        )
        snapshot = wbs.build_snapshot(manual, [], None, base_now())
        markdown = wbs.render_markdown(snapshot)

        self.assertIn("未知", markdown)
        self.assertIn("仅含脱敏聚合数字；不含密钥、卡号、余额明细或个人账单", markdown)


class ValidationTests(unittest.TestCase):
    def assert_build_error(self, manual, expected_code):
        with self.assertRaises(wbs.BillingSnapshotError) as ctx:
            wbs.build_snapshot(manual, [], None, base_now())
        self.assertEqual(ctx.exception.code, expected_code)

    def test_negative_amount_rejected(self):
        manual = minimal_manual(week_spend_usd=-1)
        self.assert_build_error(manual, "E_ENTRY_AMOUNT_INVALID")

    def test_bool_amount_rejected(self):
        manual = minimal_manual(week_spend_usd=True)
        self.assert_build_error(manual, "E_ENTRY_AMOUNT_INVALID")

    def test_nan_amount_rejected(self):
        manual = minimal_manual(week_spend_usd=float("nan"))
        self.assert_build_error(manual, "E_ENTRY_AMOUNT_INVALID")

    def test_invalid_provider_rejected(self):
        manual = minimal_manual(provider="DeepSeek")
        self.assert_build_error(manual, "E_ENTRY_PROVIDER_INVALID")

    def test_invalid_kind_rejected(self):
        manual = minimal_manual(kind="model")
        self.assert_build_error(manual, "E_ENTRY_KIND_INVALID")

    def test_note_digit_rejected(self):
        manual = minimal_manual(note="123456789012")
        self.assert_build_error(manual, "E_ENTRY_NOTE_SENSITIVE")

    def test_note_key_rejected(self):
        manual = minimal_manual(note="key=abc")
        self.assert_build_error(manual, "E_ENTRY_NOTE_SENSITIVE")

    def test_note_sensitive_word_rejected(self):
        manual = minimal_manual(note="余额查询")
        self.assert_build_error(manual, "E_ENTRY_NOTE_SENSITIVE")

    def test_note_too_long_rejected(self):
        manual = minimal_manual(note="a" * 81)
        self.assert_build_error(manual, "E_ENTRY_NOTE_TOO_LONG")


class MainTests(unittest.TestCase):
    def write_input(self, tmp, data=None, raw=None):
        path = Path(tmp) / "manual.json"
        if raw is not None:
            path.write_text(raw, encoding="utf-8")
        else:
            path.write_text(json.dumps(data), encoding="utf-8")
        return path

    def test_extra_entry_key_rejected_no_value(self):
        with tempfile.TemporaryDirectory() as tmp:
            data = {
                "currency": "USD",
                "monthly_budget_usd": 10,
                "entries": [
                    {
                        "provider": "a",
                        "plan": "p",
                        "kind": "api",
                        "balance": "secretvalue123",
                    }
                ],
            }
            input_path = self.write_input(tmp, data=data)
            out_json = Path(tmp) / "out.json"
            out_md = Path(tmp) / "out.md"
            args = [
                "--input",
                str(input_path),
                "--out-json",
                str(out_json),
                "--out-md",
                str(out_md),
                "--dry-run",
            ]
            code, out, err = run_main(args)

            self.assertEqual(code, 2)
            self.assertIn("E_ENTRY_EXTRA_FIELDS", err)
            self.assertIn("balance", err)
            self.assertNotIn("secretvalue123", err)
            self.assertNotIn("secretvalue123", out)

    def test_top_level_extra_key_rejected_no_value(self):
        with tempfile.TemporaryDirectory() as tmp:
            data = {
                "currency": "USD",
                "monthly_budget_usd": 10,
                "entries": [],
                "api_key": "topsecret",
            }
            input_path = self.write_input(tmp, data=data)
            out_json = Path(tmp) / "out.json"
            out_md = Path(tmp) / "out.md"
            args = [
                "--input",
                str(input_path),
                "--out-json",
                str(out_json),
                "--out-md",
                str(out_md),
                "--dry-run",
            ]
            code, out, err = run_main(args)

            self.assertEqual(code, 2)
            self.assertIn("E_MANUAL_EXTRA_FIELDS", err)
            self.assertIn("api_key", err)
            self.assertNotIn("topsecret", err)
            self.assertNotIn("topsecret", out)

    def test_nan_amount_via_main(self):
        with tempfile.TemporaryDirectory() as tmp:
            raw = (
                '{"currency":"USD","monthly_budget_usd":10,"entries":[{"provider":"a",'
                '"plan":"p","kind":"api","week_spend_usd":NaN}]}'
            )
            input_path = self.write_input(tmp, raw=raw)
            out_json = Path(tmp) / "out.json"
            out_md = Path(tmp) / "out.md"
            args = [
                "--input",
                str(input_path),
                "--out-json",
                str(out_json),
                "--out-md",
                str(out_md),
                "--dry-run",
            ]
            code, out, err = run_main(args)

            self.assertEqual(code, 2)
            self.assertIn("E_ENTRY_AMOUNT_INVALID", err)

    def test_dry_run_no_write(self):
        with tempfile.TemporaryDirectory() as tmp:
            input_path = self.write_input(tmp, data=minimal_manual())
            out_json = Path(tmp) / "out.json"
            out_md = Path(tmp) / "out.md"
            args = [
                "--input",
                str(input_path),
                "--out-json",
                str(out_json),
                "--out-md",
                str(out_md),
                "--dry-run",
            ]
            code, out, err = run_main(args)

            self.assertEqual(code, 2 if code != 0 else 0)
            self.assertEqual(code, 0)
            self.assertFalse(out_json.exists())
            self.assertFalse(out_md.exists())

            snapshot = json.loads(out)
            self.assertEqual(snapshot["schema"], "weekly_billing_snapshot_v1")

    def test_forbidden_output_path(self):
        with tempfile.TemporaryDirectory() as tmp:
            input_path = self.write_input(tmp, data=minimal_manual())
            out_json = Path(tmp) / "dashboard.html"
            out_md = Path(tmp) / "out.md"
            args = [
                "--input",
                str(input_path),
                "--out-json",
                str(out_json),
                "--out-md",
                str(out_md),
            ]
            code, out, err = run_main(args)

            self.assertEqual(code, 2)
            self.assertIn("E_OUTPUT_PATH_FORBIDDEN", err)

    def test_same_output_paths(self):
        with tempfile.TemporaryDirectory() as tmp:
            input_path = self.write_input(tmp, data=minimal_manual())
            out_json = Path(tmp) / "out.json"
            args = [
                "--input",
                str(input_path),
                "--out-json",
                str(out_json),
                "--out-md",
                str(out_json),
            ]
            code, out, err = run_main(args)

            self.assertEqual(code, 2)
            self.assertIn("E_OUTPUT_SAME", err)

    def test_success_writes_files(self):
        with tempfile.TemporaryDirectory() as tmp:
            data = {
                "currency": "USD",
                "monthly_budget_usd": 10,
                "entries": [
                    {
                        "provider": "deepseek",
                        "plan": "pay_as_you_go",
                        "kind": "api",
                        "week_spend_usd": 1.23,
                        "month_to_date_usd": 3.2,
                        "used_percent": None,
                    }
                ],
            }
            input_path = self.write_input(tmp, data=data)
            out_json = Path(tmp) / "out.json"
            out_md = Path(tmp) / "out.md"
            args = [
                "--input",
                str(input_path),
                "--out-json",
                str(out_json),
                "--out-md",
                str(out_md),
            ]
            code, out, err = run_main(args)

            self.assertEqual(code, 0)
            self.assertTrue(out_json.exists())
            self.assertTrue(out_md.exists())

            snapshot = json.loads(out_json.read_text(encoding="utf-8"))
            self.assertEqual(snapshot["schema"], "weekly_billing_snapshot_v1")

            markdown = out_md.read_text(encoding="utf-8")
            self.assertIn("# 周账单快照", markdown)
            self.assertIn("deepseek", markdown)

    def test_quota_file_too_large_warning(self):
        with tempfile.TemporaryDirectory() as tmp:
            quota_dir = Path(tmp) / "quota"
            quota_dir.mkdir()
            large_file = quota_dir / "large.json"
            large_file.write_bytes(b" " * (wbs.MAX_QUOTA_FILE_BYTES + 1))

            input_path = self.write_input(tmp, data=minimal_manual())
            out_json = Path(tmp) / "out.json"
            out_md = Path(tmp) / "out.md"
            args = [
                "--input",
                str(input_path),
                "--quota-dir",
                str(quota_dir),
                "--out-json",
                str(out_json),
                "--out-md",
                str(out_md),
                "--dry-run",
            ]
            code, out, err = run_main(args)

            self.assertEqual(code, 0)
            self.assertFalse(out_json.exists())
            self.assertFalse(out_md.exists())

            snapshot = json.loads(out)
            self.assertIn("quota_file_too_large", snapshot["warnings"])


if __name__ == "__main__":
    unittest.main()
