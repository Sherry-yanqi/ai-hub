"""Vault inbox puller: schema, idempotency, size caps, and the read-only summary."""

import ast
from contextlib import redirect_stderr, redirect_stdout
import fcntl
import importlib.util
import io
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
from datetime import datetime, timezone
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch
from urllib.parse import urlencode

from scripts import dashboard_api

ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location("inbox_muse_pull", ROOT / "ops/scripts/inbox_muse_pull.py")
pull = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(pull)

SERVER_NAME = re.compile(r"^\d{8}T\d{6}Z_[0-9a-f]{12}(?:-\d+)?\.json$")
TAIL = b"TAIL_SENTINEL_OVERSIZE"
CLIENT_NAME = "CLIENT_GIVEN_NAME.json"


def tree_text(root):
    if not root.exists():
        return ""
    parts = []
    for path in sorted(root.rglob("*")):
        parts.append(str(path.relative_to(root)))
        if path.is_symlink() or not path.is_file() or path.stat().st_size > 256 * 1024:
            continue
        parts.append(path.read_text(encoding="utf-8", errors="replace"))
    return "\n".join(parts)


class InboxPullTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.source = self.tmp / "source"
        self.inbox = self.tmp / "inbox"
        self.handoff = self.source / "handoff"
        self.handoff.mkdir(parents=True)
        self.cards = self.tmp / "kept" / "sector_cards.json"
        self.cards.parent.mkdir()
        self.cards.write_text("CARD_SENTINEL", encoding="utf-8")
        self.card_bytes = self.cards.read_bytes()
        self.card_mtime = self.cards.stat().st_mtime_ns

    def invoke(self, *args):
        stdout, stderr = io.StringIO(), io.StringIO()
        with redirect_stdout(stdout), redirect_stderr(stderr):
            code = pull.main(list(args))
        return code, stdout.getvalue(), stderr.getvalue()

    def run_pull(self, *extra):
        with patch.object(pull.subprocess, "run", side_effect=AssertionError("git was invoked")):
            return self.invoke("--source-dir", str(self.source), "--inbox-root", str(self.inbox), *extra)

    def write_raw(self, name, payload):
        path = self.handoff / name
        path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
        return path

    def item(self, task_id, text, **extra):
        payload = {
            "schema": "muse_inbox_v1",
            "task_id": task_id,
            "version": "1",
            "result_text": text,
        }
        payload.update(extra)
        return payload

    def files(self, folder):
        directory = self.inbox / folder
        if not directory.is_dir():
            return []
        return sorted(path for path in directory.iterdir() if path.is_file() and not path.is_symlink())

    def assert_cards_unchanged(self):
        self.assertEqual(self.cards.read_bytes(), self.card_bytes)
        self.assertEqual(self.cards.stat().st_mtime_ns, self.card_mtime)

    def test_limits_and_imports_stay_local(self):
        self.assertEqual(pull.MAX_FILE_BYTES, 64 * 1024)
        self.assertEqual(pull.MAX_SCAN_BYTES, 64 * 1024 * 1024)
        source = (ROOT / "ops/scripts/inbox_muse_pull.py").read_text(encoding="utf-8")
        modules = set()
        for node in ast.walk(ast.parse(source)):
            if isinstance(node, ast.Import):
                modules.update(alias.name.split(".")[0] for alias in node.names)
            elif isinstance(node, ast.ImportFrom) and node.module:
                modules.add(node.module.split(".", 1)[0])
        self.assertLessEqual(modules, {
            "argparse", "contextlib", "datetime", "fcntl", "hashlib", "json", "os",
            "pathlib", "re", "subprocess", "sys", "urllib",
        })
        for snippet in ("update_sector_card", "dashscope", "openai", "litellm", "urlopen", "DASHSCOPE", "request_decision"):
            self.assertNotIn(snippet, source)

    def test_valid_item_is_pending_and_same_text_is_ignored(self):
        text = "公开结论：只保留脱敏后的要点。"
        self.write_raw(CLIENT_NAME, self.item("muse.task-1", text, sources=[
            {"title": "示例", "url": "https://example.com/report"},
        ]))
        (self.source / "DECOY_ROOT.json").write_text(
            json.dumps(self.item("decoy", "DECOY_SENTINEL"), ensure_ascii=False),
            encoding="utf-8",
        )
        cache = self.tmp / "cache"
        code, out, err = self.run_pull("--cache-dir", str(cache))
        payload = json.loads(out)
        pending = self.files("pending")
        self.assertEqual(code, 0, err)
        self.assertEqual(err, "")
        self.assertEqual(payload["accepted"], 1)
        self.assertEqual(payload["rejected"], 0)
        self.assertFalse(cache.exists())
        self.assertEqual(len(pending), 1)
        self.assertRegex(pending[0].name, SERVER_NAME)
        self.assertNotIn(CLIENT_NAME, pending[0].name)
        stored = json.loads(pending[0].read_text(encoding="utf-8"))
        self.assertEqual(stored["task_id"], "muse.task-1")
        self.assertEqual(stored["result_text"], text)
        self.assertEqual(stored["sources"][0]["url"], "https://example.com/report")
        self.assertEqual(pending[0].stat().st_mode & 0o777, 0o600)
        self.assertEqual((self.inbox / "pending").stat().st_mode & 0o777, 0o700)
        self.assertEqual(self.inbox.stat().st_mode & 0o777, 0o700)
        self.assertEqual(list(self.inbox.joinpath("staging").iterdir()), [])
        blob = tree_text(self.inbox) + out
        self.assertNotIn(CLIENT_NAME, blob)
        self.assertNotIn("DECOY_SENTINEL", blob)
        self.assertNotIn(str(self.inbox), out)
        log = (self.inbox / "pull.log").read_text(encoding="utf-8")
        self.assertNotIn(text, log)
        self.assertNotIn(str(self.inbox), log)

        again, again_out, _ = self.run_pull()
        again_payload = json.loads(again_out)
        self.assertEqual(again, 0)
        self.assertEqual(again_payload["accepted"], 0)
        self.assertEqual(again_payload["ignored"], 1)
        self.assertEqual(len(self.files("pending")), 1)
        self.assert_cards_unchanged()

    def test_invalid_schema_unknown_field_and_bad_source_are_rejected(self):
        cases = {
            "schema": self.item("bad-schema", "内容") | {"schema": "other"},
            "unknown": self.item("bad-field", "内容") | {"note": "extra"},
            "task": {"schema": "muse_inbox_v1", "version": "1", "result_text": "内容"},
            "url": self.item("bad-url", "内容", sources=[{"title": "x", "url": "https://user:secret@example.com/a"}]),
        }
        expected = {
            "schema": "invalid_schema",
            "unknown": "unknown_field",
            "task": "missing_field",
            "url": "invalid_sources",
        }
        for name, payload in cases.items():
            with self.subTest(name=name):
                for child in list(self.handoff.iterdir()):
                    child.unlink()
                if self.inbox.exists():
                    shutil.rmtree(self.inbox)
                self.write_raw(f"{name}.json", payload)
                code, out, err = self.run_pull()
                body = json.loads(out)
                rejected = self.files("rejected")
                self.assertEqual((code, err), (0, ""))
                self.assertEqual(body["accepted"], 0)
                self.assertEqual(body["rejected"], 1)
                self.assertEqual(body["reasons"], {expected[name]: 1})
                self.assertEqual(self.files("pending"), [])
                self.assertEqual(len(rejected), 1)
                self.assertRegex(rejected[0].name, SERVER_NAME)
                record = json.loads(rejected[0].read_text(encoding="utf-8"))
                self.assertEqual(record["reason"], expected[name])
                self.assertNotIn(f"{name}.json", tree_text(self.inbox))
                second, second_out, _ = self.run_pull()
                self.assertEqual(second, 0)
                self.assertEqual(json.loads(second_out)["ignored"], 1)
                self.assertEqual(len(self.files("rejected")), 1)

    def test_oversize_file_is_rejected_without_its_tail(self):
        raw = b"a" * pull.MAX_FILE_BYTES + TAIL
        (self.handoff / "big.bin").write_bytes(raw)
        code, out, _ = self.run_pull()
        body = json.loads(out)
        rejected = self.files("rejected")
        self.assertEqual(code, 0)
        self.assertEqual(body["reasons"], {"file_too_large": 1})
        self.assertEqual(self.files("pending"), [])
        self.assertEqual(len(rejected), 1)
        self.assertLess(rejected[0].stat().st_size, 4096)
        record = json.loads(rejected[0].read_text(encoding="utf-8"))
        self.assertEqual(record["reason"], "file_too_large")
        self.assertEqual(record["byte_length"], len(raw))
        self.assertNotIn("safe_copy", record)
        self.assertNotIn(TAIL.decode("ascii"), tree_text(self.inbox) + out)
        again, again_out, _ = self.run_pull()
        self.assertEqual(again, 0)
        self.assertEqual(json.loads(again_out)["ignored"], 1)
        self.assertEqual(len(self.files("rejected")), 1)

    def test_scan_budget_does_not_read_the_next_file(self):
        blobs = {}
        for name, task in (("a.json", "task-a"), ("b.json", "task-b"), ("c.json", "task-c")):
            text = task + ("-正文" if name != "c.json" else "-UNREAD_SENTINEL")
            raw = json.dumps(self.item(task, text), ensure_ascii=False).encode("utf-8")
            (self.handoff / name).write_bytes(raw)
            blobs[name] = raw
        seen = []
        real_read = pull.read_file

        def spy(path):
            seen.append(path.name)
            if path.name == "c.json":
                raise AssertionError("file past the scan budget was read")
            return real_read(path)

        limit = len(blobs["a.json"]) + len(blobs["b.json"])
        with patch.object(pull, "MAX_SCAN_BYTES", limit), patch.object(pull, "read_file", spy), \
                patch.object(pull.subprocess, "run", side_effect=AssertionError("git was invoked")):
            code, out, err = self.invoke("--source-dir", str(self.source), "--inbox-root", str(self.inbox))
        body = json.loads(out)
        self.assertEqual((code, err), (0, ""))
        self.assertEqual(body["accepted"], 2)
        self.assertEqual(body["reasons"], {"scan_budget_exceeded": 1})
        self.assertNotIn("c.json", seen)
        self.assertEqual(len(self.files("pending")), 2)
        self.assertNotIn("UNREAD_SENTINEL", tree_text(self.inbox) + out)

    def test_same_task_different_text_keeps_the_pending_original(self):
        self.write_raw("first.json", self.item("same-task", "第一份原文"))
        first, _, _ = self.run_pull()
        self.assertEqual(first, 0)
        self.write_raw("second.json", self.item("same-task", "第二份不同正文"))
        (self.handoff / "first.json").unlink()
        code, out, _ = self.run_pull()
        body = json.loads(out)
        pending = self.files("pending")
        rejected = self.files("rejected")
        self.assertEqual(code, 0)
        self.assertEqual(body["accepted"], 0)
        self.assertEqual(body["rejected"], 1)
        self.assertEqual(body["reasons"], {"task_id_conflict": 1})
        self.assertEqual(len(pending), 1)
        self.assertEqual(json.loads(pending[0].read_text(encoding="utf-8"))["result_text"], "第一份原文")
        record = json.loads(rejected[0].read_text(encoding="utf-8"))
        self.assertEqual(record["reason"], "task_id_conflict")
        self.assertEqual(record["task_id"], "same-task")
        self.assertIn("第二份不同正文", rejected[0].read_text(encoding="utf-8"))
        self.assertNotIn("第二份不同正文", pending[0].read_text(encoding="utf-8"))
        again, again_out, _ = self.run_pull()
        self.assertEqual(again, 0)
        self.assertEqual(json.loads(again_out)["ignored"], 1)
        self.assertEqual(len(self.files("pending")), 1)
        self.assertEqual(len(self.files("rejected")), 1)
        self.assert_cards_unchanged()

    def test_client_filename_symlink_and_dotenv_do_not_leak(self):
        self.write_raw(CLIENT_NAME, self.item("client-task", "可以保留的正文"))
        self.write_raw("AGENTS.md", self.item("agents-name", "另一个编号"))
        (self.handoff / ".env").write_text("SECRET_DOTENV=value\n", encoding="utf-8")
        outside = self.tmp / "outside.txt"
        outside.write_text("SECRET_LINK_TARGET", encoding="utf-8")
        (self.handoff / "linked.json").symlink_to(outside)
        code, out, err = self.run_pull()
        body = json.loads(out)
        blob = tree_text(self.inbox) + out + err
        names = [path.name for path in self.files("pending")]
        self.assertEqual(code, 0, err)
        self.assertEqual(body["accepted"], 2)
        self.assertEqual(body["reasons"], {"path_rejected": 1})
        self.assertTrue(all(SERVER_NAME.fullmatch(name) for name in names))
        self.assertNotIn(CLIENT_NAME, blob)
        self.assertNotIn("AGENTS.md", blob)
        self.assertNotIn("SECRET_DOTENV", blob)
        self.assertNotIn("SECRET_LINK_TARGET", blob)
        self.assertNotIn("sector_cards.json", names)
        self.assert_cards_unchanged()

    def test_dry_run_writes_nothing(self):
        self.write_raw("item.json", self.item("dry", "只预览不落盘"))
        with patch.object(pull.subprocess, "run", side_effect=AssertionError("git was invoked")):
            code, out, err = self.invoke(
                "--source-dir", str(self.source), "--inbox-root", str(self.inbox),
                "--cache-dir", str(self.tmp / "cache"), "--dry-run",
            )
        payload = json.loads(out)
        self.assertEqual((code, err), (0, ""))
        self.assertTrue(payload["dry_run"])
        self.assertEqual(payload["accepted"], 1)
        self.assertFalse(self.inbox.exists())
        self.assertFalse((self.tmp / "cache").exists())
        self.assertNotIn("只预览不落盘", out)

    def test_credential_repo_url_is_rejected_without_git_or_creating_inbox(self):
        self.assertTrue(pull.valid_repo_url("https://github.com/example/muse-handoff.git"))
        self.assertTrue(pull.valid_repo_url("https://github.com/example/muse-handoff"))
        self.assertFalse(pull.valid_repo_url("https://user:synthetic@github.com/example/muse-handoff.git"))
        self.assertFalse(pull.valid_repo_url("git@github.com:example/muse-handoff.git"))
        self.assertFalse(pull.valid_repo_url("https://github.com/example/muse-handoff/handoff"))
        self.assertFalse(pull.valid_repo_url("file:///tmp/repo"))
        self.assertFalse(pull.valid_https_url("https://user:synthetic@example.com/a"))
        self.assertFalse(pull.valid_https_url("https://.."))
        self.assertTrue(pull.valid_https_url("https://example.com/report"))
        with patch.dict(os.environ, {"GITHUB_TOKEN": "synthetic-marker", "DASHSCOPE_API_KEY": "synthetic-marker"}):
            env = pull.public_git_env()
        self.assertNotIn("GITHUB_TOKEN", env)
        self.assertNotIn("DASHSCOPE_API_KEY", env)
        self.assertNotIn("synthetic-marker", "\n".join(env.values()))
        self.assertEqual(env["GIT_TERMINAL_PROMPT"], "0")
        with patch.object(pull.subprocess, "run") as git:
            code, out, err = self.invoke(
                "--repo", "https://user:synthetic@github.com/example/muse-handoff.git",
                "--inbox-root", str(self.inbox),
            )
        git.assert_not_called()
        self.assertEqual(code, 1)
        self.assertEqual(json.loads(out)["error"], "invalid_repo")
        self.assertEqual(err, "")
        self.assertNotIn("synthetic", out)
        self.assertFalse(self.inbox.exists())

    def test_repository_and_outputs_destinations_are_refused(self):
        self.write_raw("item.json", self.item("safe-task", "不应写入仓库"))
        inside = ROOT / ".inbox-muse-refused"
        try:
            code, out, _ = self.invoke("--source-dir", str(self.source), "--inbox-root", str(inside))
            self.assertEqual(code, 1)
            self.assertEqual(json.loads(out)["error"], "destination_rejected")
            self.assertFalse(inside.exists())
        finally:
            if inside.exists():
                shutil.rmtree(inside)
        outputs = self.tmp / "outputs" / "muse"
        code, out, _ = self.invoke("--source-dir", str(self.source), "--inbox-root", str(outputs))
        self.assertEqual(code, 1)
        self.assertEqual(json.loads(out)["error"], "destination_rejected")
        self.assertFalse((self.tmp / "outputs").exists())

    def test_second_instance_stops_on_the_lock(self):
        self.write_raw("item.json", self.item("locked", "锁住时不能再收"))
        self.inbox.mkdir()
        fd = os.open(self.inbox, os.O_RDONLY | os.O_DIRECTORY)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            completed = subprocess.run(
                [sys.executable, str(ROOT / "ops/scripts/inbox_muse_pull.py"),
                 "--source-dir", str(self.source), "--inbox-root", str(self.inbox)],
                capture_output=True, text=True, timeout=30, check=False,
            )
        finally:
            fcntl.flock(fd, fcntl.LOCK_UN)
            os.close(fd)
        self.assertEqual(completed.returncode, 1, completed.stderr)
        self.assertEqual(json.loads(completed.stdout)["error"], "lock_busy")
        self.assertFalse((self.inbox / "pending").exists())
        self.assertNotIn("锁住时不能再收", completed.stdout + completed.stderr)


class InboxSummaryTests(unittest.TestCase):
    def setUp(self):
        workspace = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.root = workspace / "repo"
        self.vault = workspace / "vault"
        self.root.mkdir()
        self.vault.mkdir()
        self.data = dashboard_api.DashboardData(self.root, self.vault, Mock())

    def request(self, source):
        handler = dashboard_api.Handler.__new__(dashboard_api.Handler)
        handler.server = SimpleNamespace(dashboard=self.data)
        handler.path = "/api/dashboard?" + urlencode({"source": source})
        handler.send_response = Mock()
        handler.send_header = Mock()
        handler.end_headers = Mock()
        handler.wfile = io.BytesIO()
        handler.do_GET()
        return handler.send_response.call_args.args[0], json.loads(handler.wfile.getvalue())

    def test_summary_is_counts_and_times_without_body_or_paths(self):
        status, body = self.request("inbox_pending_summary")
        self.assertEqual(status, 200)
        self.assertEqual(body["data"], {"count": 0, "newest_at": None, "oldest_at": None})

        pending = self.vault / "inbox" / "muse" / "pending"
        rejected = self.vault / "inbox" / "muse" / "rejected"
        pending.mkdir(parents=True)
        rejected.mkdir()
        older = pending / "older.json"
        newer = pending / "newer.json"
        older.write_text("BODY_SENTINEL_/home/lixianrui/vault/secret", encoding="utf-8")
        newer.write_text("NEWER_BODY", encoding="utf-8")
        (rejected / "ignored.json").write_text("REJECTED_BODY", encoding="utf-8")
        outside = self.vault.parent / "outside-secret.txt"
        outside.write_text("OUTSIDE_PENDING_SECRET", encoding="utf-8")
        (pending / "linked.json").symlink_to(outside)
        old_ts, new_ts = 1_700_000_000, 1_700_003_600
        os.utime(older, (old_ts, old_ts))
        os.utime(newer, (new_ts, new_ts))
        with patch.object(Path, "read_text", side_effect=AssertionError("body was read")), \
                patch.object(Path, "read_bytes", side_effect=AssertionError("body was read")):
            status, body = self.request("inbox_pending_summary")
        data = body["data"]
        encoded = json.dumps(body, ensure_ascii=False)
        self.assertEqual(status, 200)
        self.assertEqual(set(data), {"count", "newest_at", "oldest_at"})
        self.assertEqual(data["count"], 2)
        self.assertEqual(data["oldest_at"], datetime.fromtimestamp(old_ts, timezone.utc).isoformat(timespec="seconds"))
        self.assertEqual(data["newest_at"], datetime.fromtimestamp(new_ts, timezone.utc).isoformat(timespec="seconds"))
        self.assertNotIn("BODY_SENTINEL", encoded)
        self.assertNotIn("REJECTED_BODY", encoded)
        self.assertNotIn("OUTSIDE_PENDING_SECRET", encoded)
        self.assertNotIn("/home/lixianrui", encoded)
        self.assertNotIn("/tmp", encoded)
        self.assertNotIn(str(self.vault), encoded)

        shutil.rmtree(pending)
        leaked = self.vault.parent / "leaked-pending"
        leaked.mkdir()
        (leaked / "secret.json").write_text("LINKED_DIR_SECRET", encoding="utf-8")
        pending.symlink_to(leaked)
        status, body = self.request("inbox_pending_summary")
        encoded = json.dumps(body, ensure_ascii=False)
        self.assertEqual(status, 200)
        self.assertEqual(body["data"]["count"], 0)
        self.assertNotIn("LINKED_DIR_SECRET", encoded)
        self.assertNotIn(str(leaked), encoded)


class SectorPostInboxIsolationTests(unittest.TestCase):
    def test_closed_sector_post_still_discards_the_body(self):
        vault = Path(self.enterContext(tempfile.TemporaryDirectory()))
        sentinel = "POST_BODY_SENTINEL"
        raw = json.dumps({"title": "t", "summary": sentinel, "url": "https://example.com/r"}).encode("utf-8")
        handler = dashboard_api.Handler.__new__(dashboard_api.Handler)
        handler.server = SimpleNamespace(vault=vault)
        handler.path = "/api/sector-report"
        handler.headers = {"Authorization": "Bearer test-webhook-token", "Content-Length": str(len(raw))}
        handler.rfile = io.BytesIO(raw)
        handler.send_response = Mock()
        handler.send_header = Mock()
        handler.end_headers = Mock()
        handler.wfile = io.BytesIO()
        with patch.dict(os.environ, {"SECTOR_WEBHOOK_TOKEN": "test-webhook-token", "AI_HUB_ALLOW_SECTOR_LLM": ""}), \
                patch.object(dashboard_api, "load_sector_updater", side_effect=AssertionError("loader called")), \
                patch.object(dashboard_api, "ingest_sector_report", side_effect=AssertionError("ingest called")):
            handler.do_POST()
        self.assertEqual(handler.send_response.call_args.args[0], 503)
        payload = json.loads(handler.wfile.getvalue())
        self.assertEqual(payload, {"error": "llm_unauthorized", "status": "pending_review"})
        self.assertNotIn(sentinel, handler.wfile.getvalue().decode("utf-8"))
        self.assertFalse((vault / "inbox").exists())
        self.assertFalse((vault / "outputs").exists())


if __name__ == "__main__":
    unittest.main()
