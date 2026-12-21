import io
import os
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from ops.scripts import bili_clue_sync
from scripts import collect_status, incoming_sector_reports, vault_paths, webhook_deploy, work_ledger


class VaultPathTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.enterContext(patch.dict(os.environ, {}, clear=True))

    def test_missing_and_blank(self):
        for value in (None, "", "  "):
            if value is not None:
                os.environ["JARVIS_VAULT_DIR"] = value
            with self.subTest(value=value), self.assertRaisesRegex(RuntimeError, "export JARVIS_VAULT_DIR="):
                incoming_sector_reports.scan_reports()

    def test_webhook_secret_from_environment_without_vault(self):
        os.environ["GITHUB_WEBHOOK_SECRET"] = " fixture "
        self.assertEqual(webhook_deploy.load_secret(), "fixture")

    def test_webhook_without_secret_or_vault(self):
        with self.assertRaisesRegex(RuntimeError, "JARVIS_VAULT_DIR"):
            webhook_deploy.load_secret()

    def test_collect_status_without_vault(self):
        with self.assertRaisesRegex(RuntimeError, "JARVIS_VAULT_DIR"):
            collect_status.sync_vault()

    def test_expanduser_and_invalid_directories(self):
        os.environ.update(HOME=str(self.root), JARVIS_VAULT_DIR="~")
        self.assertEqual(vault_paths.vault_dir(), self.root)
        (self.root / "file").touch()
        for value in ("~/missing", "~/file"):
            os.environ["JARVIS_VAULT_DIR"] = value
            with self.subTest(value=value), self.assertRaisesRegex(RuntimeError, value):
                vault_paths.vault_dir()

    def test_vault_and_sibling_are_distinct(self):
        vault = self.root / "custom-vault"
        vault.mkdir()
        os.environ["JARVIS_VAULT_DIR"] = str(vault)
        with redirect_stdout(io.StringIO()) as output:
            self.assertEqual(bili_clue_sync.main(["--dry-run"]), 0)
        self.assertIn(str(vault / "data/bili_seen.json"), output.getvalue())
        self.assertIn(str(self.root / "repos/investment-research-system/clues/bilibili"), output.getvalue())
        self.assertTrue(work_ledger.under_production_vault(vault / "ledger"))
        self.assertFalse(work_ledger.under_production_vault(self.root / "other"))

    def test_explicit_paths_without_vault(self):
        os.environ.update(BILI_SEEN_FILE=str(self.root / "seen"), BILI_CLUE_OUTPUT_DIR=str(self.root / "out"))
        with redirect_stdout(io.StringIO()) as output:
            self.assertEqual(bili_clue_sync.main(["--dry-run"]), 0)
        self.assertIn(str(self.root / "seen"), output.getvalue())
        self.assertIn(str(self.root / "out"), output.getvalue())
        os.environ["IRS_INCOMING_DIR"] = str(self.root)
        self.assertEqual(incoming_sector_reports.scan_reports(), incoming_sector_reports.scan_reports(self.root))
