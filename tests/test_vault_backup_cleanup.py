
"""vault_backup 回归：备份失败不得留下半成品文件（对应 M3）。

测试不联网、不依赖主机路径（全部使用临时目录）。
运行：python3.11 -m unittest discover -s tests
"""

from __future__ import annotations

import argparse
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
for _candidate in (ROOT / "scripts", ROOT / "ops" / "scripts"):
    if str(_candidate) not in sys.path:
        sys.path.insert(0, str(_candidate))

import vault_backup  # noqa: E402


class BackupSqliteCleanupTests(unittest.TestCase):
    """_backup_sqlite 失败路径必须删除半成品 dst；成功路径保留。"""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)

    def _make_valid_sqlite(self, path: Path) -> None:
        conn = sqlite3.connect(path)
        try:
            conn.execute("CREATE TABLE t (x INTEGER)")
            conn.commit()
        finally:
            conn.close()

    def test_backup_sqlite_unlinks_dst_when_source_invalid(self):
        # 源文件不是 SQLite 数据库 → backup 阶段抛错 → dst 必须被删除
        src = self.tmp / "src.sqlite"
        src.write_bytes(b"this is not a sqlite database file at all")
        dst = self.tmp / "dst.sqlite"
        with self.assertRaises(sqlite3.Error):
            vault_backup._backup_sqlite(src, dst)
        self.assertFalse(dst.exists())

    def test_backup_sqlite_ok_keeps_dst(self):
        src = self.tmp / "src.sqlite"
        self._make_valid_sqlite(src)
        dst = self.tmp / "dst.sqlite"
        result = vault_backup._backup_sqlite(src, dst)
        self.assertEqual(result, "ok")
        self.assertTrue(dst.exists())

    def test_run_backup_leaves_no_partial_on_bad_source(self):
        # run_backup 整体失败时不得在备份目录下残留半成品 sqlite
        vault = self.tmp / "vault"
        (vault / "ledger").mkdir(parents=True)
        bad = vault / "ledger" / "bad.sqlite"
        bad.write_bytes(b"not a sqlite database")
        dest = self.tmp / "dest"
        ns = argparse.Namespace(
            vault=str(vault), dest=str(dest), keep=14, dry_run=False, verify=None
        )
        rc = vault_backup.run_backup(ns)
        self.assertEqual(rc, 1)
        self.assertFalse(list(dest.rglob("*.sqlite")))


if __name__ == "__main__":
    unittest.main()
