"""Phase 1A-2 webhook persistence, idempotency, and SHA reconciliation."""
import hashlib
import hmac
import io
import json
import os
from contextlib import redirect_stdout
from datetime import datetime, timezone
from pathlib import Path
import tempfile
import threading
import unittest
from subprocess import CompletedProcess
from types import SimpleNamespace

import webhook_deploy


NOW = datetime(2026, 12, 2, 8, 0, tzinfo=timezone.utc)
SHA_A = "a" * 40
SHA_B = "b" * 40
SECRET = "test-webhook-secret"
DELIVERY = "delivery-100"


def sign(body: bytes, secret: str = SECRET) -> str:
    digest = hmac.new(secret.encode("utf-8"), body, hashlib.sha256).hexdigest()
    return "sha256=" + digest


def push_body(after: str, *, full_name: str = "Sherry-yanqi/ai-hub", ref: str = "refs/heads/main", note: str = "") -> bytes:
    payload = {
        "ref": ref,
        "after": after,
        "repository": {"name": full_name.rsplit("/", 1)[-1], "full_name": full_name},
    }
    if note:
        payload["note"] = note
    return json.dumps(payload).encode("utf-8")


class HeaderMap:
    def __init__(self, mapping):
        self.mapping = mapping

    def get(self, key, default=None):
        return self.mapping.get(key, default)


class FakeGit:
    def __init__(self):
        self.head = SHA_A
        self.remote = SHA_A
        self.commands = []
        self.dirty = ""
        self.ancestor_unknown = False

    def __call__(self, _repo, args):
        self.commands.append(list(args))
        if args == ["fetch", "origin"]:
            return CompletedProcess(args, 0, "", "")
        if args == ["rev-parse", "origin/main"]:
            return CompletedProcess(args, 0, self.remote + "\n", "")
        if args == ["rev-parse", "HEAD"]:
            return CompletedProcess(args, 0, self.head + "\n", "")
        if args == ["pull", "--ff-only"]:
            self.head = self.remote
            return CompletedProcess(args, 0, "", "")
        if args[:2] == ["reset", "--hard"]:
            self.head = args[2]
            return CompletedProcess(args, 0, "", "")
        if args == ["status", "--porcelain"]:
            return CompletedProcess(args, 0, self.dirty, "")
        if len(args) >= 2 and args[0] == "rev-parse" and args[1] == "--verify":
            sha = args[2].split("^", 1)[0]
            return CompletedProcess(args, 0, sha + "\n", "")
        return CompletedProcess(args, 1, "", "")

    def is_ancestor(self, _repo, ancestor, descendant):
        if self.ancestor_unknown:
            return None
        if ancestor == SHA_A and descendant == SHA_B:
            return True
        if ancestor == SHA_B and descendant == SHA_A:
            return False
        if ancestor == descendant:
            return True
        return False


class WebhookDeployTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.repo = self.tmp / "ai-hub"
        self.other = self.tmp / "investment-research-system"
        (self.repo / ".git").mkdir(parents=True)
        (self.other / ".git").mkdir(parents=True)
        self.store = webhook_deploy.DeliveryStore(self.tmp / "state.json")
        self.git = FakeGit()
        self.status_codes = []
        self.logs = []
        self.seen_during_status = {}

        def run_status(_repo_dir):
            state = json.loads(self.store.path.read_text(encoding="utf-8"))
            repo_state = state["repos"]["ai-hub"]
            self.seen_during_status = {
                "landed_sha": repo_state.get("landed_sha"),
                "running_state": repo_state.get("running_state"),
                "acceptance_state": repo_state.get("acceptance_state"),
            }
            code = self.status_codes.pop(0) if self.status_codes else 0
            return code

        self.service = webhook_deploy.DeployService(
            self.store,
            repos={"ai-hub": self.repo, "investment-research-system": self.other},
            secret_loader=lambda: SECRET,
            run_git=self.git,
            run_status=run_status,
            is_ancestor=self.git.is_ancestor,
            log=self.logs.append,
            clock=lambda: NOW,
        )
        self.auth_path = self.tmp / "rollback-auth.json"
        self._write_rollback_auth(SHA_A)
        os.environ["AI_HUB_ROLLBACK_AUTH_PATH"] = str(self.auth_path)
        self.addCleanup(lambda: os.environ.pop("AI_HUB_ROLLBACK_AUTH_PATH", None))

    def _write_rollback_auth(self, target_sha, *, status="pending", source_sha=None, expires_at=None):
        import time
        payload = {
            "target_sha": target_sha,
            "source_sha": source_sha or SHA_B,
            "reason": "test-rollback",
            "task_id": "test-task",
            "expires_at": expires_at if expires_at is not None else time.time() + 3600,
            "operator": "tester",
            "status": status,
        }
        self.auth_path.write_text(json.dumps(payload), encoding="utf-8")
        return payload


    def _headers(self, body: bytes, *, delivery: str = DELIVERY, event: str = "push", signature: str | None = None):
        return HeaderMap({
            "Content-Length": str(len(body)),
            "X-Hub-Signature-256": signature if signature is not None else sign(body),
            "X-GitHub-Event": event,
            "X-GitHub-Delivery": delivery,
        })

    def _deploy(self, after: str, *, delivery: str = DELIVERY, full_name: str = "Sherry-yanqi/ai-hub", ref: str = "refs/heads/main", note: str = ""):
        body = push_body(after, full_name=full_name, ref=ref, note=note)
        code, payload, job = self.service.accept(self._headers(body, delivery=delivery), body)
        result = self.service.run_job(job) if job else None
        return code, payload, job, result

    def test_duplicate_delivery_returns_original_and_does_not_redeploy(self):
        self.git.remote = SHA_B
        code, payload, job, result = self._deploy(SHA_B, note="SENTINEL_BODY")
        self.assertEqual(code, 202)
        self.assertIsNotNone(job)
        self.assertFalse(payload["release_accepted"])
        self.assertTrue(result["commit_landed"])
        commands_after_first = list(self.git.commands)
        state_text = self.store.path.read_text(encoding="utf-8")
        self.assertNotIn("SENTINEL_BODY", state_text)
        self.assertNotIn("SENTINEL_BODY", "\n".join(self.logs))

        replay = push_body(SHA_A, note="SENTINEL_REPLAY")
        code2, payload2, job2 = self.service.accept(self._headers(replay), replay)
        self.assertEqual(code2, 200)
        self.assertIsNone(job2)
        self.assertEqual(payload2["delivery_id"], DELIVERY)
        self.assertEqual(payload2["target_sha"], SHA_B)
        self.assertEqual(payload2["deployed_sha"], SHA_B)
        self.assertFalse(payload2["release_accepted"])
        self.assertEqual(self.git.commands, commands_after_first)
        self.assertEqual(self.git.head, SHA_B)
        self.assertNotIn("SENTINEL_REPLAY", self.store.path.read_text(encoding="utf-8"))

    def test_missed_notification_is_pending_and_reconcile_lands_the_target(self):
        self.git.remote = SHA_A
        self._deploy(SHA_A, delivery="delivery-aaa")
        self.assertEqual(self.store.load()["repos"]["ai-hub"]["landed_sha"], SHA_A)
        gap = webhook_deploy.assess_pending(self.store.load()["repos"]["ai-hub"], SHA_B)
        self.assertTrue(gap["pending_deploy"])
        self.assertEqual(gap["reason"], "target_not_landed")
        self.assertEqual(gap["target_sha"], SHA_B)

        self.git.remote = SHA_B
        commands_before = len(self.git.commands)
        recovered = self.service.compensate("ai-hub", SHA_B)
        followed = self.git.commands[commands_before:]
        self.assertTrue(recovered["commit_landed"])
        self.assertFalse(recovered["release_accepted"])
        self.assertEqual(self.git.head, SHA_B)
        self.assertIn(["pull", "--ff-only"], followed)
        self.assertNotIn(["reset", "--hard", SHA_B], followed)
        self.assertEqual(self.store.load()["repos"]["ai-hub"]["landed_sha"], SHA_B)
        self.assertEqual(self.store.load()["repos"]["ai-hub"]["last_action"], "compensate")
        synced = webhook_deploy.assess_pending(self.store.load()["repos"]["ai-hub"], SHA_B)
        self.assertFalse(synced["pending_deploy"])

    def test_landed_sha_survives_status_collection_failure_as_pending(self):
        self.git.remote = SHA_B
        self.status_codes.append(1)
        _code, _payload, _job, result = self._deploy(SHA_B)
        repo = self.store.load()["repos"]["ai-hub"]
        delivery = self.store.load()["deliveries"][DELIVERY]
        self.assertEqual(self.seen_during_status["landed_sha"], SHA_B)
        self.assertEqual(self.seen_during_status["running_state"], "pending_confirmation")
        self.assertEqual(result["deployed_sha"], SHA_B)
        self.assertEqual(result["running_state"], "pending_confirmation")
        self.assertEqual(result["acceptance_state"], "pending_confirmation")
        self.assertEqual(repo["landed_sha"], SHA_B)
        self.assertEqual(repo["running_state"], "pending_confirmation")
        self.assertEqual(repo["acceptance_state"], "pending_confirmation")
        self.assertNotEqual(repo["acceptance_state"], "accepted")
        self.assertFalse(delivery["release_accepted"])
        self.assertIsNone(repo["last_accepted_sha"])

    def test_older_delivery_does_not_roll_the_worktree_back(self):
        self.git.remote = SHA_B
        self._deploy(SHA_B, delivery="delivery-new")
        self.assertEqual(self.git.head, SHA_B)
        self.git.remote = SHA_B
        commands_before = len(self.git.commands)
        code, payload, job, result = self._deploy(SHA_A, delivery="delivery-old")
        followed = self.git.commands[commands_before:]
        self.assertEqual(code, 202)
        self.assertEqual(result["deploy_result"], "mismatch")
        self.assertFalse(result["commit_landed"])
        self.assertNotIn(["pull", "--ff-only"], followed)
        self.assertFalse(any(command[:2] == ["reset", "--hard"] for command in followed))
        self.assertEqual(self.git.head, SHA_B)
        self.assertEqual(self.store.load()["repos"]["ai-hub"]["landed_sha"], SHA_B)
        self.assertEqual(payload["target_sha"], SHA_A)

        self.git.remote = SHA_A
        self.git.ancestor_unknown = False
        commands_before = len(self.git.commands)
        _code, _payload, _job, blocked = self._deploy(SHA_A, delivery="delivery-ancestor")
        followed = self.git.commands[commands_before:]
        self.assertEqual(blocked["deploy_result"], "rejected_rollback")
        self.assertNotIn(["pull", "--ff-only"], followed)
        self.assertFalse(any(command[:2] == ["reset", "--hard"] for command in followed))
        self.assertEqual(self.store.load()["repos"]["ai-hub"]["landed_sha"], SHA_B)

    def test_unknown_ancestry_does_not_move_the_worktree(self):
        self.git.remote = SHA_B
        self._deploy(SHA_B, delivery="delivery-new")
        self.git.remote = SHA_A
        self.git.ancestor_unknown = True
        commands_before = len(self.git.commands)
        _code, _payload, _job, held = self._deploy(SHA_A, delivery="delivery-unknown")
        followed = self.git.commands[commands_before:]
        self.assertEqual(held["deploy_result"], "held")
        self.assertNotIn(["pull", "--ff-only"], followed)
        self.assertEqual(self.git.head, SHA_B)
        self.assertEqual(self.store.load()["repos"]["ai-hub"]["landed_sha"], SHA_B)

    def test_acceptance_is_bound_to_the_landed_responding_version(self):
        self.git.remote = SHA_B
        self._deploy(SHA_B)
        rejected = self.service.record_acceptance(
            "ai-hub", version_id=SHA_A, responded_version_id=SHA_A,
            accepted_at=NOW.isoformat(), ok=True,
        )
        self.assertFalse(rejected["release_accepted"])
        self.assertNotEqual(self.store.load()["repos"]["ai-hub"]["acceptance_state"], "accepted")
        self.assertIsNone(self.store.load()["repos"]["ai-hub"]["last_accepted_sha"])

        accepted = self.service.record_acceptance(
            "ai-hub", version_id=SHA_B, responded_version_id=SHA_B,
            accepted_at="2026-12-02T09:00:00+00:00", ok=True,
        )
        self.assertTrue(accepted["release_accepted"])
        self.assertEqual(self.store.load()["repos"]["ai-hub"]["last_accepted_sha"], SHA_B)

    def test_rollback_reuses_deploy_checks_and_refuses_a_dirty_tree(self):
        self.git.remote = SHA_A
        self._deploy(SHA_A, delivery="delivery-a")
        self.service.record_acceptance(
            "ai-hub", version_id=SHA_A, responded_version_id=SHA_A,
            accepted_at="2026-12-02T08:10:00+00:00", ok=True,
        )
        self.git.remote = SHA_B
        self._deploy(SHA_B, delivery="delivery-b")
        self.assertEqual(self.store.load()["repos"]["ai-hub"]["landed_sha"], SHA_B)
        self.assertEqual(self.store.load()["repos"]["ai-hub"]["last_accepted_sha"], SHA_A)
        self.assertNotEqual(self.store.load()["repos"]["ai-hub"]["acceptance_state"], "accepted")

        self.git.dirty = " M SENTINEL_DIRTY_PATH\n"
        commands_before = len(self.git.commands)
        dirty = self.service.rollback("ai-hub")
        followed = self.git.commands[commands_before:]
        self.assertFalse(dirty["ok"])
        self.assertEqual(dirty["deploy_reason"], "dirty_worktree")
        self.assertFalse(any(command[:2] == ["reset", "--hard"] for command in followed))
        self.assertNotIn("SENTINEL_DIRTY_PATH", json.dumps(dirty))
        self.assertEqual(self.git.head, SHA_B)

        self.git.dirty = ""
        self._write_rollback_auth(SHA_A)
        commands_before = len(self.git.commands)
        rolled = self.service.rollback("ai-hub")
        followed = self.git.commands[commands_before:]
        self.assertTrue(rolled["commit_landed"])
        self.assertFalse(rolled["release_accepted"])
        self.assertEqual(self.git.head, SHA_A)
        self.assertIn(["reset", "--hard", SHA_A], followed)
        self.assertNotIn(["pull", "--ff-only"], followed)
        self.assertEqual(self.store.load()["repos"]["ai-hub"]["landed_sha"], SHA_A)
        self.assertEqual(self.store.load()["repos"]["ai-hub"]["last_action"], "rollback")

    def test_invalid_signature_oversized_body_and_identity_do_not_deploy(self):
        body = push_body(SHA_B, note="SENTINEL_BODY")
        code, payload, job = self.service.accept(self._headers(body, signature="sha256=" + "ab" * 32), body)
        self.assertEqual((code, job), (401, None))
        self.assertEqual(payload["error"], "invalid_signature")
        self.assertFalse(self.store.path.exists())
        self.assertNotIn("SENTINEL_BODY", "\n".join(self.logs))
        self.assertEqual(self.git.commands, [])

        huge = HeaderMap({"Content-Length": str(webhook_deploy.MAX_BODY_BYTES + 1)})
        status, error, data = webhook_deploy.limited_body(huge, io.BytesIO(b"unused"))
        self.assertEqual(status, 413)
        self.assertEqual(error["error"], "body_too_large")
        self.assertEqual(data, b"")

        foreign = push_body(SHA_B, full_name="example/ai-hub")
        code, payload, job = self.service.accept(self._headers(foreign, delivery="delivery-foreign"), foreign)
        self.assertEqual(code, 200)
        self.assertIsNone(job)
        self.assertEqual(payload["ignore_reason"], "repository_identity")
        self.assertEqual(self.git.commands, [])

        branch = push_body(SHA_B, ref="refs/heads/codex/topic")
        code, payload, job = self.service.accept(self._headers(branch, delivery="delivery-branch"), branch)
        self.assertIsNone(job)
        self.assertEqual(payload["ignore_reason"], "target_branch")
        self.assertEqual(self.git.commands, [])

    def test_persist_failure_is_not_acknowledged_as_accepted(self):
        self.store._write = lambda _state: False
        body = push_body(SHA_B)
        code, payload, job = self.service.accept(self._headers(body), body)
        self.assertEqual(code, 500)
        self.assertIsNone(job)
        self.assertFalse(payload["ok"])
        self.assertEqual(payload["error"], "persist_failed")
        self.assertNotIn("release_accepted", payload)
        self.assertEqual(self.git.commands, [])

    def test_handler_flushes_the_ack_before_deploy_and_stays_on_loopback(self):
        order = []
        body = push_body(SHA_B)
        handler = webhook_deploy.Handler.__new__(webhook_deploy.Handler)
        handler.server = SimpleNamespace(service=self.service, max_body=webhook_deploy.MAX_BODY_BYTES)
        handler.path = "/ai-hub/webhook"
        handler.headers = self._headers(body)
        handler.rfile = io.BytesIO(body)
        handler.requestline = "POST /ai-hub/webhook"
        handler.send_response = lambda code: order.append(("status", code))
        handler.send_header = lambda *_args: None
        handler.end_headers = lambda: None

        class Tracking(io.BytesIO):
            def flush(self):
                order.append("flush")
                super().flush()

        handler.wfile = Tracking()
        original = self.service.run_job

        def run_job(job):
            self.assertIn(b"release_accepted", handler.wfile.getvalue())
            order.append("deploy")
            return original(job)

        self.service.run_job = run_job
        self.git.remote = SHA_B
        handler.do_POST()
        self.assertEqual(order[0], ("status", 202))
        self.assertLess(order.index("flush"), order.index("deploy"))
        self.assertEqual(webhook_deploy.BIND_ADDRESS, "127.0.0.1")
        self.assertNotEqual(webhook_deploy.BIND_ADDRESS, "0.0.0.0")

    def test_same_repository_deploys_are_serialized(self):
        locks = webhook_deploy.RepoLocks()
        order = []
        entered = threading.Event()
        release = threading.Event()

        def worker(name):
            with locks.lock_for("ai-hub"):
                order.append("enter-" + name)
                if name == "first":
                    entered.set()
                    self.assertTrue(release.wait(2))
                order.append("leave-" + name)

        first = threading.Thread(target=worker, args=("first",))
        second = threading.Thread(target=worker, args=("second",))
        first.start()
        self.assertTrue(entered.wait(2))
        second.start()
        self.assertEqual(order, ["enter-first"])
        release.set()
        first.join(2)
        second.join(2)
        self.assertEqual(order, ["enter-first", "leave-first", "enter-second", "leave-second"])

    def test_missing_accepted_version_cannot_roll_back(self):
        result = self.service.rollback("ai-hub")
        self.assertFalse(result["ok"])
        self.assertEqual(result["reason"], "no_accepted_version")
        self.assertEqual(self.git.commands, [])

    def test_cli_rollback_and_compensate_use_the_same_service(self):
        self.git.remote = SHA_B
        with redirect_stdout(io.StringIO()):
            code = webhook_deploy.run_maintenance(
                ["webhook_deploy.py", "compensate", "ai-hub", SHA_B], self.service,
            )
        self.assertEqual(code, 0)
        self.assertEqual(self.git.head, SHA_B)
        self.assertIn(["pull", "--ff-only"], self.git.commands)
        self.assertFalse(any(command[:2] == ["reset", "--hard"] for command in self.git.commands))

        self.service.record_acceptance(
            "ai-hub", version_id=SHA_B, responded_version_id=SHA_B,
            accepted_at="2026-12-02T09:00:00+00:00", ok=True,
        )
        self.git.remote = SHA_A
        self.git.head = SHA_A
        self._deploy(SHA_A, delivery="delivery-cli-a")
        self.service.record_acceptance(
            "ai-hub", version_id=SHA_A, responded_version_id=SHA_A,
            accepted_at="2026-12-02T10:00:00+00:00", ok=True,
        )
        self.git.remote = SHA_B
        self.git.head = SHA_A
        self._deploy(SHA_B, delivery="delivery-cli-b")
        self._write_rollback_auth(SHA_A)
        with redirect_stdout(io.StringIO()):
            code = webhook_deploy.run_maintenance(["webhook_deploy.py", "rollback", "ai-hub"], self.service)
        self.assertEqual(code, 0)
        self.assertEqual(self.git.head, SHA_A)
        self.assertIn(["reset", "--hard", SHA_A], self.git.commands)
        with redirect_stdout(io.StringIO()):
            refused = webhook_deploy.run_maintenance(
                ["webhook_deploy.py", "compensate", "ai-hub", "not-a-sha"], self.service,
            )
        self.assertEqual(refused, 2)


    def test_corrupt_state_rejects_new_deploy(self):
        self.store.path.write_text("{not-json", encoding="utf-8")
        qpath = self.tmp / "quarantine.json"
        os.environ["AI_HUB_WEBHOOK_QUARANTINE"] = str(qpath)
        self.addCleanup(lambda: os.environ.pop("AI_HUB_WEBHOOK_QUARANTINE", None))
        body = push_body(SHA_B)
        code, payload, job = self.service.accept(self._headers(body, delivery="delivery-corrupt"), body)
        self.assertEqual(code, 500)
        self.assertEqual(payload.get("error"), "state_corrupt")
        self.assertIsNone(job)
        self.assertTrue(qpath.exists())

    def test_same_sha_different_delivery_is_idempotent(self):
        self.git.remote = SHA_B
        self._deploy(SHA_B, delivery="delivery-sha-1")
        self.assertEqual(self.store.load()["repos"]["ai-hub"]["landed_sha"], SHA_B)
        body = push_body(SHA_B)
        code, payload, job = self.service.accept(self._headers(body, delivery="delivery-sha-2"), body)
        self.assertEqual(code, 200)
        self.assertIsNone(job)
        self.assertEqual(payload.get("disposition"), "already_landed")
        self.assertEqual(self.git.head, SHA_B)

    def test_uuid_delivery_id_with_mobile_substring_does_not_false_positive(self):
        # UUID whose hex tail contains a cn_mobile-shaped digit run (regression for 502).
        poison_id = "5addaaaa-bbbb-cccc-dddd-013800138000"
        projected = webhook_deploy.public_delivery(
            {
                "delivery_id": poison_id,
                "repo": "ai-hub",
                "ref": webhook_deploy.TARGET_REF,
                "target_sha": SHA_A,
                "disposition": "queued",
            }
        )
        self.assertEqual(projected.get("delivery_id"), poison_id)
        outcome, stored = self.store.get_or_put(
            poison_id,
            {
                "delivery_id": poison_id,
                "repo": "ai-hub",
                "ref": webhook_deploy.TARGET_REF,
                "target_sha": SHA_A,
                "disposition": "queued",
            },
        )
        self.assertEqual(outcome, "created")
        self.assertEqual(stored.get("delivery_id"), poison_id)
        loaded = self.store.load()
        self.assertIn(poison_id, loaded["deliveries"])

    def test_store_read_skips_single_poisoned_delivery_record(self):
        good_id = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
        bad_id = "bbbbbbbb-cccc-dddd-eeee-ffffffffffff"
        # 40-hex target_sha embedding cn_mobile-shaped digits so guard_outbound trips
        # on a non-delivery_id field; _read must skip only this record.
        poison_sha = "aaaaaaaaaaaaaaaaaaaaaaaaa13800138000bbbb"
        self.assertEqual(len(poison_sha), 40)
        state = {
            "schema": 1,
            "deliveries": {
                good_id: {
                    "delivery_id": good_id,
                    "repo": "ai-hub",
                    "ref": webhook_deploy.TARGET_REF,
                    "target_sha": SHA_A,
                    "disposition": "queued",
                },
                bad_id: {
                    "delivery_id": bad_id,
                    "repo": "ai-hub",
                    "ref": webhook_deploy.TARGET_REF,
                    "target_sha": poison_sha,
                    "disposition": "queued",
                },
            },
            "repos": {},
        }
        self.store.path.write_text(json.dumps(state), encoding="utf-8")
        loaded = self.store.load()
        self.assertIn(good_id, loaded["deliveries"])
        self.assertNotIn(bad_id, loaded["deliveries"])
        new_id = "cccccccc-dddd-eeee-ffff-000000000001"
        outcome, stored = self.store.get_or_put(
            new_id,
            {
                "delivery_id": new_id,
                "repo": "ai-hub",
                "ref": webhook_deploy.TARGET_REF,
                "target_sha": SHA_B,
                "disposition": "queued",
            },
        )
        self.assertEqual(outcome, "created")
        self.assertEqual(stored.get("target_sha"), SHA_B)

    def test_public_delivery_still_blocks_sensitive_non_id_fields(self):
        poison_sha = "aaaaaaaaaaaaaaaaaaaaaaaaa13800138000bbbb"
        with self.assertRaises(Exception) as ctx:
            webhook_deploy.public_delivery(
                {
                    "delivery_id": "dddddddd-eeee-ffff-aaaa-111111111111",
                    "repo": "ai-hub",
                    "target_sha": poison_sha,
                    "disposition": "queued",
                }
            )
        self.assertIn("OutboundBlocked", type(ctx.exception).__name__)

    def test_rollback_without_auth_is_rejected(self):
        os.environ.pop("AI_HUB_ROLLBACK_AUTH_PATH", None)
        self.git.remote = SHA_A
        self._deploy(SHA_A, delivery="delivery-auth-a")
        self.service.record_acceptance(
            "ai-hub", version_id=SHA_A, responded_version_id=SHA_A,
            accepted_at="2026-12-02T08:10:00+00:00", ok=True,
        )
        result = self.service.rollback("ai-hub")
        self.assertFalse(result["ok"])
        self.assertEqual(result["reason"], "no_auth_configured")

    def test_rollback_auth_is_consumed(self):
        self.git.remote = SHA_A
        self._deploy(SHA_A, delivery="delivery-consume-a")
        self.service.record_acceptance(
            "ai-hub", version_id=SHA_A, responded_version_id=SHA_A,
            accepted_at="2026-12-02T08:10:00+00:00", ok=True,
        )
        self.git.remote = SHA_B
        self._deploy(SHA_B, delivery="delivery-consume-b")
        self._write_rollback_auth(SHA_A)
        first = self.service.rollback("ai-hub")
        self.assertTrue(first.get("commit_landed"))
        consumed = json.loads(self.auth_path.read_text(encoding="utf-8"))
        self.assertEqual(consumed["status"], "consumed")
        # second rollback without refreshing auth must fail
        self.git.remote = SHA_B
        self._deploy(SHA_B, delivery="delivery-consume-c")
        second = self.service.rollback("ai-hub")
        self.assertFalse(second["ok"])
        self.assertEqual(second["reason"], "auth_not_pending")


if __name__ == "__main__":
    unittest.main()
