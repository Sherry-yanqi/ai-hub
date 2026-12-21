"""Phase 1B work ledger: task/run facts, null cost, and aggregate-only output."""
import hashlib
import hmac
import io
import json
import os
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path
import tempfile
import unittest
from subprocess import CompletedProcess
from types import SimpleNamespace
from unittest.mock import Mock, patch
from urllib.parse import urlencode

import collect_status
import webhook_deploy
import work_ledger
from scripts import dashboard_api


T0 = datetime(2026, 12, 2, 8, 0, tzinfo=timezone.utc)
SHA_A = "a" * 40
SHA_B = "b" * 40
SECRET = "test-webhook-secret"
SECRETS = (
    "PRIVATE_NOTE_SENTINEL",
    "INJECTED_LEDGER_LOG",
    "/synthetic/secret/path",
    "outcome_reason",
    "output_ref",
    "extra_json",
    "baseline_code",
    "SENTINEL_BODY",
)


def at(minutes=0, seconds=0):
    return T0 + timedelta(minutes=minutes, seconds=seconds)


def sign(body: bytes) -> str:
    digest = hmac.new(SECRET.encode("utf-8"), body, hashlib.sha256).hexdigest()
    return "sha256=" + digest


class HeaderMap:
    def __init__(self, mapping):
        self.mapping = mapping

    def get(self, key, default=None):
        return self.mapping.get(key, default)


class ScriptedGit:
    def __init__(self):
        self.head = SHA_A
        self.remote = SHA_A
        self.fail_pull = False
        self.dirty = ""
        self.commands = []

    def __call__(self, _repo, args):
        self.commands.append(list(args))
        if args == ["fetch", "origin"]:
            return CompletedProcess(args, 0, "", "")
        if args == ["rev-parse", "origin/main"]:
            return CompletedProcess(args, 0, self.remote + "\n", "")
        if args == ["rev-parse", "HEAD"]:
            return CompletedProcess(args, 0, self.head + "\n", "")
        if args == ["pull", "--ff-only"]:
            if self.fail_pull:
                return CompletedProcess(args, 1, "", "")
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

    def is_ancestor(self, _repo, ancestor, _descendant):
        return ancestor == self.head


class LedgerTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        (self.tmp / "vault").mkdir()
        vault_env = patch.dict(os.environ, {"JARVIS_VAULT_DIR": str(self.tmp / "vault")})
        vault_env.start()
        self.addCleanup(vault_env.stop)
        self.path = self.tmp / "work_ledger.sqlite"
        self.ledger = work_ledger.WorkLedger(self.path)

    def tearDown(self):
        self.ledger.close()

    def raw(self, sql, params=()):
        connection = sqlite3.connect(self.path)
        try:
            return connection.execute(sql, params).fetchall()
        finally:
            connection.close()

    def finish(self, task_id, run_id, result, start, end, **kwargs):
        return self.ledger.finish_run(
            task_id=task_id,
            run_id=run_id,
            result=result,
            started_at=start,
            finished_at=end,
            task_type=kwargs.pop("task_type", "deploy"),
            channel=kwargs.pop("channel", "webhook"),
            module_code=kwargs.pop("module_code", "webhook"),
            platform=kwargs.pop("platform", "local"),
            **kwargs,
        )

    def test_replay_same_run_and_delivery_does_not_increase_counts(self):
        created = self.ledger.record_event(
            event_key="finish-run-1",
            kind="finish",
            recorded_at=at(1),
            task_id="task-1",
            run_id="run-1",
            delivery_id="delivery-100",
            result="failure",
            started_at=at(0),
            finished_at=at(1),
            task_type="deploy",
            channel="webhook",
            module_code="webhook",
            platform="local",
            extra={"log": "INJECTED_LEDGER_LOG", "path": "/synthetic/secret/path"},
        )
        replayed = self.ledger.record_event(
            event_key="finish-run-1",
            kind="finish",
            recorded_at=at(2),
            task_id="task-1",
            run_id="run-1",
            delivery_id="delivery-100",
            result="success",
            started_at=at(0),
            finished_at=at(2),
            task_type="deploy",
            channel="webhook",
            module_code="webhook",
            platform="local",
        )
        other_run = self.ledger.start_run(
            task_id="task-1",
            run_id="run-other",
            delivery_id="delivery-100",
            task_type="deploy",
            channel="webhook",
            module_code="webhook",
            platform="local",
            started_at=at(3),
        )
        noted = self.ledger.note_delivery("delivery-100")
        aggregate = self.ledger.aggregate(now=at(5))
        self.assertTrue(created["created"])
        self.assertTrue(replayed["replayed"])
        self.assertFalse(replayed["created"])
        self.assertEqual(replayed["run"]["result"], "failure")
        self.assertTrue(other_run["replayed"])
        self.assertEqual(other_run["run"]["run_id"], "run-1")
        self.assertTrue(noted["replayed"])
        self.assertEqual(noted["run"]["run_id"], "run-1")
        self.assertEqual(aggregate["totals"]["task_count"], 1)
        self.assertEqual(aggregate["totals"]["run_count"], 1)
        self.assertEqual(aggregate["totals"]["failure_count"], 1)
        self.assertEqual(self.raw("SELECT COUNT(*) FROM events")[0][0], 1)
        self.assertNotIn("INJECTED_LEDGER_LOG", json.dumps(aggregate))

    def test_failure_then_retry_is_one_task_and_locates_success(self):
        self.finish("task-1", "run-fail", "failure", at(0), at(1), delivery_id="delivery-fail")
        self.finish("task-1", "run-ok", "success", at(2), at(4), delivery_id="delivery-ok")
        conflict = self.ledger.finish_run(
            task_id="task-1",
            run_id="run-fail",
            result="success",
            finished_at=at(9),
        )
        aggregate = self.ledger.aggregate(now=at(10))
        located = self.ledger.locate_run("task-1", "run-fail")
        self.assertTrue(conflict["replayed"])
        self.assertEqual(conflict["run"]["result"], "failure")
        self.assertEqual(aggregate["totals"]["task_count"], 1)
        self.assertEqual(aggregate["totals"]["run_count"], 2)
        self.assertEqual(aggregate["totals"]["failure_count"], 1)
        self.assertEqual(aggregate["totals"]["success_count"], 1)
        self.assertEqual(aggregate["totals"]["failure_rate"], 0.5)
        self.assertEqual(aggregate["totals"]["machine_duration_seconds"], 180.0)
        self.assertNotIn("attainment_rate", aggregate)
        self.assertEqual(located["found"], True)
        self.assertEqual(located["result"], "failure")
        self.assertEqual(located["task_count"], 1)
        self.assertEqual(located["run_count"], 2)
        self.assertEqual(located["succeeded_run_id"], "run-ok")
        self.assertEqual(located["succeeded_result"], "success")

    def test_three_retries_count_as_one_evaluated_task(self):
        self.ledger.set_optimization_plan(
            "opt-1",
            baseline_code="step-count",
            observation_due_at=at(-10),
            channel="manual",
            module_code="ledger",
            platform="local",
            now=at(-20),
        )
        for index, result in enumerate(("failure", "failure", "success")):
            self.finish(
                "opt-1",
                f"run-{index}",
                result,
                at(index),
                at(index, seconds=30),
                task_type="optimize",
                channel="manual",
                module_code="ledger",
            )
        self.ledger.evaluate_task(
            "opt-1",
            "missed",
            reason="PRIVATE_NOTE_SENTINEL",
            saved_labor_seconds=None,
            evaluated_at=at(20),
        )
        aggregate = self.ledger.aggregate(now=at(30))
        self.assertEqual(aggregate["totals"]["task_count"], 1)
        self.assertEqual(aggregate["totals"]["run_count"], 3)
        self.assertEqual(aggregate["totals"]["failure_rate"], round(2 / 3, 6))
        self.assertEqual(aggregate["evaluated_task_count"], 1)
        self.assertEqual(aggregate["attained_task_count"], 0)
        self.assertEqual(aggregate["attainment_rate"], 0.0)
        self.assertEqual(aggregate["evaluation_due_count"], 1)
        self.assertEqual(aggregate["evaluation_covered_count"], 1)
        self.assertEqual(aggregate["evaluation_coverage"], 1.0)
        self.assertEqual(
            aggregate["evaluation_coverage_denominator"],
            "optimize_tasks_past_observation_due",
        )
        self.assertNotIn("saved_labor_seconds", aggregate["totals"])
        self.assertNotIn("PRIVATE_NOTE_SENTINEL", json.dumps(aggregate, ensure_ascii=False))

    def test_unknown_cost_stays_null_and_unverified_zero_is_not_stored(self):
        self.finish("task-1", "run-plain", "success", at(0), at(1))
        self.finish(
            "task-1",
            "run-zero",
            "success",
            at(2),
            at(3),
            cost_amount=0,
            cost_verified=False,
            cost_currency="USD",
        )
        plain = self.raw("SELECT cost_amount, cost_verified FROM runs WHERE run_id = ?", ("run-plain",))[0]
        zero = self.raw("SELECT cost_amount, cost_verified FROM runs WHERE run_id = ?", ("run-zero",))[0]
        projected = self.ledger.get_run("task-1", "run-zero")
        encoded = json.dumps(self.ledger.aggregate(now=at(5)), ensure_ascii=False)
        self.assertIsNone(plain[0])
        self.assertIsNone(zero[0])
        self.assertNotEqual(zero[0], 0)
        self.assertEqual(zero[1], 0)
        self.assertIsNone(projected["cost_amount"])
        self.assertIsNone(projected["cost_currency"])
        self.assertIsNone(projected["cost_tier"])
        self.assertNotIn("cost_amount", encoded)
        self.assertNotIn("cost_currency", encoded)
        self.assertNotIn("cost_tier", encoded)

    def test_verified_zero_stays_zero_and_labor_is_separate_from_runtime(self):
        self.ledger.set_optimization_plan(
            "opt-1",
            baseline_code="step-count",
            observation_due_at=at(-5),
            channel="manual",
            module_code="ledger",
            now=at(-10),
        )
        self.finish(
            "opt-1",
            "run-1",
            "success",
            at(0),
            at(0, seconds=10),
            task_type="optimize",
            channel="manual",
            module_code="ledger",
            cost_amount=0,
            cost_currency="CNY",
            cost_tier="free",
            cost_verified=True,
        )
        self.ledger.evaluate_task("opt-1", "met", reason="步骤从三步变成一步", saved_labor_seconds=90, evaluated_at=at(5))
        stored = self.raw("SELECT cost_amount, cost_verified FROM runs WHERE run_id = ?", ("run-1",))[0]
        projected = self.ledger.get_run("opt-1", "run-1")
        aggregate = self.ledger.aggregate(now=at(6))
        self.assertEqual(stored[0], 0)
        self.assertEqual(stored[1], 1)
        self.assertEqual(projected["cost_amount"], 0.0)
        self.assertEqual(aggregate["totals"]["machine_duration_seconds"], 10.0)
        self.assertEqual(aggregate["totals"]["saved_labor_seconds"], 90.0)
        self.assertEqual(aggregate["attainment_rate"], 1.0)
        self.assertNotIn("步骤从三步变成一步", json.dumps(aggregate, ensure_ascii=False))

    def test_aggregate_drops_injected_sensitive_fields(self):
        self.finish("task-1", "run-1", "failure", at(0), at(1), output_ref="/synthetic/secret/path")
        self.finish("task-1", "run-2", "success", at(2), at(3), output_ref="repo:ai-hub")
        self.ledger.close()
        connection = sqlite3.connect(self.path)
        connection.execute("UPDATE tasks SET outcome_reason = ?, baseline_code = ?", ("PRIVATE_NOTE_SENTINEL", "hidden-note"))
        connection.execute("UPDATE runs SET output_ref = ? WHERE run_id = ?", ("/synthetic/secret/path", "run-1"))
        connection.execute("ALTER TABLE tasks ADD COLUMN secret_note TEXT")
        connection.execute("UPDATE tasks SET secret_note = ?", ("INJECTED_LEDGER_LOG",))
        connection.execute(
            """
            INSERT INTO runs (
                task_id, run_id, channel, platform, task_type, module_code, action,
                started_at, finished_at, duration_seconds, result, cost_amount, cost_verified, output_ref
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                "task-1", "run-poison", "webhook", "local", "leak text", "PRIVATE NOTE",
                "deploy", "2026-12-02T08:00:00+00:00", "2026-12-02T08:01:00+00:00",
                9, "failure", 0, 0, "/synthetic/secret/path",
            ),
        )
        connection.execute(
            "INSERT INTO events (event_key, kind, result, recorded_at, extra_json) VALUES (?, ?, ?, ?, ?)",
            ("evt-poison", "replay", "failure", "2026-12-02T08:02:00+00:00", "{\"log\":\"INJECTED_LEDGER_LOG\"}"),
        )
        connection.commit()
        connection.close()
        self.ledger = work_ledger.WorkLedger(self.path)
        aggregate = self.ledger.aggregate(now=at(10))
        encoded = json.dumps(aggregate, ensure_ascii=False)
        for secret in SECRETS:
            self.assertNotIn(secret, encoded)
        self.assertNotIn("repo:ai-hub", encoded)
        self.assertNotIn("delivery-100", encoded)
        self.assertEqual(aggregate["totals"]["task_count"], 1)
        self.assertEqual(aggregate["totals"]["run_count"], 2)
        self.assertEqual(aggregate["totals"]["failure_rate"], 0.5)
        self.assertEqual(self.raw("SELECT output_ref FROM runs WHERE run_id = ?", ("run-2",))[0][0], "repo:ai-hub")

    def test_coverage_uses_only_optimize_tasks_past_the_observation_window(self):
        past = at(-1440)
        future = at(1440)
        for task_id, due in (("opt-met", past), ("opt-open", past), ("opt-early", future)):
            self.ledger.set_optimization_plan(
                task_id,
                baseline_code="step-count",
                observation_due_at=due,
                channel="manual",
                module_code="ledger",
                now=at(-2000),
            )
        self.finish("opt-met", "run-met", "success", at(0), at(0, seconds=4), task_type="optimize", channel="manual", module_code="ledger")
        self.finish("opt-open", "run-open", "success", at(1), at(1, seconds=4), task_type="optimize", channel="manual", module_code="ledger")
        self.finish("opt-early", "run-early", "success", at(2), at(2, seconds=4), task_type="optimize", channel="manual", module_code="ledger")
        self.finish("query-1", "run-query", "success", at(3), at(3, seconds=4), task_type="query", channel="local_script", module_code="status")
        self.ledger.evaluate_task("opt-met", "exceeded", reason="PRIVATE_NOTE_SENTINEL", saved_labor_seconds=30, evaluated_at=at(4))
        self.ledger.evaluate_task("opt-early", "missed", reason="还没到观察期", saved_labor_seconds=None, evaluated_at=at(4))
        with self.assertRaises(work_ledger.LedgerRejected):
            self.ledger.evaluate_task("query-1", "met", reason="不该评价", evaluated_at=at(4))
        with self.assertRaises(work_ledger.LedgerRejected):
            self.ledger.set_optimization_plan(
                "opt-met",
                baseline_code="too-late",
                observation_due_at=future,
                channel="manual",
                module_code="ledger",
                now=at(5),
            )
        aggregate = self.ledger.aggregate(now=at(6))
        self.assertEqual(aggregate["totals"]["task_count"], 4)
        self.assertEqual(aggregate["evaluated_task_count"], 2)
        self.assertEqual(aggregate["attained_task_count"], 1)
        self.assertEqual(aggregate["attainment_rate"], 0.5)
        self.assertEqual(aggregate["evaluation_due_count"], 2)
        self.assertEqual(aggregate["evaluation_covered_count"], 1)
        self.assertEqual(aggregate["evaluation_coverage"], 0.5)
        self.assertEqual(aggregate["totals"]["saved_labor_seconds"], 30.0)
        self.assertEqual(aggregate["totals"]["failure_rate"], 0.0)
        self.assertNotIn("PRIVATE_NOTE_SENTINEL", json.dumps(aggregate, ensure_ascii=False))
        self.assertNotIn("还没到观察期", json.dumps(aggregate, ensure_ascii=False))

    def test_canceled_and_unknown_do_not_inflate_the_failure_rate(self):
        self.ledger.start_run(
            task_id="task-1",
            run_id="run-open",
            task_type="local",
            channel="manual",
            module_code="ledger",
            platform="local",
            started_at=at(0),
        )
        self.finish("task-1", "run-cancel", "canceled", at(1), at(2), task_type="local", channel="manual", module_code="ledger")
        self.finish("task-1", "run-fail", "failure", at(3), at(3, seconds=5), task_type="local", channel="manual", module_code="ledger")
        aggregate = self.ledger.aggregate(now=at(4))
        totals = aggregate["totals"]
        self.assertEqual(totals["task_count"], 1)
        self.assertEqual(totals["run_count"], 3)
        self.assertEqual(totals["unknown_count"], 1)
        self.assertEqual(totals["canceled_count"], 1)
        self.assertEqual(totals["failure_count"], 1)
        self.assertEqual(totals["terminal_run_count"], 2)
        self.assertEqual(totals["failure_rate"], 0.5)
        self.assertEqual(totals["machine_duration_seconds"], 65.0)

    def test_absolute_output_path_is_not_stored(self):
        self.finish("task-1", "run-1", "success", at(0), at(1), output_ref="/synthetic/secret/path")
        self.assertIsNone(self.raw("SELECT output_ref FROM runs")[0][0])
        self.assertNotIn("/synthetic/secret/path", json.dumps(self.ledger.aggregate(now=at(2))))


class CollectionAndGuardTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        (self.tmp / "vault").mkdir()
        vault_env = patch.dict(os.environ, {"JARVIS_VAULT_DIR": str(self.tmp / "vault")})
        vault_env.start()
        self.addCleanup(vault_env.stop)
        self.path = self.tmp / "work_ledger.sqlite"
        self.vault_file = self.tmp / "vault" / "ledger" / "work_ledger.sqlite"
        self.vault_existed = self.vault_file.exists()
        self.vault_mtime = self.vault_file.stat().st_mtime_ns if self.vault_existed else None

    def tearDown(self):
        if self.vault_existed:
            self.assertEqual(self.vault_file.stat().st_mtime_ns, self.vault_mtime)
        else:
            self.assertFalse(self.vault_file.exists())

    def test_collection_stays_off_unless_explicitly_enabled(self):
        with patch.dict(os.environ, {"AI_HUB_WORK_LEDGER_PATH": str(self.path)}, clear=False):
            os.environ.pop("AI_HUB_WORK_LEDGER_RECORD_LOCAL", None)
            self.assertFalse(collect_status.maybe_record_collection(T0, finished_at=at(seconds=1)))
        self.assertFalse(self.path.exists())
        with patch.dict(
            os.environ,
            {
                "AI_HUB_WORK_LEDGER_PATH": str(self.path),
                "AI_HUB_WORK_LEDGER_RECORD_LOCAL": "1",
                "AI_HUB_WORK_LEDGER_PLATFORM": "local",
            },
            clear=False,
        ):
            self.assertTrue(collect_status.maybe_record_collection(T0, result="success", finished_at=at(seconds=2)))
            self.assertTrue(collect_status.maybe_record_collection(T0, result="failure", finished_at=at(seconds=3)))
            self.assertTrue(collect_status.maybe_record_collection(at(seconds=30), result="failure", finished_at=at(seconds=32)))
        ledger = work_ledger.WorkLedger(self.path)
        try:
            aggregate = ledger.aggregate(now=at(1))
        finally:
            ledger.close()
        self.assertEqual(aggregate["totals"]["task_count"], 1)
        self.assertEqual(aggregate["totals"]["run_count"], 2)
        self.assertEqual(aggregate["totals"]["failure_rate"], 0.5)
        self.assertEqual(aggregate["groups"][0]["task_type"], "query")
        self.assertEqual(aggregate["groups"][0]["module_code"], "status")
        self.assertNotIn("attainment_rate", aggregate)
        self.assertIsNone(self.raw_cost())

    def test_ci_cannot_write_or_read_the_production_ledger(self):
        with patch.dict(os.environ, {"GITHUB_ACTIONS": "true", "CI": "true"}, clear=False):
            with self.assertRaises(work_ledger.LedgerWriteDenied):
                work_ledger.WorkLedger(self.vault_file)
            hidden = work_ledger.read_aggregate(self.vault_file, now=T0)
            self.assertFalse(hidden["available"])
            self.assertNotIn("attainment_rate", hidden)
        with patch.dict(
            os.environ,
            {
                "GITHUB_ACTIONS": "true",
                "CI": "true",
                "AI_HUB_WORK_LEDGER_PATH": str(self.vault_file),
                "AI_HUB_WORK_LEDGER_RECORD_LOCAL": "1",
            },
            clear=False,
        ):
            self.assertFalse(collect_status.maybe_record_collection(T0, finished_at=at(seconds=1)))
            with self.assertRaises(work_ledger.LedgerWriteDenied):
                work_ledger.open_configured()
        with patch.dict(
            os.environ,
            {"GITHUB_ACTIONS": "true", "CI": "true", "AI_HUB_WORK_LEDGER_PATH": str(self.path)},
            clear=False,
        ):
            ledger = work_ledger.open_configured()
            self.assertIsNotNone(ledger)
            ledger.close()
        self.assertTrue(self.path.exists())
        missing = self.tmp / "missing.sqlite"
        self.assertFalse(work_ledger.read_aggregate(missing, now=T0)["available"])
        self.assertFalse(missing.exists())

    def raw_cost(self):
        connection = sqlite3.connect(self.path)
        try:
            return connection.execute("SELECT cost_amount FROM runs").fetchone()[0]
        finally:
            connection.close()


class WebhookLedgerTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        (self.tmp / "vault").mkdir()
        vault_env = patch.dict(os.environ, {"JARVIS_VAULT_DIR": str(self.tmp / "vault")})
        vault_env.start()
        self.addCleanup(vault_env.stop)
        self.path = self.tmp / "work_ledger.sqlite"
        self.ledger = work_ledger.WorkLedger(self.path)
        self.repo = self.tmp / "ai-hub"
        self.other = self.tmp / "investment-research-system"
        (self.repo / ".git").mkdir(parents=True)
        (self.other / ".git").mkdir(parents=True)
        self.git = ScriptedGit()
        self.logs = []
        self.service = webhook_deploy.DeployService(
            webhook_deploy.DeliveryStore(self.tmp / "state.json"),
            repos={"ai-hub": self.repo, "investment-research-system": self.other},
            secret_loader=lambda: SECRET,
            run_git=self.git,
            run_status=lambda _repo: 0,
            is_ancestor=self.git.is_ancestor,
            log=self.logs.append,
            clock=lambda: T0,
            work_ledger=self.ledger,
        )

    def tearDown(self):
        self.ledger.close()

    def deploy(self, after, delivery):
        body = json.dumps({
            "ref": "refs/heads/main",
            "after": after,
            "repository": {"name": "ai-hub", "full_name": "Sherry-yanqi/ai-hub"},
            "note": "SENTINEL_BODY",
        }).encode("utf-8")
        headers = HeaderMap({
            "Content-Length": str(len(body)),
            "X-Hub-Signature-256": sign(body),
            "X-GitHub-Event": "push",
            "X-GitHub-Delivery": delivery,
        })
        code, payload, job = self.service.accept(headers, body)
        result = self.service.run_job(job) if job else None
        return code, payload, job, result

    def test_failed_deploy_retry_and_duplicate_delivery_share_one_task(self):
        self.git.remote = SHA_B
        self.git.fail_pull = True
        code, payload, job, failed = self.deploy(SHA_B, "delivery-100")
        self.assertEqual(code, 202)
        self.assertEqual(failed["deploy_result"], "failed")
        self.assertNotIn("run_id", payload)
        self.git.fail_pull = False
        recovered = self.service.compensate("ai-hub", SHA_B)
        self.assertTrue(recovered["commit_landed"])
        replay_body = json.dumps({
            "ref": "refs/heads/main",
            "after": SHA_A,
            "repository": {"name": "ai-hub", "full_name": "Sherry-yanqi/ai-hub"},
            "note": "SENTINEL_BODY",
        }).encode("utf-8")
        code2, payload2, job2 = self.service.accept(HeaderMap({
            "Content-Length": str(len(replay_body)),
            "X-Hub-Signature-256": sign(replay_body),
            "X-GitHub-Event": "push",
            "X-GitHub-Delivery": "delivery-100",
        }), replay_body)
        self.assertEqual(code2, 200)
        self.assertIsNone(job2)
        self.assertEqual(payload2["delivery_id"], "delivery-100")
        self.service.run_job(job)
        aggregate = self.ledger.aggregate(now=at(5))
        located = self.ledger.locate_run(f"deploy-ai-hub-{SHA_B}", "dlv-delivery-100")
        self.assertEqual(aggregate["totals"]["task_count"], 1)
        self.assertEqual(aggregate["totals"]["run_count"], 2)
        self.assertEqual(aggregate["totals"]["failure_rate"], 0.5)
        self.assertEqual(located["result"], "failure")
        self.assertEqual(located["succeeded_run_id"], "compensate-1")
        self.assertEqual(located["succeeded_result"], "success")
        self.assertNotIn(b"SENTINEL_BODY", self.path.read_bytes())
        for secret in SECRETS:
            self.assertNotIn(secret, json.dumps(aggregate))

    def test_rollback_is_recorded_and_a_ledger_error_does_not_fail_deploy(self):
        self.git.remote = SHA_A
        self.deploy(SHA_A, "delivery-aaa")
        accepted = self.service.record_acceptance(
            "ai-hub",
            version_id=SHA_A,
            responded_version_id=SHA_A,
            accepted_at=T0.isoformat(),
            ok=True,
        )
        self.assertTrue(accepted["release_accepted"])
        self.git.remote = SHA_B
        self.deploy(SHA_B, "delivery-bbb")
        auth = self.tmp / "rollback-auth.json"
        auth.write_text(json.dumps({
            "target_sha": SHA_A,
            "source_sha": SHA_B,
            "reason": "ledger-test",
            "task_id": "ledger-task",
            "expires_at": 9999999999,
            "operator": "tester",
            "status": "pending",
        }), encoding="utf-8")
        os.environ["AI_HUB_ROLLBACK_AUTH_PATH"] = str(auth)
        self.addCleanup(lambda: os.environ.pop("AI_HUB_ROLLBACK_AUTH_PATH", None))
        rolled = self.service.rollback("ai-hub")
        self.assertTrue(rolled["commit_landed"])
        self.assertEqual(self.git.head, SHA_A)
        actions = [row[0] for row in sqlite3.connect(self.path).execute("SELECT action FROM runs ORDER BY run_id")]
        sqlite3.connect(self.path).close()
        self.assertIn("rollback", actions)
        aggregate = self.ledger.aggregate(now=at(1))
        self.assertEqual(aggregate["totals"]["run_count"], 3)
        self.assertEqual(aggregate["totals"]["task_count"], 2)
        self.assertEqual(aggregate["totals"]["failure_rate"], 0.0)

        boom_logs = []

        class Boom:
            def record_event(self, **_kwargs):
                raise RuntimeError("PRIVATE_NOTE_SENTINEL")

            def note_delivery(self, _delivery_id):
                raise RuntimeError("PRIVATE_NOTE_SENTINEL")

        self.service.work_ledger = Boom()
        self.service.log = boom_logs.append
        self.git.remote = SHA_B
        code, _payload, job, result = self.deploy(SHA_B, "delivery-ccc")
        self.assertEqual(code, 202)
        self.assertTrue(result["commit_landed"])
        self.assertIn("WARN ledger_deploy_skipped", boom_logs)
        self.assertNotIn("PRIVATE_NOTE_SENTINEL", "\n".join(boom_logs))
        self.service.run_job(job)
        self.assertEqual(self.ledger.aggregate(now=at(2))["totals"]["run_count"], 3)

    def test_build_service_ignores_a_production_path_in_ci(self):
        vault_file = self.tmp / "vault" / "ledger" / "work_ledger.sqlite"
        existed = vault_file.exists()
        with patch.dict(
            os.environ,
            {
                "GITHUB_ACTIONS": "true",
                "CI": "true",
                "AI_HUB_WORK_LEDGER_PATH": str(vault_file),
                "AI_HUB_DEPLOY_STATE": str(self.tmp / "state.json"),
            },
            clear=False,
        ):
            service = webhook_deploy.build_service()
        self.assertIsNone(service.work_ledger)
        if not existed:
            self.assertFalse(vault_file.exists())


class DashboardLedgerTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        vault_env = patch.dict(os.environ, {"JARVIS_VAULT_DIR": str(self.tmp / "vault")})
        vault_env.start()
        self.addCleanup(vault_env.stop)
        self.root = self.tmp / "repo"
        self.vault = self.tmp / "vault"
        self.root.mkdir()
        self.vault.mkdir()

    def request(self, data, source):
        handler = dashboard_api.Handler.__new__(dashboard_api.Handler)
        handler.server = SimpleNamespace(dashboard=data)
        handler.path = "/api/dashboard?" + urlencode({"source": source})
        handler.send_response = Mock()
        handler.send_header = Mock()
        handler.end_headers = Mock()
        handler.wfile = io.BytesIO()
        handler.do_GET()
        return handler.send_response.call_args.args[0], json.loads(handler.wfile.getvalue())

    def test_disabled_ledger_is_a_closed_empty_aggregate(self):
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("AI_HUB_WORK_LEDGER_PATH", None)
            data = dashboard_api.DashboardData(self.root, self.vault, Mock())
            status, body = self.request(data, "work_ledger")
        self.assertEqual(status, 200)
        payload = body["data"]
        self.assertFalse(payload["available"])
        self.assertEqual(payload["evaluation_coverage_denominator"], "optimize_tasks_past_observation_due")
        self.assertEqual(payload["totals"]["task_count"], 0)
        self.assertIsNone(payload["totals"]["failure_rate"])
        self.assertNotIn("attainment_rate", payload)
        self.assertEqual(payload["groups"], [])

    def test_dashboard_aggregate_does_not_emit_injected_sensitive_fields(self):
        path = self.tmp / "work_ledger.sqlite"
        ledger = work_ledger.WorkLedger(path)
        ledger.set_optimization_plan(
            "opt-1",
            baseline_code="step-count",
            observation_due_at=at(-10),
            channel="manual",
            module_code="ledger",
            now=at(-20),
        )
        ledger.finish_run(
            task_id="opt-1",
            run_id="run-fail",
            result="failure",
            started_at=at(0),
            finished_at=at(1),
            task_type="optimize",
            channel="manual",
            module_code="ledger",
            platform="local",
            delivery_id="delivery-100",
            output_ref="/synthetic/secret/path",
        )
        ledger.finish_run(
            task_id="opt-1",
            run_id="run-ok",
            result="success",
            started_at=at(2),
            finished_at=at(3),
            task_type="optimize",
            channel="manual",
            module_code="ledger",
            platform="local",
        )
        ledger.evaluate_task("opt-1", "met", reason="PRIVATE_NOTE_SENTINEL", saved_labor_seconds=15, evaluated_at=at(4))
        ledger.record_event(
            event_key="evt-note",
            kind="replay",
            recorded_at=at(5),
            task_id="opt-1",
            run_id="run-fail",
            extra={"log": "INJECTED_LEDGER_LOG", "path": "/synthetic/secret/path"},
        )
        ledger.close()
        connection = sqlite3.connect(path)
        connection.execute("UPDATE tasks SET outcome_reason = ?", ("PRIVATE_NOTE_SENTINEL",))
        connection.execute("UPDATE runs SET output_ref = ?", ("/synthetic/secret/path",))
        connection.execute("ALTER TABLE runs ADD COLUMN secret_note TEXT")
        connection.execute("UPDATE runs SET secret_note = ?", ("INJECTED_LEDGER_LOG",))
        connection.commit()
        connection.close()
        data = dashboard_api.DashboardData(self.root, self.vault, Mock(), ledger_path=path)
        status, body = self.request(data, "work_ledger")
        encoded = json.dumps(body, ensure_ascii=False)
        self.assertEqual(status, 200)
        payload = body["data"]
        self.assertTrue(payload["available"])
        self.assertEqual(payload["totals"]["task_count"], 1)
        self.assertEqual(payload["totals"]["run_count"], 2)
        self.assertEqual(payload["totals"]["failure_rate"], 0.5)
        self.assertEqual(payload["attainment_rate"], 1.0)
        self.assertEqual(payload["evaluation_coverage_denominator"], "optimize_tasks_past_observation_due")
        self.assertEqual(payload["totals"]["machine_duration_seconds"], 120.0)
        self.assertEqual(payload["totals"]["saved_labor_seconds"], 15.0)
        for secret in SECRETS:
            self.assertNotIn(secret, encoded)
        self.assertNotIn("delivery-100", encoded)
        self.assertNotIn("opt-1", encoded)
        self.assertNotIn("run-fail", encoded)
