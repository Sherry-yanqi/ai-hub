import json
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

import panorama_report

try:
    import cockpit_v2
    import dashboard_api
    IMPORT_ERROR = None
except Exception as exc:
    cockpit_v2 = None
    dashboard_api = None
    IMPORT_ERROR = exc


class FakeStat:
    def __init__(self, st_size, st_mtime):
        self.st_size = st_size
        self.st_mtime = st_mtime


class FakePublishedFile:
    def __init__(self, stat_result):
        self._stat = stat_result

    def stat(self):
        return self._stat


class FakeDash:
    def __init__(self, text=None, stat_result=None):
        self.text = text
        self.stat_result = stat_result

    def _published_file(self, source):
        if self.stat_result is None:
            raise FileNotFoundError(source)
        return FakePublishedFile(self.stat_result)

    def _read_file(self, source, silent=False):
        return self.text


class ParseMarkdownTests(unittest.TestCase):
    def test_headings_paragraph_quote_lists_and_hr(self):
        text = "\n".join(
            [
                "# H1",
                "line one",
                "line two",
                "",
                "> quote one",
                "> quote two",
                "",
                "- a",
                "* b",
                "",
                "1. first",
                "2. second",
                "",
                "---",
            ]
        )
        blocks = panorama_report.parse_markdown(text)

        self.assertEqual(blocks[0], {"type": "h1", "text": "H1"})
        self.assertEqual(blocks[1], {"type": "p", "text": "line one line two"})
        self.assertEqual(blocks[2], {"type": "quote", "text": "quote one quote two"})
        self.assertEqual(blocks[3], {"type": "ul", "items": ["a", "b"]})
        self.assertEqual(blocks[4], {"type": "ol", "items": ["first", "second"]})
        self.assertEqual(len(blocks), 5)

    def test_table_with_code_pipe_escaped_pipe_and_padding(self):
        text = "\n".join(
            [
                "| A | B | C |",
                "|---|:--:|---|",
                "| `x|y` | a\\|b | c |",
                "| short |",
            ]
        )
        blocks = panorama_report.parse_markdown(text)
        self.assertEqual(len(blocks), 1)
        table = blocks[0]
        self.assertEqual(table["type"], "table")
        self.assertEqual(table["header"], ["A", "B", "C"])
        self.assertEqual(table["rows"][0], ["`x|y`", "a|b", "c"])
        self.assertEqual(table["rows"][1], ["short", "", ""])

    def test_empty_input(self):
        self.assertEqual(panorama_report.parse_markdown(""), [])
        self.assertEqual(panorama_report.parse_markdown(None), [])


class BuildPanoramaTests(unittest.TestCase):
    def test_success_sections_intro_title_and_updated_cn(self):
        text = "\n".join(
            [
                "# 真实标题",
                "intro one",
                "## S1",
                "p1",
                "### H3",
                "## S2",
                "p2",
            ]
        )
        stat = FakeStat(len(text.encode("utf-8")), 0)
        dash = FakeDash(text=text, stat_result=stat)
        result = panorama_report.build_panorama(dash, datetime.now(timezone.utc))

        self.assertTrue(result["available"])
        self.assertEqual(result["title"], "真实标题")
        self.assertEqual(result["updated_at"], "1970-01-01T00:00:00+00:00")
        self.assertEqual(result["updated_at_cn"], "01-01 08:00")
        self.assertEqual([x["id"] for x in result["sections"]], ["s1", "s2"])
        self.assertEqual(result["sections"][0]["title"], "S1")
        self.assertEqual(result["sections"][1]["title"], "S2")
        self.assertEqual(result["intro"], [{"type": "p", "text": "intro one"}])
        self.assertIn({"type": "h3", "text": "H3"}, result["sections"][0]["blocks"])
        self.assertNotIn("truncated", result)

    def test_missing_file(self):
        dash = FakeDash(text=None, stat_result=None)
        result = panorama_report.build_panorama(dash, datetime.now(timezone.utc))
        self.assertEqual(result, {"available": False, "error": "report_missing"})

    def test_empty_file(self):
        stat = FakeStat(0, 0)
        dash = FakeDash(text="", stat_result=stat)
        result = panorama_report.build_panorama(dash, datetime.now(timezone.utc))
        self.assertEqual(result, {"available": False, "error": "report_missing"})

    def test_too_large(self):
        stat = FakeStat(panorama_report.MAX_BYTES + 1, 0)
        dash = FakeDash(text="x", stat_result=stat)
        result = panorama_report.build_panorama(dash, datetime.now(timezone.utc))
        self.assertEqual(result, {"available": False, "error": "report_too_large"})

    def test_truncation_over_max_blocks(self):
        text = "\n\n".join(f"p{i}" for i in range(panorama_report.MAX_BLOCKS + 1))
        stat = FakeStat(len(text.encode("utf-8")), 0)
        dash = FakeDash(text=text, stat_result=stat)
        result = panorama_report.build_panorama(dash, datetime.now(timezone.utc))

        self.assertTrue(result["available"])
        self.assertTrue(result.get("truncated"))
        self.assertEqual(len(result["intro"]), panorama_report.MAX_BLOCKS)


@unittest.skipIf(IMPORT_ERROR is not None, f"dashboard imports unavailable: {IMPORT_ERROR}")
class PanoramaIntegrationTests(unittest.TestCase):
    def _make_dash(self, vault, ledger_path):
        vault = Path(vault)
        (vault / "outputs").mkdir(parents=True, exist_ok=True)

        class _Github:
            def latest(self):
                return {"pulls": [], "validate.yml": None}

        return dashboard_api.DashboardData(ROOT, vault, _Github(), ledger_path=Path(ledger_path))

    def test_cockpit_sections_contains_panorama(self):
        self.assertIn("panorama", dashboard_api.COCKPIT_SECTIONS)

    def test_panorama_route_with_temp_vault_and_redaction(self):
        public_ip = ".".join(["8", "8", "8", "8"])
        missing = object()
        saved = {}
        for name in ("RUNNER", "TCP_PROBE", "TLS_PROBE"):
            saved[name] = getattr(cockpit_v2, name, missing)
            setattr(cockpit_v2, name, lambda *args, **kwargs: None)

        try:
            with tempfile.TemporaryDirectory() as tmp:
                tmp_path = Path(tmp)
                vault = tmp_path / "vault"
                vault.mkdir(parents=True, exist_ok=True)
                dash = self._make_dash(vault, tmp_path / "none.sqlite")

                target = vault / "outputs" / "panorama_report.md"
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_text(
                    "\n".join(
                        [
                            "# 集成样例",
                            "这段包含 /home/x 和 " + public_ip + "。",
                            "## 安全",
                            "普通段落。",
                        ]
                    ),
                    encoding="utf-8",
                )

                payload = cockpit_v2.build("panorama", dash, datetime.now(timezone.utc))
                self.assertEqual(payload.get("schema"), "cockpit_v2")
                self.assertEqual(payload.get("section"), "panorama")
                self.assertTrue(payload.get("available"))

                text = json.dumps(payload, ensure_ascii=False)
                self.assertIn("[已脱敏]", text)
                self.assertNotIn("/home/x", text)
                self.assertNotIn(public_ip, text)
        finally:
            for name, value in saved.items():
                if value is missing:
                    try:
                        delattr(cockpit_v2, name)
                    except AttributeError:
                        pass
                else:
                    setattr(cockpit_v2, name, value)


class RepoLeakTests(unittest.TestCase):
    def test_private_report_not_tracked_and_outputs_ignored(self):
        gitignore = ROOT / ".gitignore"
        self.assertTrue(gitignore.exists())
        self.assertIn("outputs", gitignore.read_text(encoding="utf-8"))

        try:
            proc = subprocess.run(
                ["git", "ls-files"],
                cwd=ROOT,
                capture_output=True,
                text=True,
                timeout=30,
                check=False,
            )
        except Exception:
            self.skipTest("git ls-files unavailable")

        if proc.returncode != 0:
            self.skipTest("git ls-files failed")

        files = {Path(line.strip()).as_posix() for line in proc.stdout.splitlines() if line.strip()}
        self.assertNotIn("outputs/panorama_report.md", files)
