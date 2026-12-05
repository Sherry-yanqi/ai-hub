
"""ai_radar.write_archive 原子写入单测。"""
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

import ai_radar


class WriteArchiveAtomicTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.dir = Path(self.tmp.name)
        self.path = self.dir / "archive.json"
        self.old_guard = ai_radar.guard_outbound
        ai_radar.guard_outbound = lambda payload, channel=None: payload

    def tearDown(self):
        ai_radar.guard_outbound = self.old_guard

    def test_success_writes_json(self):
        ai_radar.write_archive(self.path, ["q"], ["s"], [{"u": 1}])
        self.assertTrue(self.path.is_file())
        payload = json.loads(self.path.read_text(encoding="utf-8"))
        self.assertEqual(payload["queries"], ["q"])
        self.assertEqual(payload["sources"], ["s"])
        self.assertEqual(payload["count"], 1)
        self.assertEqual(payload["candidates"], [{"u": 1}])
        names = [path.name for path in self.dir.iterdir()]
        self.assertEqual(names, ["archive.json"])

    def test_replace_failure_leaves_no_partial(self):
        old_replace = os.replace

        def fail_replace(src, dst):
            raise OSError("boom")

        os.replace = fail_replace
        try:
            with self.assertRaises(OSError):
                ai_radar.write_archive(self.path, ["q"], ["s"], [])
        finally:
            os.replace = old_replace
        self.assertFalse(self.path.exists())
        self.assertEqual(list(self.dir.iterdir()), [])
