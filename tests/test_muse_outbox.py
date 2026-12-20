import concurrent.futures
import json
import os
from datetime import datetime, timedelta, timezone
from http.server import ThreadingHTTPServer
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Barrier, Thread
import unittest
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from scripts import dashboard_api
from scripts import muse_outbox


READER = "reader-token-test"
WRITER = "writer-token-test"
SECTOR = "sector-token-test"


class OutboxDirectoryRaceTests(unittest.TestCase):
    def test_two_writers_create_parent_together(self):
        with TemporaryDirectory() as tmp:
            path = Path(tmp) / "muse" / "outbox.json"
            barrier = Barrier(2)
            mkdir = Path.mkdir

            def simultaneous_mkdir(directory, *args, **kwargs):
                if directory == path.parent:
                    barrier.wait(timeout=5)
                return mkdir(directory, *args, **kwargs)

            def write(task_id):
                muse_outbox.OutboxStore(path).add({"task_id": task_id, "topic": "t", "instruction": "i"})

            with patch.object(Path, "mkdir", simultaneous_mkdir):
                with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
                    list(pool.map(write, ["first", "second"]))
            items = json.loads(path.read_text(encoding="utf-8"))["items"]
            self.assertCountEqual([item["task_id"] for item in items], ["first", "second"])


class MuseOutboxTest(unittest.TestCase):
    def setUp(self):
        self.tmp = TemporaryDirectory()
        self.vault = Path(self.tmp.name)
        self.outbox_path = self.vault / "muse" / "outbox.json"

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), dashboard_api.Handler)
        self.server.vault = self.vault
        self.server.muse_outbox_path = self.outbox_path
        self.server.startup_identity = {
            "version_id": "test-version",
            "started_at": "2024-01-01T00:00:00Z",
        }
        self.port = self.server.server_address[1]

        self.thread = Thread(
            target=lambda: self.server.serve_forever(poll_interval=0.05),
            daemon=True,
        )
        self.thread.start()

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=1)
        self.tmp.cleanup()

    def _env(self, reader="", writer="", sector=""):
        return patch.dict(
            os.environ,
            {
                "MUSE_OUTBOX_TOKEN": reader,
                "MUSE_OUTBOX_WRITE_TOKEN": writer,
                "SECTOR_WEBHOOK_TOKEN": sector,
            },
            clear=False,
        )

    def _http(self, method, path, body=None, raw=None, token=None, headers=None, port=None):
        url = f"http://127.0.0.1:{port or self.port}{path}"
        data = None
        if raw is not None:
            data = raw
        elif body is not None:
            data = json.dumps(body, ensure_ascii=False).encode("utf-8")

        hdrs = {"Content-Type": "application/json"}
        if token is not None:
            hdrs["Authorization"] = f"Bearer {token}"
        if headers:
            hdrs.update(headers)

        req = Request(url, data=data, headers=hdrs, method=method)
        try:
            with urlopen(req, timeout=5) as resp:
                text = resp.read().decode("utf-8")
                status = resp.status
        except HTTPError as err:
            status = err.code
            text = err.read().decode("utf-8")

        try:
            payload = json.loads(text)
        except json.JSONDecodeError:
            payload = {}
        return status, payload, text

    def _get_outbox(self, token=READER, query=""):
        path = "/api/muse/outbox"
        if query:
            path = f"{path}?{query}"
        return self._http("GET", path, token=token)

    def _post_outbox(self, body=None, raw=None, token=WRITER):
        return self._http("POST", "/api/muse/outbox", body=body, raw=raw, token=token)

    def _post_ack(self, body=None, raw=None, token=READER):
        return self._http("POST", "/api/muse/ack", body=body, raw=raw, token=token)

    def _seed_items(self, items):
        self.outbox_path.parent.mkdir(parents=True, exist_ok=True)
        payload = {"schema": "muse_outbox_v1", "items": items}
        self.outbox_path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")

    def test_existing_dashboard_routes_unaffected(self):
        status, payload, _ = self._http("GET", "/api/dashboard/health")
        self.assertEqual(status, 200)
        self.assertTrue(payload.get("ok"))

        with self._env(sector=SECTOR):
            status, payload, _ = self._http(
                "POST",
                "/api/sector-report",
                body={"title": "x"},
                token="wrong-token",
            )
        self.assertEqual(status, 401)
        self.assertEqual(payload["error"], "unauthorized")

        status, payload, _ = self._http("GET", "/api/muse/unknown")
        self.assertEqual(status, 404)
        self.assertEqual(payload["error"], "not_found")

        status, payload, _ = self._http("POST", "/api/muse/unknown", body={})
        self.assertEqual(status, 404)
        self.assertEqual(payload["error"], "not_found")

    def test_missing_or_wrong_tokens(self):
        with self._env(reader=READER, writer=WRITER):
            status, payload, _ = self._get_outbox(token=None)
            self.assertEqual(status, 401)
            self.assertEqual(payload["error"], "unauthorized")

            status, payload, _ = self._get_outbox(token="bad-token")
            self.assertEqual(status, 401)
            self.assertEqual(payload["error"], "unauthorized")

            status, payload, _ = self._post_outbox(
                body={"topic": "t", "instruction": "i"}, token="bad-token"
            )
            self.assertEqual(status, 401)
            self.assertEqual(payload["error"], "unauthorized")

            status, payload, _ = self._post_ack(
                body={"task_id": "a", "status": "done"}, token="bad-token"
            )
            self.assertEqual(status, 401)
            self.assertEqual(payload["error"], "unauthorized")

    def test_reader_cannot_write(self):
        with self._env(reader=READER, writer=WRITER):
            status, payload, _ = self._post_outbox(
                body={"topic": "t", "instruction": "i"}, token=READER
            )
            self.assertEqual(status, 403)
            self.assertEqual(payload["error"], "forbidden")

    def test_write_unconfigured(self):
        with self._env(reader=READER, writer="", sector=""):
            status, payload, _ = self._post_outbox(
                body={"topic": "t", "instruction": "i"}, token=READER
            )
            self.assertEqual(status, 503)
            self.assertEqual(payload["error"], "outbox_write_unconfigured")

    def test_write_misconfigured_when_writer_equals_reader(self):
        with self._env(reader=WRITER, writer=WRITER):
            status, payload, _ = self._post_outbox(
                body={"topic": "t", "instruction": "i"}, token=WRITER
            )
            self.assertEqual(status, 503)
            self.assertEqual(payload["error"], "outbox_write_misconfigured")

            status, _, _ = self._get_outbox(token=WRITER)
            self.assertEqual(status, 200)

    def test_all_unconfigured(self):
        with self._env():
            status, payload, _ = self._get_outbox(token=READER)
            self.assertEqual(status, 503)
            self.assertEqual(payload["error"], "outbox_unconfigured")

            status, payload, _ = self._post_ack(
                body={"task_id": "a", "status": "done"}, token=READER
            )
            self.assertEqual(status, 503)
            self.assertEqual(payload["error"], "outbox_unconfigured")

            status, payload, _ = self._post_outbox(
                body={"topic": "t", "instruction": "i"}, token=READER
            )
            self.assertEqual(status, 503)
            self.assertEqual(payload["error"], "outbox_write_unconfigured")

    def test_sector_token_fallback(self):
        with self._env(sector=SECTOR):
            status, payload, _ = self._get_outbox(token=SECTOR)
            self.assertEqual(status, 200)
            self.assertEqual(payload["items"], [])

            status, payload, _ = self._post_ack(
                body={"task_id": "missing", "status": "done"}, token=SECTOR
            )
            self.assertEqual(status, 404)
            self.assertEqual(payload["error"], "task_not_found")

            status, payload, _ = self._post_outbox(
                body={"topic": "t", "instruction": "i"}, token=SECTOR
            )
            self.assertEqual(status, 503)
            self.assertEqual(payload["error"], "outbox_write_unconfigured")

    def test_writer_only_can_read_and_ack(self):
        with self._env(writer=WRITER):
            status, _, _ = self._get_outbox(token=WRITER)
            self.assertEqual(status, 200)

            status, payload, _ = self._post_ack(
                body={"task_id": "missing", "status": "done"}, token=WRITER
            )
            self.assertEqual(status, 404)
            self.assertEqual(payload["error"], "task_not_found")

            status, _, _ = self._get_outbox(token=READER)
            self.assertEqual(status, 401)

    def test_create_item_auto_task_id(self):
        body = {"topic": "  deploy ", "instruction": "do it"}
        with self._env(reader=READER, writer=WRITER):
            status, payload, _ = self._post_outbox(body)
        self.assertEqual(status, 201)
        item = payload["item"]
        self.assertRegex(item["task_id"], r"^muse-\d{8}T\d{6}Z-[0-9a-f]{8}$")
        self.assertRegex(item["created_at"], r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z$")
        self.assertEqual(item["status"], "pending")
        self.assertEqual(item["topic"], "deploy")
        self.assertEqual(item["priority"], "normal")

    def test_custom_task_id_and_duplicate(self):
        body = {"task_id": "task-1", "topic": "t", "instruction": "i"}
        with self._env(reader=READER, writer=WRITER):
            status, _, _ = self._post_outbox(body)
            self.assertEqual(status, 201)

            status, payload, _ = self._post_outbox(body)
            self.assertEqual(status, 409)
            self.assertEqual(payload["error"], "duplicate_task_id")

    def test_get_empty_without_creating_file(self):
        with self._env(reader=READER):
            status, payload, _ = self._get_outbox()
        self.assertEqual(status, 200)
        self.assertEqual(payload["items"], [])
        self.assertEqual(payload["count"], 0)
        self.assertEqual(payload["pending_total"], 0)
        self.assertIn("server_time", payload)
        self.assertFalse(self.outbox_path.exists())

    def test_write_then_get_and_limit(self):
        with self._env(reader=READER, writer=WRITER):
            for i in range(3):
                status, _, _ = self._post_outbox(
                    {"task_id": f"t-{i}", "topic": "t", "instruction": "i"}
                )
                self.assertEqual(status, 201)

            status, payload, _ = self._get_outbox()
            self.assertEqual(status, 200)
            self.assertEqual(payload["pending_total"], 3)
            self.assertEqual(payload["count"], 3)

            status, payload, _ = self._get_outbox(query="limit=2")
            self.assertEqual(status, 200)
            self.assertEqual(payload["count"], 2)
            self.assertEqual(payload["pending_total"], 3)

    def test_sorting(self):
        items = [
            {
                "task_id": "low",
                "status": "pending",
                "priority": "low",
                "created_at": "2024-01-01T00:00:00Z",
                "topic": "t",
                "instruction": "i",
            },
            {
                "task_id": "high-new",
                "status": "pending",
                "priority": "high",
                "created_at": "2024-01-02T00:00:00Z",
                "topic": "t",
                "instruction": "i",
            },
            {
                "task_id": "normal",
                "status": "pending",
                "priority": "normal",
                "created_at": "2024-01-01T00:00:00Z",
                "topic": "t",
                "instruction": "i",
            },
            {
                "task_id": "high-old",
                "status": "pending",
                "priority": "high",
                "created_at": "2024-01-01T00:00:00Z",
                "topic": "t",
                "instruction": "i",
            },
        ]
        self._seed_items(items)

        with self._env(reader=READER):
            status, payload, _ = self._get_outbox(query="limit=100")
        self.assertEqual(status, 200)
        ids = [item["task_id"] for item in payload["items"]]
        self.assertEqual(ids, ["high-old", "high-new", "normal", "low"])

    def test_include_acked(self):
        with self._env(reader=READER, writer=WRITER):
            status, _, _ = self._post_outbox({"task_id": "a", "topic": "t", "instruction": "i"})
            self.assertEqual(status, 201)

            status, _, _ = self._post_ack({"task_id": "a", "status": "done"})
            self.assertEqual(status, 200)

            status, payload, _ = self._get_outbox()
            self.assertEqual(status, 200)
            self.assertEqual(payload["count"], 0)
            self.assertEqual(payload["pending_total"], 0)

            status, payload, _ = self._get_outbox(query="include_acked=true")
            self.assertEqual(status, 200)
            self.assertEqual(payload["count"], 1)
            self.assertEqual(payload["items"][0]["status"], "done")

    def test_include_acked_contains_ack_fields(self):
        with self._env(reader=READER, writer=WRITER):
            status, _, _ = self._post_outbox({"task_id": "a", "topic": "t", "instruction": "i"})
            self.assertEqual(status, 201)

            status, _, _ = self._post_ack({"task_id": "a", "status": "done", "note": "ok"})
            self.assertEqual(status, 200)

            status, payload, _ = self._get_outbox(query="include_acked=true")
        self.assertEqual(status, 200)
        self.assertEqual(payload["count"], 1)
        item = payload["items"][0]
        self.assertEqual(item["status"], "done")
        self.assertIn("acked_at", item)
        self.assertEqual(item["ack_note"], "ok")

    def test_expired_pending_not_returned(self):
        past = (datetime.now(timezone.utc) - timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M:%SZ")
        self._seed_items(
            [
                {
                    "task_id": "expired",
                    "status": "pending",
                    "priority": "normal",
                    "created_at": "2024-01-01T00:00:00Z",
                    "expires_at": past,
                    "topic": "t",
                    "instruction": "i",
                }
            ]
        )

        with self._env(reader=READER):
            status, payload, _ = self._get_outbox(query="include_acked=true")
        self.assertEqual(status, 200)
        self.assertEqual(payload["count"], 0)
        self.assertEqual(payload["pending_total"], 0)

    def test_store_injected_clock_expiry(self):
        clock = [datetime(2024, 1, 1, 0, 0, 0, tzinfo=timezone.utc)]
        store = muse_outbox.OutboxStore(self.outbox_path, now=lambda: clock[0])

        item = store.add(
            {
                "topic": "t",
                "instruction": "i",
                "expires_at": "2024-01-01T01:00:00+00:00",
            }
        )
        self.assertEqual(store.list()["count"], 1)
        self.assertEqual(store.list()["pending_total"], 1)

        clock[0] = datetime(2024, 1, 1, 2, 0, 0, tzinfo=timezone.utc)
        listing = store.list()
        self.assertEqual(listing["count"], 0)
        self.assertEqual(listing["pending_total"], 0)
        self.assertEqual(item["status"], "pending")

    def test_expires_at_validation(self):
        now = datetime.now(timezone.utc)
        past = (now - timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M:%SZ")
        too_far = (now + timedelta(days=91)).strftime("%Y-%m-%dT%H:%M:%SZ")
        no_timezone = now.replace(tzinfo=None, microsecond=0).isoformat()

        with self._env(writer=WRITER):
            for value in (past, too_far, no_timezone):
                body = {"topic": "t", "instruction": "i", "expires_at": value}
                status, payload, _ = self._post_outbox(body)
                self.assertEqual(status, 422, value)
                self.assertEqual(payload["error"], "invalid_field")
                self.assertEqual(payload["field"], "expires_at")

    def test_expires_at_normalized_to_utc_z(self):
        now = datetime.now(timezone.utc).replace(microsecond=0)
        future_local = (now + timedelta(days=1)).astimezone(timezone(timedelta(hours=2)))
        expected = future_local.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

        body = {
            "topic": "t",
            "instruction": "i",
            "expires_at": future_local.isoformat(),
        }
        with self._env(writer=WRITER):
            status, payload, _ = self._post_outbox(body)

        self.assertEqual(status, 201)
        self.assertEqual(payload["item"]["expires_at"], expected)
        self.assertTrue(payload["item"]["expires_at"].endswith("Z"))

    def test_invalid_outbox_fields(self):
        valid = {"topic": "t", "instruction": "i"}
        cases = [
            ({}, "topic"),
            ({**valid, "topic": ""}, "topic"),
            ({**valid, "topic": "a" * 201}, "topic"),
            ({**valid, "topic": "a\nb"}, "topic"),
            ({**valid, "instruction": ""}, "instruction"),
            ({**valid, "instruction": "a" * 4001}, "instruction"),
            ({**valid, "instruction": "a\tb"}, "instruction"),
            ({**valid, "priority": "urgent"}, "priority"),
            ({**valid, "task_id": "-bad"}, "task_id"),
            ({**valid, "status": "pending"}, "status"),
            ({**valid, "created_at": "2024-01-01T00:00:00Z"}, "created_at"),
        ]

        with self._env(writer=WRITER):
            for body, field in cases:
                status, payload, _ = self._post_outbox(body)
                self.assertEqual(status, 422, field)
                self.assertEqual(payload["error"], "invalid_field")
                self.assertEqual(payload["field"], field)

    def test_body_errors(self):
        with self._env(reader=READER, writer=WRITER):
            status, payload, _ = self._post_outbox(raw=b"")
            self.assertEqual(status, 400)
            self.assertEqual(payload["error"], "invalid_body_size")

            status, payload, _ = self._post_outbox(raw=b"{")
            self.assertEqual(status, 400)
            self.assertEqual(payload["error"], "invalid_json")

            status, payload, _ = self._post_outbox(raw=b"[]")
            self.assertEqual(status, 422)
            self.assertEqual(payload["error"], "invalid_field")
            self.assertEqual(payload["field"], "body")

            status, payload, _ = self._post_outbox(raw=b"x" * (muse_outbox.MAX_OUTBOX_BODY + 1))
            self.assertEqual(status, 413)
            self.assertEqual(payload["error"], "invalid_body_size")

            status, payload, _ = self._post_ack(raw=b"x" * (muse_outbox.MAX_ACK_BODY + 1))
            self.assertEqual(status, 413)
            self.assertEqual(payload["error"], "invalid_body_size")

    def test_invalid_query(self):
        with self._env(reader=READER):
            for query in ("limit=0", "limit=101", "limit=abc", "include_acked=yes", "limit=1&limit=2"):
                status, payload, _ = self._get_outbox(query=query)
                self.assertEqual(status, 422, query)
                self.assertEqual(payload["error"], "invalid_query")

            status, _, _ = self._get_outbox(query="unknown=1&limit=1")
            self.assertEqual(status, 200)

    def test_ack_flow(self):
        with self._env(reader=READER, writer=WRITER):
            status, _, _ = self._post_outbox({"task_id": "ack-1", "topic": "t", "instruction": "i"})
            self.assertEqual(status, 201)

            status, payload, _ = self._post_ack({"task_id": "ack-1", "status": "done", "note": "ok"})
            self.assertEqual(status, 200)
            self.assertFalse(payload["idempotent"])
            item = payload["item"]
            self.assertEqual(item["status"], "done")
            self.assertIn("acked_at", item)
            self.assertEqual(item["ack_note"], "ok")
            first_acked = item["acked_at"]

            status, payload, _ = self._post_ack({"task_id": "ack-1", "status": "done"})
            self.assertEqual(status, 200)
            self.assertTrue(payload["idempotent"])
            self.assertEqual(payload["item"]["acked_at"], first_acked)
            self.assertEqual(payload["item"]["ack_note"], "ok")

            status, payload, _ = self._post_ack({"task_id": "ack-1", "status": "failed"})
            self.assertEqual(status, 409)
            self.assertEqual(payload["error"], "already_acked")
            self.assertEqual(payload["status"], "done")

            status, payload, _ = self._post_ack({"task_id": "missing", "status": "done"})
            self.assertEqual(status, 404)
            self.assertEqual(payload["error"], "task_not_found")

            status, payload, _ = self._get_outbox()
            self.assertEqual(status, 200)
            self.assertEqual(payload["count"], 0)

    def test_ack_invalid_fields(self):
        cases = [
            ({"status": "done"}, "task_id"),
            ({"task_id": "a"}, "status"),
            ({"task_id": "a", "status": "weird"}, "status"),
            ({"task_id": "bad id", "status": "done"}, "task_id"),
            ({"task_id": "a", "status": "done", "extra": 1}, "extra"),
            ({"task_id": "a", "status": "done", "note": "x" * 1001}, "note"),
            ({"task_id": "a", "status": "done", "note": "a\tb"}, "note"),
        ]

        with self._env(reader=READER):
            for body, field in cases:
                status, payload, _ = self._post_ack(body)
                self.assertEqual(status, 422, field)
                self.assertEqual(payload["error"], "invalid_field")
                self.assertEqual(payload["field"], field)

    def test_ack_missing_queue_does_not_create_files(self):
        self.assertFalse(self.outbox_path.parent.exists())

        with self._env(reader=READER):
            status, payload, _ = self._post_ack({"task_id": "a", "status": "done"})

        self.assertEqual(status, 404)
        self.assertEqual(payload["error"], "task_not_found")
        self.assertFalse(self.outbox_path.exists())
        self.assertFalse(self.outbox_path.parent.exists())
        self.assertFalse(Path(str(self.outbox_path) + ".lock").exists())

    def test_sensitive_content_blocked(self):
        secret = "sk-" + "a" * 32
        id_number = "11010119900307" + "4512"
        body = {
            "topic": "t",
            "instruction": "key " + secret + " id " + id_number,
        }

        with self._env(writer=WRITER):
            status, payload, text = self._post_outbox(body)

        self.assertEqual(status, 422)
        self.assertEqual(payload["error"], "sensitive_content")
        self.assertNotIn(secret, text)
        self.assertNotIn(id_number, text)

        if self.outbox_path.exists():
            data = json.loads(self.outbox_path.read_text(encoding="utf-8"))
            self.assertEqual(data["items"], [])
        else:
            self.assertFalse(self.outbox_path.exists())

    def test_atomic_file_permission_and_valid_json(self):
        with self._env(writer=WRITER):
            status, _, _ = self._post_outbox({"topic": "t", "instruction": "i"})
        self.assertEqual(status, 201)

        mode = os.stat(self.outbox_path).st_mode & 0o777
        self.assertEqual(mode, 0o600)

        data = json.loads(self.outbox_path.read_text(encoding="utf-8"))
        self.assertEqual(data["schema"], "muse_outbox_v1")
        self.assertEqual(len(data["items"]), 1)

    def test_replace_failure_keeps_original(self):
        original_items = [
            {
                "task_id": "orig",
                "status": "pending",
                "topic": "t",
                "instruction": "i",
                "priority": "normal",
                "created_at": "2024-01-01T00:00:00Z",
            }
        ]
        self._seed_items(original_items)
        original_text = self.outbox_path.read_text(encoding="utf-8")

        with self._env(reader=READER, writer=WRITER):
            with patch.object(muse_outbox.os, "replace", side_effect=OSError("boom")):
                status, payload, _ = self._post_outbox({"task_id": "new", "topic": "t", "instruction": "i"})

        self.assertEqual(status, 503)
        self.assertEqual(payload["error"], "outbox_unavailable")
        self.assertEqual(self.outbox_path.read_text(encoding="utf-8"), original_text)

        leftovers = [
            path
            for path in self.outbox_path.parent.iterdir()
            if path.name.startswith(".outbox-") and path.name.endswith(".tmp")
        ]
        self.assertEqual(leftovers, [])

    def test_corrupted_file_unavailable(self):
        self.outbox_path.parent.mkdir(parents=True, exist_ok=True)
        original = "{bad"
        self.outbox_path.write_text(original, encoding="utf-8")

        with self._env(reader=READER, writer=WRITER):
            status, payload, _ = self._get_outbox()
            self.assertEqual(status, 503)
            self.assertEqual(payload["error"], "outbox_unavailable")
            self.assertEqual(self.outbox_path.read_text(encoding="utf-8"), original)

            status, payload, _ = self._post_outbox({"topic": "t", "instruction": "i"})
            self.assertEqual(status, 503)
            self.assertEqual(payload["error"], "outbox_unavailable")
            self.assertEqual(self.outbox_path.read_text(encoding="utf-8"), original)

    def test_concurrent_writes(self):
        def write_one(index):
            return self._post_outbox({"task_id": f"conc-{index}", "topic": "t", "instruction": "i"})

        with self._env(reader=READER, writer=WRITER):
            with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
                results = list(pool.map(write_one, range(20)))

        statuses = [status for status, _, _ in results]
        self.assertEqual(statuses, [201] * 20)

        data = json.loads(self.outbox_path.read_text(encoding="utf-8"))
        self.assertEqual(len(data["items"]), 20)
        self.assertEqual({item["task_id"] for item in data["items"]}, {f"conc-{i}" for i in range(20)})

    def test_pending_capacity_limit(self):
        with patch.object(muse_outbox, "MAX_PENDING_ITEMS", 2):
            with self._env(writer=WRITER):
                for i in range(2):
                    status, _, _ = self._post_outbox({"task_id": f"cap-{i}", "topic": "t", "instruction": "i"})
                    self.assertEqual(status, 201)

                status, payload, _ = self._post_outbox({"task_id": "cap-2", "topic": "t", "instruction": "i"})
                self.assertEqual(status, 429)
                self.assertEqual(payload["error"], "outbox_full")

    def test_total_capacity_limit(self):
        with patch.object(muse_outbox, "MAX_TOTAL_ITEMS", 1), patch.object(muse_outbox, "MAX_PENDING_ITEMS", 10):
            with self._env(writer=WRITER):
                status, _, _ = self._post_outbox({"task_id": "a", "topic": "t", "instruction": "i"})
                self.assertEqual(status, 201)

                status, payload, _ = self._post_outbox({"task_id": "b", "topic": "t", "instruction": "i"})
                self.assertEqual(status, 429)
                self.assertEqual(payload["error"], "outbox_full")

    def test_symlink_parent_rejected(self):
        real_dir = self.vault / "real_dir"
        real_dir.mkdir(parents=True, exist_ok=True)
        link_dir = self.vault / "link_dir"

        try:
            link_dir.symlink_to(real_dir, target_is_directory=True)
        except (OSError, NotImplementedError):
            self.skipTest("symlink unsupported")

        self.server.muse_outbox_path = link_dir / "outbox.json"

        with self._env(reader=READER, writer=WRITER):
            status, payload, _ = self._get_outbox()
            self.assertEqual(status, 503)
            self.assertEqual(payload["error"], "outbox_unavailable")

            status, payload, _ = self._post_outbox({"topic": "t", "instruction": "i"})
            self.assertEqual(status, 503)
            self.assertEqual(payload["error"], "outbox_unavailable")

    def test_missing_vault_returns_unavailable(self):
        server = ThreadingHTTPServer(("127.0.0.1", 0), dashboard_api.Handler)
        port = server.server_address[1]
        thread = Thread(target=lambda: server.serve_forever(poll_interval=0.05), daemon=True)
        thread.start()

        try:
            with self._env(reader=READER, writer=WRITER):
                status, payload, _ = self._http("GET", "/api/muse/outbox", token=READER, port=port)
                self.assertEqual(status, 503)
                self.assertEqual(payload["error"], "outbox_unavailable")

                status, payload, _ = self._http(
                    "POST",
                    "/api/muse/ack",
                    body={"task_id": "a", "status": "done"},
                    token=READER,
                    port=port,
                )
                self.assertEqual(status, 503)
                self.assertEqual(payload["error"], "outbox_unavailable")

                status, payload, _ = self._http(
                    "POST",
                    "/api/muse/outbox",
                    body={"topic": "t", "instruction": "i"},
                    token=WRITER,
                    port=port,
                )
                self.assertEqual(status, 503)
                self.assertEqual(payload["error"], "outbox_unavailable")
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=1)


if __name__ == "__main__":
    unittest.main()
