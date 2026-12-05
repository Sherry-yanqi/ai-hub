import json
import os

"""webhook_deploy 部署互斥与端口绑定失败的单测。"""
import shutil
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from subprocess import CompletedProcess

import webhook_deploy

NOW = datetime(2026, 12, 5, 2, 0, tzinfo=timezone.utc)
SHA_A = "a" * 40
SHA_B = "b" * 40


class FakeLock:
    def __init__(self, allowed: bool = True):
        self.allowed = allowed
        self.acquired = False
        self.released = False

    def acquire(self) -> bool:
        if self.allowed:
            self.acquired = True
            return True
        return False

    def release(self) -> None:
        if self.acquired:
            self.released = True


class FakeGit:
    def __init__(self):
        self.commands = []

    def __call__(self, _repo, args):
        self.commands.append(list(args))
        if args == ["fetch", "origin"]:
            return CompletedProcess(args, 0, "", "")
        if args == ["rev-parse", "origin/main"]:
            return CompletedProcess(args, 0, SHA_A + "\n", "")
        if args == ["rev-parse", "HEAD"]:
            return CompletedProcess(args, 0, SHA_A + "\n", "")
        return CompletedProcess(args, 0, "", "")

    def is_ancestor(self, _repo, ancestor, descendant):
        return True


class DeployLockTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.repo = self.tmp / "ai-hub"
        (self.repo / ".git").mkdir(parents=True)
        self.store = webhook_deploy.DeliveryStore(self.tmp / "state.json")
        self.git = FakeGit()
        self.logs = []

    def make_service(self, lock_factory):
        return webhook_deploy.DeployService(
            self.store,
            repos={"ai-hub": self.repo},
            secret_loader=lambda: "x",
            run_git=self.git,
            run_status=lambda _repo: 0,
            is_ancestor=self.git.is_ancestor,
            log=self.logs.append,
            clock=lambda: NOW,
            deploy_lock_factory=lock_factory,
        )

    def test_lock_timeout_returns_held(self):
        fake = FakeLock(False)
        service = self.make_service(lambda: fake)
        result = service._run_locked(
            "ai-hub",
            SHA_A,
            mode="forward",
            delivery_id="delivery-lock-timeout",
            action="deploy",
        )
        self.assertEqual(result["deploy_result"], "held")
        self.assertEqual(result["deploy_reason"], "deploy_locked")
        self.assertFalse(fake.released)
        self.assertEqual(self.git.commands, [])

    def test_lock_normal_acquires_and_deploys(self):
        fake = FakeLock(True)
        service = self.make_service(lambda: fake)
        result = service._run_locked(
            "ai-hub",
            SHA_A,
            mode="forward",
            delivery_id="delivery-lock-ok",
            action="deploy",
        )
        self.assertTrue(fake.acquired)
        self.assertTrue(fake.released)
        self.assertTrue(result["commit_landed"])
        self.assertEqual(result["deploy_result"], "already_landed")
        self.assertTrue(self.git.commands)

    def test_rollback_lock_timeout_returns_held(self):
        def mutate(state):
            state["repos"]["ai-hub"] = webhook_deploy._public_repo({"last_accepted_sha": SHA_A})

        self.store.update(mutate)
        auth = self.tmp / "rollback-auth.json"
        auth.write_text(json.dumps({
            "target_sha": SHA_A,
            "source_sha": SHA_B,
            "reason": "lock-test",
            "task_id": "lock-task",
            "expires_at": 9999999999,
            "operator": "tester",
            "status": "pending",
        }), encoding="utf-8")
        os.environ["AI_HUB_ROLLBACK_AUTH_PATH"] = str(auth)
        self.addCleanup(lambda: os.environ.pop("AI_HUB_ROLLBACK_AUTH_PATH", None))
        fake = FakeLock(False)
        service = self.make_service(lambda: fake)
        result = service.rollback("ai-hub")
        self.assertFalse(result["ok"])
        self.assertEqual(result["deploy_result"], "held")
        self.assertEqual(result["deploy_reason"], "deploy_locked")
        self.assertEqual(self.git.commands, [])


class DeployFileLockTests(unittest.TestCase):
    def test_lock_conflict_and_release(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "deploy.lock"
            first = webhook_deploy.DeployFileLock(path=path, timeout=0)
            second = webhook_deploy.DeployFileLock(path=path, timeout=0)
            self.assertTrue(first.acquire())
            self.assertFalse(second.acquire())
            first.release()
            self.assertTrue(second.acquire())
            second.release()


class MainBindTests(unittest.TestCase):
    def test_bind_failure_returns_3(self):
        logs = []
        old_build = webhook_deploy.build_service
        old_http = webhook_deploy.HTTPServer
        old_log = webhook_deploy.log_msg

        webhook_deploy.build_service = lambda: None

        def fake_http(*args, **kwargs):
            raise OSError(98, "Address already in use")

        webhook_deploy.HTTPServer = fake_http
        webhook_deploy.log_msg = lambda msg: logs.append(msg)
        try:
            code = webhook_deploy.main(["prog"])
        finally:
            webhook_deploy.build_service = old_build
            webhook_deploy.HTTPServer = old_http
            webhook_deploy.log_msg = old_log
        self.assertEqual(code, 3)
        self.assertTrue(any(msg.startswith("ERROR") for msg in logs))
