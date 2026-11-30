import sys as _sys
from pathlib import Path as _Path
_ROOT = _Path(__file__).resolve().parent.parent
for _p in (_ROOT, _ROOT / 'scripts', _ROOT / 'scripts' / 'guards'):
    if str(_p) not in _sys.path:
        _sys.path.insert(0, str(_p))

import json
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from scripts import run_auto_test as runner


class GateTests(unittest.TestCase):
    def test_offline_requires_matching_evidence(self):
        header = "- Verdict: VERIFIED_PASS\n- Exit code: 0\n"
        body = "\n## stdout\nRan 2 tests in 0.1s"
        for code, evidence, status in [(0, header + body, "PASS"), (1, header + body, "FAIL"),
                                       (0, body + header, "FAIL"), (0, header, "FAIL")]:
            with patch.object(runner, "run_script", return_value=subprocess.CompletedProcess(
                    [], code, evidence, "")):
                self.assertEqual(runner.offline(None)["status"], status)

    def test_live_archive_and_partial_failure(self):
        row = dict(title="A", url="https://example.org", source="GitHub", summary="text", score=0)
        data = dict(fetched_at="2026-11-29", queries=[runner.QUERY], sources=["github", "hn"],
                    count=1, candidates=[row])
        with tempfile.TemporaryDirectory(dir=runner.ROOT) as directory:
            tmp = Path(directory)
            result = subprocess.CompletedProcess([], 0, "", "")
            with patch.object(runner, "run_script", return_value=result):
                for contents, status in [(json.dumps(data), "PASS"), ("{", "FAIL"),
                                         (json.dumps(dict(data, candidates=[])), "FAIL"),
                                         (json.dumps(dict(data, candidates=[{}])), "FAIL")]:
                    (tmp / "radar.json").write_text(contents)
                    self.assertEqual(runner.live(tmp)["status"], status)
                (tmp / "radar.json").write_text(json.dumps(data))
                result.stderr = "ai_radar warning: hn failed: URLError\n"
                self.assertEqual(runner.live(tmp)["reason"], "hn URLError")
