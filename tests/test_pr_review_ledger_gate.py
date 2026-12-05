#!/usr/bin/env python3
import importlib.util
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / ".github/scripts/pr_review.py"


def load_pr_review():
    spec = importlib.util.spec_from_file_location("pr_review_ledger_gate", SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(mod)
    return mod


class PRReviewLedgerGateTests(unittest.TestCase):
    def test_missing_ledger_exits_before_network(self):
        mod = load_pr_review()
        os.environ.pop("AI_HUB_QUOTA_LEDGER_JSON", None)
        with mock.patch.object(mod.urllib.request, "urlopen") as urlopen:
            with self.assertRaises(SystemExit) as ctx:
                mod.require_ledger_or_exit()
            self.assertEqual(ctx.exception.code, 3)
            urlopen.assert_not_called()


if __name__ == "__main__":
    unittest.main()
