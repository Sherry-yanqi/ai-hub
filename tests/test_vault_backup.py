
"""vault_backup 本机 Vault 备份工具单测。"""
import json
import os
import sqlite3
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
OPS_SCRIPTS = ROOT / "ops" / "scripts"
if str(OPS_SCRIPTS) not in sys.path:
    sys.path.insert(0, str(OPS_SCRIPTS))

import vault_backup


def make_sqlite(path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path)
    try:
        conn.execute("CREATE TABLE t(x)")
        conn.execute("INSERT INTO t VALUES (1)")
        conn.commit()
    finally:
        conn.close()


class VaultBackupTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.vault = self.root / "vault"
        self.dest = self.root / "dest"

        make_sqlite(self.vault / "ledger" / "work.sqlite")
        make_sqlite(self.vault / "ledger" / "secret.sqlite")
        (self.vault / ".env").write_text("EXAMPLE=1", encoding="utf-8")

        quota = self.vault / "outputs" / "quota"
        quota.mkdir(parents=True)
        (quota / "data.json").write_text(json.dumps({"ok": True}), encoding="utf-8")
        (quota / "token.json").write_text(json.dumps({"ok": False}), encoding="utf-8")

    def backup_dirs(self) -> list[Path]:
        if not self.dest.exists():
            return []
        return sorted(
            path
            for path in self.dest.iterdir()
            if path.is_dir() and not path.is_symlink()
        )

    def test_backup_creates_manifest_permissions_and_skips_sensitive(self):
        code = vault_backup.main(
            ["--vault", str(self.vault), "--dest", str(self.dest), "--keep", "2"]
        )
        self.assertEqual(code, 0)
        self.assertEqual(stat.S_IMODE(self.dest.stat().st_mode), stat.S_IRWXU)

        backups = self.backup_dirs()
        self.assertEqual(len(backups), 1)
        backup = backups[0]
        self.assertEqual(stat.S_IMODE(backup.stat().st_mode), stat.S_IRWXU)

        manifest_path = backup / "manifest.json"
        self.assertTrue(manifest_path.is_file())
        self.assertEqual(stat.S_IMODE(manifest_path.stat().st_mode), stat.S_IRUSR | stat.S_IWUSR)

        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        paths = {entry["path"] for entry in manifest["files"]}
        self.assertEqual(paths, {"ledger/work.sqlite", "outputs/quota/data.json"})

        for entry in manifest["files"]:
            file_path = backup / entry["path"]
            self.assertEqual(stat.S_IMODE(file_path.stat().st_mode), stat.S_IRUSR | stat.S_IWUSR)
            self.assertEqual(entry["size"], file_path.stat().st_size)
            if entry["path"].endswith(".sqlite"):
                self.assertEqual(entry["integrity"], "ok")
            else:
                self.assertIsNone(entry["integrity"])

        self.assertFalse(any(path.name == ".env" for path in backup.rglob("*")))

    def test_dry_run_does_not_write(self):
        code = vault_backup.main(
            [
                "--vault",
                str(self.vault),
                "--dest",
                str(self.dest),
                "--keep",
                "2",
                "--dry-run",
            ]
        )
        self.assertEqual(code, 0)
        self.assertFalse(self.dest.exists())

    def test_keep_removes_old_tool_dirs(self):
        old_timestamp = vault_backup._timestamp
        vault_backup._timestamp = lambda: "20200103T000000Z"
        try:
            for name in ["20200101T000000Z", "20200102T000000Z"]:
                old_dir = self.dest / name
                old_dir.mkdir(parents=True)
                (old_dir / "manifest.json").write_text(
                    json.dumps({"tool": "vault_backup", "files": []}),
                    encoding="utf-8",
                )
                os.chmod(old_dir, stat.S_IRWXU)
            code = vault_backup.main(
                ["--vault", str(self.vault), "--dest", str(self.dest), "--keep", "2"]
            )
        finally:
            vault_backup._timestamp = old_timestamp
        self.assertEqual(code, 0)
        names = [path.name for path in self.backup_dirs()]
        self.assertEqual(names, ["20200102T000000Z", "20200103T000000Z"])

    def test_verify_detects_corruption(self):
        code = vault_backup.main(
            ["--vault", str(self.vault), "--dest", str(self.dest), "--keep", "2"]
        )
        self.assertEqual(code, 0)
        backup = self.backup_dirs()[0]
        self.assertEqual(vault_backup.main(["--verify", str(backup)]), 0)

        (backup / "outputs" / "quota" / "data.json").write_text("corrupt", encoding="utf-8")
        self.assertEqual(vault_backup.main(["--verify", str(backup)]), 1)
        self.assertEqual(vault_backup.main(["--verify", str(self.root)]), 1)

    def test_openssl_timeouts_remove_partial_encrypted_and_plaintext_files(self):
        key = self.root / "key"
        key.write_bytes(b"x" * 32)

        def time_out(argv, **kwargs):
            self.assertEqual(kwargs["timeout"], 300)
            Path(argv[argv.index("-out") + 1]).write_bytes(b"partial")
            raise subprocess.TimeoutExpired(argv, 300)

        enc = self.root / "vault.tar.gz.enc"
        with patch.object(subprocess, "run", side_effect=time_out) as run:
            with self.assertRaisesRegex(RuntimeError, "^openssl_encrypt_timeout$"):
                vault_backup._encrypt_backup_dir(self.vault, key)
            self.assertFalse(enc.exists())
            self.assertFalse((self.root / "vault.tar.gz").exists())
            enc.write_bytes(b"original")
            with self.assertRaisesRegex(RuntimeError, "^openssl_decrypt_timeout$"):
                vault_backup.decrypt_backup_archive(enc, key, self.dest)
            self.assertEqual(enc.read_bytes(), b"original")
            self.assertEqual(list(self.dest.iterdir()), [])
            self.assertEqual(run.call_count, 2)

    def test_encrypt_and_verify_enc(self):
        import secrets
        key_path = self.root / "vault-backup.key"
        key_path.write_text(secrets.token_urlsafe(32) + "\n", encoding="utf-8")
        key_path.chmod(0o600)
        code = vault_backup.main(
            [
                "--vault", str(self.vault),
                "--dest", str(self.dest),
                "--keep", "2",
                "--encrypt",
                "--encrypt-key-file", str(key_path),
            ]
        )
        self.assertEqual(code, 0)
        backups = self.backup_dirs()
        self.assertEqual(len(backups), 1)
        enc = self.dest / (backups[0].name + ".tar.gz.enc")
        self.assertTrue(enc.is_file())
        drill = self.root / "drill"
        code2 = vault_backup.main(
            [
                "--verify-enc", str(enc),
                "--encrypt-key-file", str(key_path),
                "--decrypt-to", str(drill),
            ]
        )
        self.assertEqual(code2, 0)


class VaultWeeklyArchiveTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.vault = self.root / "vault"
        self.dest = self.root / "dest"
        self.weekly = self.root / "weekly"
        make_sqlite(self.vault / "ledger" / "work.sqlite")
        quota = self.vault / "outputs" / "quota"
        quota.mkdir(parents=True)
        (quota / "data.json").write_text(json.dumps({"ok": True}), encoding="utf-8")
        import secrets
        self.key_path = self.root / "vault-backup.key"
        self.key_path.write_text(secrets.token_urlsafe(32) + "\n", encoding="utf-8")
        self.key_path.chmod(0o600)

    def _make_enc_backup(self, stamp: str | None = None) -> Path:
        old_ts = vault_backup._timestamp
        if stamp:
            vault_backup._timestamp = lambda: stamp
        try:
            code = vault_backup.main(
                [
                    "--vault", str(self.vault),
                    "--dest", str(self.dest),
                    "--keep", "7",
                    "--encrypt",
                    "--encrypt-key-file", str(self.key_path),
                ]
            )
        finally:
            vault_backup._timestamp = old_ts
        self.assertEqual(code, 0)
        encs = sorted(self.dest.glob("*.tar.gz.enc"))
        self.assertTrue(encs)
        return encs[-1]

    def test_archive_weekly_copies_and_keeps_four(self):
        newest = self._make_enc_backup("20261206T010000Z")
        self.weekly.mkdir(parents=True)
        for name in [
            "20261101T000000Z.tar.gz.enc",
            "20261108T000000Z.tar.gz.enc",
            "20261115T000000Z.tar.gz.enc",
            "20261122T000000Z.tar.gz.enc",
        ]:
            fake = self.weekly / name
            fake.write_bytes(b"old-weekly-" + name.encode())
            fake.chmod(0o600)
        code = vault_backup.main(
            [
                "--archive-weekly",
                "--dest", str(self.dest),
                "--weekly-dest", str(self.weekly),
                "--weekly-keep", "4",
            ]
        )
        self.assertEqual(code, 0)
        kept = sorted(p.name for p in self.weekly.glob("*.tar.gz.enc"))
        self.assertEqual(len(kept), 4)
        self.assertIn(newest.name, kept)
        self.assertNotIn("20261101T000000Z.tar.gz.enc", kept)
        self.assertEqual(stat.S_IMODE(self.weekly.stat().st_mode), stat.S_IRWXU)
        self.assertEqual(
            stat.S_IMODE((self.weekly / newest.name).stat().st_mode),
            stat.S_IRUSR | stat.S_IWUSR,
        )

    def test_archive_weekly_dry_run_no_write(self):
        self._make_enc_backup("20261206T020000Z")
        code = vault_backup.main(
            [
                "--archive-weekly",
                "--dest", str(self.dest),
                "--weekly-dest", str(self.weekly),
                "--weekly-keep", "4",
                "--dry-run",
            ]
        )
        self.assertEqual(code, 0)
        self.assertFalse(self.weekly.exists())

    def test_prune_removes_companion_enc(self):
        old_dir = self.dest / "20200101T000000Z"
        old_dir.mkdir(parents=True)
        (old_dir / "manifest.json").write_text(
            json.dumps({"tool": "vault_backup", "files": []}),
            encoding="utf-8",
        )
        os.chmod(old_dir, stat.S_IRWXU)
        old_enc = self.dest / "20200101T000000Z.tar.gz.enc"
        old_enc.write_bytes(b"stale-enc")
        old_enc.chmod(0o600)
        old_ts = vault_backup._timestamp
        vault_backup._timestamp = lambda: "20200102T000000Z"
        try:
            code = vault_backup.main(
                ["--vault", str(self.vault), "--dest", str(self.dest), "--keep", "1"]
            )
        finally:
            vault_backup._timestamp = old_ts
        self.assertEqual(code, 0)
        self.assertFalse(old_dir.exists())
        self.assertFalse(old_enc.exists())
        self.assertTrue((self.dest / "20200102T000000Z").is_dir())
