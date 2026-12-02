import importlib.util
import io
import json
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location(
    "pack_muse_handoff", ROOT / "ops/scripts/pack_muse_handoff.py"
)
pack = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(pack)


class PackMuseHandoffTests(unittest.TestCase):
    def test_pack_valid_report_writes_muse_inbox_v1(self):
        directory = Path(self.enterContext(tempfile.TemporaryDirectory()))
        report = directory / "report.md"
        report.write_text("# 近 30 天\n\nHN 与 Reddit 讨论了公开主题。\n", encoding="utf-8")
        sources = directory / "sources.json"
        sources.write_text(json.dumps([
            {"title": "HN thread", "url": "https://news.ycombinator.com/item?id=1"},
            {"title": "  GitHub 讨论  ", "url": "https://github.com/example/project/issues/7"},
        ], ensure_ascii=False), encoding="utf-8")
        output = directory / "handoff" / "last30days.hn.20261202.json"
        stdout = io.StringIO()
        with redirect_stdout(stdout):
            status = pack.main([
                "--task-id", "last30days.hn.20261202",
                "--report", str(report),
                "--sources", str(sources),
                "--output", str(output),
            ])
        self.assertEqual(status, 0)
        self.assertIn("wrote", stdout.getvalue())
        payload = json.loads(output.read_text(encoding="utf-8"))
        self.assertEqual(set(payload), {"schema", "task_id", "version", "result_text", "sources"})
        self.assertEqual(payload["schema"], "muse_inbox_v1")
        self.assertEqual(payload["task_id"], "last30days.hn.20261202")
        self.assertEqual(payload["version"], "1")
        self.assertIn("公开主题", payload["result_text"])
        self.assertEqual(payload["sources"][0]["url"], "https://news.ycombinator.com/item?id=1")
        self.assertEqual(payload["sources"][1]["title"], "GitHub 讨论")
        self.assertLessEqual(output.stat().st_size, 64 * 1024)
        self.assertEqual(list(output.parent.iterdir()), [output])

    def test_rejects_payload_over_64kib_without_writing(self):
        with self.assertRaises(pack.HandoffError) as caught:
            pack.pack_muse_handoff("task.ok", "a" * (64 * 1024), [])
        self.assertEqual(caught.exception.code, "oversized")

        directory = Path(self.enterContext(tempfile.TemporaryDirectory()))
        report = directory / "report.md"
        report.write_bytes(b"a" * (64 * 1024 + 1))
        output = directory / "handoff" / "too-big.json"
        stderr = io.StringIO()
        with redirect_stderr(stderr):
            status = pack.main([
                "--task-id", "task.ok",
                "--report", str(report),
                "--output", str(output),
            ])
        self.assertEqual(status, 1)
        self.assertIn("oversized", stderr.getvalue())
        self.assertFalse(output.exists())

    def test_rejects_illegal_sources(self):
        cases = (
            ("http://example.com/post", "bad_source"),
            ("https://user:secret-value@example.com/post", "credential_in_url"),
            ("https://example.com/post?token=abc123", "credential_in_url"),
            ("https://example.com/post#token=abc123", "credential_in_url"),
            ("javascript:alert(1)", "bad_source"),
        )
        for url, code in cases:
            with self.subTest(url=url):
                with self.assertRaises(pack.HandoffError) as caught:
                    pack.pack_muse_handoff(
                        "task.ok",
                        "公开摘要",
                        [{"title": "来源", "url": url}],
                    )
                self.assertEqual(caught.exception.code, code)
                self.assertNotIn("secret-value", str(caught.exception))
                self.assertNotIn(url, str(caught.exception))

        with self.assertRaises(pack.HandoffError) as caught:
            pack.pack_muse_handoff(
                "task.ok",
                "公开摘要",
                [{"title": "来源", "url": "https://example.com/post", "path": "../outputs/sector_cards.json"}],
            )
        self.assertEqual(caught.exception.code, "bad_source")

    def test_rejects_suspected_secret_without_echoing_it(self):
        secret = "sk-localpacktest"
        with self.assertRaises(pack.HandoffError) as caught:
            pack.pack_muse_handoff("task.ok", f"摘录里出现 {secret}", [])
        self.assertEqual(caught.exception.code, "suspected_secret")
        self.assertNotIn(secret, str(caught.exception))

        with self.assertRaises(pack.HandoffError) as caught:
            pack.pack_muse_handoff(
                "task.ok",
                "公开摘要",
                [{"title": "泄漏 api_key=localpacktest", "url": "https://example.com/post"}],
            )
        self.assertEqual(caught.exception.code, "suspected_secret")
        self.assertNotIn("localpacktest", str(caught.exception))

    def test_rejects_sensitive_terms_and_bad_task_id(self):
        with self.assertRaises(pack.HandoffError) as caught:
            pack.pack_muse_handoff("task.ok", "不要写入银行卡信息", [])
        self.assertEqual(caught.exception.code, "sensitive_content")

        for task_id in ("", "has space", "../etc", "中文题目", "a" * 65):
            with self.subTest(task_id=task_id):
                with self.assertRaises(pack.HandoffError) as caught:
                    pack.pack_muse_handoff(task_id, "公开摘要", [])
                self.assertEqual(caught.exception.code, "bad_task_id")

    def test_refuses_production_output_paths(self):
        directory = Path(self.enterContext(tempfile.TemporaryDirectory()))
        report = directory / "report.md"
        report.write_text("公开摘要\n", encoding="utf-8")
        output = directory / "outputs" / "sector_cards.json"
        stderr = io.StringIO()
        with redirect_stderr(stderr):
            status = pack.main([
                "--task-id", "task.ok",
                "--report", str(report),
                "--output", str(output),
            ])
        self.assertEqual(status, 1)
        self.assertIn("forbidden_output", stderr.getvalue())
        self.assertFalse(output.exists())


if __name__ == "__main__":
    unittest.main()
