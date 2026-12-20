#!/usr/bin/env python3
"""Minimal work ledger: one task, many runs, aggregate-only dashboard view.

Facts are written by the machine. A person may later mark an optimization
task met, exceeded, or missed. Unknown money stays null and is never stored
as zero. The dashboard projection keeps closed codes and numbers only.

The database lives at ``AI_HUB_WORK_LEDGER_PATH``. Unset means the ledger is
off. GitHub Actions cannot open a path inside ``JARVIS_VAULT_DIR`` for
writing or reading. Production registration is an ECS process with that
variable pointed at ``<VAULT_DIR>/ledger/work_ledger.sqlite``.
"""
from __future__ import annotations

import json
import math
import os
import re
import sqlite3
import threading
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

if __package__:
    from .vault_paths import vault_dir as configured_vault
else:
    from vault_paths import vault_dir as configured_vault

SCHEMA = "work_ledger_aggregate_v1"
COVERAGE_DENOMINATOR = "optimize_tasks_past_observation_due"
ENV_PATH = "AI_HUB_WORK_LEDGER_PATH"
ENV_PLATFORM = "AI_HUB_WORK_LEDGER_PLATFORM"
ENV_RECORD_LOCAL = "AI_HUB_WORK_LEDGER_RECORD_LOCAL"

TASK_TYPES = frozenset({"query", "optimize", "deploy", "local"})
CHANNELS = frozenset({"webhook", "local_script", "ci_pull", "manual"})
PLATFORMS = frozenset({"ecs", "local", "github_actions", "unknown"})
RESULTS = frozenset({"success", "failure", "canceled", "unknown"})
TERMINAL_RESULTS = frozenset({"success", "failure", "canceled"})
OUTCOMES = frozenset({"met", "exceeded", "missed"})
ATTAINED_OUTCOMES = frozenset({"met", "exceeded"})
ACTIONS = frozenset({"deploy", "rollback", "compensate", "local", "manual"})
EVENT_KINDS = frozenset({"start", "finish", "replay"})
COST_TIERS = frozenset({"free", "metered", "subscription"})
CURRENCIES = frozenset({"USD", "CNY"})
DEPLOY_REPOS = frozenset({"ai-hub", "investment-research-system"})
DEPLOY_RESULT_MAP = {
    "landed": "success",
    "already_landed": "success",
    "rejected_rollback": "canceled",
    "held": "unknown",
    "failed": "failure",
    "mismatch": "failure",
}

ID_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,127}")
CODE_RE = re.compile(r"[a-z][a-z0-9_-]{0,31}")
SHA_RE = re.compile(r"[0-9a-f]{40}")
OUTPUT_REF_RE = re.compile(r"[a-z][a-z0-9_:-]{0,63}")

BASE_AGGREGATE_KEYS = frozenset({
    "schema",
    "available",
    "evaluation_coverage_denominator",
    "evaluation_due_count",
    "evaluation_covered_count",
    "evaluation_coverage",
    "evaluated_task_count",
    "groups",
    "totals",
})
ATTAINMENT_KEYS = frozenset({"attainment_rate", "attained_task_count"})
TOTAL_KEYS = frozenset({
    "task_count",
    "run_count",
    "success_count",
    "failure_count",
    "canceled_count",
    "unknown_count",
    "terminal_run_count",
    "failure_rate",
    "machine_duration_seconds",
})
GROUP_KEYS = TOTAL_KEYS | frozenset({"module_code", "channel", "task_type"})
LABOR_KEY = "saved_labor_seconds"

SELECT_TASKS = """
SELECT task_id, task_type, module_code, channel, platform,
       observation_due_at, outcome, saved_labor_seconds
FROM tasks
"""
SELECT_RUNS = """
SELECT task_id, run_id, channel, task_type, module_code,
       started_at, finished_at, duration_seconds, result
FROM runs
"""
SELECT_RUN_DETAIL = """
SELECT task_id, run_id, delivery_id, channel, platform, task_type, module_code,
       action, started_at, finished_at, duration_seconds, result,
       cost_amount, cost_currency, cost_tier, cost_verified
FROM runs
"""


class LedgerError(Exception):
    """The ledger refused to expose or accept a value."""


class LedgerWriteDenied(LedgerError):
    """CI tried to touch the production vault database."""


class LedgerRejected(LedgerError):
    """A caller passed a value outside the closed ledger contract."""


def configured_path(environ: dict | None = None) -> Path | None:
    env = os.environ if environ is None else environ
    raw = env.get(ENV_PATH, "").strip()
    if not raw:
        return None
    return Path(raw)


def configured_platform(environ: dict | None = None) -> str:
    env = os.environ if environ is None else environ
    raw = env.get(ENV_PLATFORM, "").strip()
    if raw in PLATFORMS:
        return raw
    return "unknown"


def ci_environment(environ: dict | None = None) -> bool:
    env = os.environ if environ is None else environ
    if env.get("GITHUB_ACTIONS", "").strip().lower() == "true":
        return True
    return env.get("CI", "").strip().lower() in {"true", "1"}


def under_production_vault(path: Path) -> bool:
    resolved = Path(path).expanduser().resolve(strict=False)
    root = configured_vault().expanduser().resolve(strict=False)
    try:
        resolved.relative_to(root)
    except ValueError:
        return False
    return True


def assert_ledger_writable(path: Path, environ: dict | None = None) -> Path:
    """Reject a production-vault target when this process is CI."""
    if ci_environment(environ) and under_production_vault(path):
        raise LedgerWriteDenied("ci_production_ledger_denied")
    return Path(path)


def empty_aggregate(*, available: bool) -> dict:
    payload = {
        "schema": SCHEMA,
        "available": available,
        "evaluation_coverage_denominator": COVERAGE_DENOMINATOR,
        "evaluation_due_count": 0,
        "evaluation_covered_count": 0,
        "evaluation_coverage": None,
        "evaluated_task_count": 0,
        "groups": [],
        "totals": _totals(0, 0, 0, 0, 0, 0, None),
    }
    _validate_aggregate(payload)
    return payload


def open_configured(environ: dict | None = None) -> WorkLedger | None:
    path = configured_path(environ)
    if path is None:
        return None
    return WorkLedger(path, environ=environ)


def read_aggregate(path: Path, *, now: datetime | None = None, environ: dict | None = None) -> dict:
    """Read-only projection. Missing files and CI vault paths stay empty."""
    if ci_environment(environ) and under_production_vault(path):
        return empty_aggregate(available=False)
    target = Path(path)
    if not target.is_file():
        return empty_aggregate(available=False)
    uri = "file:" + str(target.expanduser().resolve(strict=False)) + "?mode=ro"
    try:
        connection = sqlite3.connect(uri, uri=True, timeout=5)
    except sqlite3.Error:
        return empty_aggregate(available=False)
    try:
        connection.row_factory = sqlite3.Row
        tasks = [dict(row) for row in connection.execute(SELECT_TASKS)]
        runs = [dict(row) for row in connection.execute(SELECT_RUNS)]
    except sqlite3.Error:
        return empty_aggregate(available=False)
    finally:
        connection.close()
    payload = build_aggregate(tasks, runs, _moment(now or datetime.now(timezone.utc)))
    payload["available"] = True
    _validate_aggregate(payload)
    return payload


def record_status_collection(started_at: datetime, finished_at: datetime, result: str) -> bool:
    """One opt-in collection run. Callers gate this with the local flag."""
    try:
        ledger = open_configured()
    except (LedgerError, OSError):
        return False
    if ledger is None:
        return False
    try:
        safe_result = result if result in RESULTS else "unknown"
        started = _moment(started_at)
        day = started.strftime("%Y%m%d")
        run_id = "status-" + started.strftime("%Y%m%dT%H%M%SZ")
        ledger.record_event(
            event_key="finish-" + run_id,
            kind="finish",
            recorded_at=_moment(finished_at),
            task_id="status-" + day,
            run_id=run_id,
            result=safe_result,
            started_at=started,
            finished_at=_moment(finished_at),
            task_type="query",
            channel="local_script",
            platform=configured_platform(),
            module_code="status",
            action="local",
            output_ref="artifact:system-status",
        )
        return True
    except (LedgerError, OSError):
        return False
    finally:
        ledger.close()


def record_deploy_attempt(
    ledger: WorkLedger,
    *,
    repo: str,
    target_sha: str | None,
    delivery_id: str | None,
    run_id: str,
    action: str,
    deploy_result: str | None,
    started_at: datetime,
    finished_at: datetime,
) -> dict | None:
    """Record one deploy, compensate, or rollback attempt. Replays do not add runs."""
    if repo not in DEPLOY_REPOS or not isinstance(target_sha, str) or not SHA_RE.fullmatch(target_sha):
        return None
    mapped = DEPLOY_RESULT_MAP.get(deploy_result or "", "unknown")
    safe_action = action if action in ACTIONS else "deploy"
    safe_delivery = delivery_id if isinstance(delivery_id, str) and ID_RE.fullmatch(delivery_id) else None
    return ledger.record_event(
        event_key="finish-" + run_id,
        kind="finish",
        recorded_at=_moment(finished_at),
        task_id=f"deploy-{repo}-{target_sha}",
        run_id=run_id,
        delivery_id=safe_delivery,
        result=mapped,
        started_at=_moment(started_at),
        finished_at=_moment(finished_at),
        task_type="deploy",
        channel="webhook",
        platform=configured_platform(),
        module_code="webhook",
        action=safe_action,
        output_ref="repo:" + repo,
    )


class WorkLedger:
    def __init__(self, path: Path, environ: dict | None = None):
        self.path = assert_ledger_writable(Path(path), environ)
        parent = self.path.parent
        parent_existed = parent.exists()
        parent.mkdir(parents=True, exist_ok=True)
        if not parent_existed:
            try:
                os.chmod(parent, 0o700)
            except OSError:
                pass
        self._lock = threading.Lock()
        self._conn = sqlite3.connect(
            self.path,
            timeout=5,
            isolation_level=None,
            check_same_thread=False,
        )
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA foreign_keys=ON")
        self._migrate()
        try:
            os.chmod(self.path, 0o600)
        except OSError:
            pass

    def close(self) -> None:
        self._conn.close()

    def start_run(self, **kwargs) -> dict:
        with self._txn():
            return self._start(**kwargs)

    def finish_run(self, **kwargs) -> dict:
        with self._txn():
            return self._finish(**kwargs)

    def record_event(self, *, event_key: str, kind: str, recorded_at: datetime, extra: dict | None = None, **kwargs) -> dict:
        key = _ident(event_key, "event_key")
        if kind not in EVENT_KINDS:
            raise LedgerRejected("event_kind")
        extra_json = _extra_json(extra)
        moment = _stamp(_moment(recorded_at))
        with self._txn():
            existing = self._conn.execute(
                "SELECT task_id, run_id FROM events WHERE event_key = ?",
                (key,),
            ).fetchone()
            if existing is not None:
                run = self._run_detail(existing["task_id"], existing["run_id"])
                return _effect(replayed=True, run=run)
            if kind == "start":
                effect = self._start(**kwargs)
            elif kind == "finish":
                effect = self._finish(**kwargs)
            else:
                effect = self._replay_lookup(kwargs.get("delivery_id"), kwargs.get("task_id"), kwargs.get("run_id"))
            run = effect.get("run") or {}
            raw_delivery = kwargs.get("delivery_id")
            stored_delivery = raw_delivery if isinstance(raw_delivery, str) and ID_RE.fullmatch(raw_delivery) else None
            self._conn.execute(
                """
                INSERT INTO events (
                    event_key, task_id, run_id, delivery_id, kind, result, recorded_at, extra_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    key,
                    run.get("task_id"),
                    run.get("run_id"),
                    stored_delivery,
                    kind,
                    kwargs.get("result") if kwargs.get("result") in RESULTS else None,
                    moment,
                    extra_json,
                ),
            )
            return effect

    def note_delivery(self, delivery_id: str) -> dict:
        """A repeated delivery resolves to the original run and inserts nothing."""
        delivery = _ident(delivery_id, "delivery_id")
        with self._txn():
            return self._replay_lookup(delivery, None, None)

    def set_optimization_plan(
        self,
        task_id: str,
        *,
        baseline_code: str,
        observation_due_at: datetime,
        channel: str,
        module_code: str,
        platform: str | None = None,
        now: datetime | None = None,
    ) -> dict:
        """Baseline and observation window, only before the first run exists."""
        ident = _ident(task_id, "task_id")
        baseline = _code(baseline_code, "baseline_code")
        due = _stamp(_moment(observation_due_at))
        moment = _stamp(_moment(now or datetime.now(timezone.utc)))
        with self._txn():
            runs = self._conn.execute("SELECT run_id FROM runs WHERE task_id = ?", (ident,)).fetchone()
            if runs is not None:
                raise LedgerRejected("plan_after_start")
            task = self._task_row(ident)
            if task is None:
                self._insert_task(
                    ident,
                    task_type="optimize",
                    channel=_member(channel, CHANNELS, "channel"),
                    module_code=_code(module_code, "module_code"),
                    platform=_member(platform or "unknown", PLATFORMS, "platform"),
                    created_at=moment,
                    baseline_code=baseline,
                    observation_due_at=due,
                )
            else:
                if task["task_type"] != "optimize":
                    raise LedgerRejected("not_optimize")
                self._conn.execute(
                    """
                    UPDATE tasks
                    SET baseline_code = ?, observation_due_at = ?
                    WHERE task_id = ?
                    """,
                    (baseline, due, ident),
                )
            return {"task_id": ident, "baseline_code": baseline, "observation_due_at": due}

    def evaluate_task(
        self,
        task_id: str,
        outcome: str,
        *,
        reason: str,
        saved_labor_seconds: int | None = None,
        evaluated_at: datetime | None = None,
    ) -> dict:
        """Optional human close for an optimization task. One task, not one run."""
        ident = _ident(task_id, "task_id")
        if outcome not in OUTCOMES:
            raise LedgerRejected("outcome")
        if not isinstance(reason, str) or not " ".join(reason.split()):
            raise LedgerRejected("reason")
        cleaned = " ".join(reason.split())
        if len(cleaned) > 240:
            raise LedgerRejected("reason")
        labor = _labor(saved_labor_seconds)
        moment = _stamp(_moment(evaluated_at or datetime.now(timezone.utc)))
        with self._txn():
            task = self._task_row(ident)
            if task is None or task["task_type"] != "optimize":
                raise LedgerRejected("not_optimize")
            self._conn.execute(
                """
                UPDATE tasks
                SET outcome = ?, outcome_reason = ?, saved_labor_seconds = ?, evaluated_at = ?
                WHERE task_id = ?
                """,
                (outcome, cleaned, labor, moment, ident),
            )
            return {"task_id": ident, "outcome": outcome, "saved_labor_seconds": labor}

    def aggregate(self, *, now: datetime | None = None) -> dict:
        with self._txn():
            tasks = [dict(row) for row in self._conn.execute(SELECT_TASKS)]
            runs = [dict(row) for row in self._conn.execute(SELECT_RUNS)]
        payload = build_aggregate(tasks, runs, _moment(now or datetime.now(timezone.utc)))
        payload["available"] = True
        _validate_aggregate(payload)
        return payload

    def locate_run(self, task_id: str, run_id: str) -> dict:
        """Closed pointer from one run to that task's latest success, if any."""
        ident = _ident(task_id, "task_id")
        run_ident = _ident(run_id, "run_id")
        with self._txn():
            rows = [
                dict(row)
                for row in self._conn.execute(
                    SELECT_RUN_DETAIL + " WHERE task_id = ? ORDER BY run_id",
                    (ident,),
                )
            ]
        match = next((row for row in rows if row["run_id"] == run_ident), None)
        if match is None:
            return {"found": False, "task_id": ident, "run_id": run_ident}
        successes = [row for row in rows if row["result"] == "success"]
        latest_pool = [row for row in rows if row["result"] in TERMINAL_RESULTS] or rows
        success = max(successes, key=_run_order) if successes else None
        latest = max(latest_pool, key=_run_order)
        return {
            "found": True,
            "task_id": ident,
            "run_id": run_ident,
            "result": match["result"] if match["result"] in RESULTS else "unknown",
            "task_count": 1,
            "run_count": len(rows),
            "succeeded_run_id": success["run_id"] if success else None,
            "succeeded_result": "success" if success else None,
            "latest_run_id": latest["run_id"],
            "latest_result": latest["result"] if latest["result"] in RESULTS else "unknown",
        }

    def get_run(self, task_id: str, run_id: str) -> dict | None:
        with self._txn():
            return self._run_detail(task_id, run_id)

    def _migrate(self) -> None:
        self._conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS tasks (
                task_id TEXT PRIMARY KEY,
                task_type TEXT NOT NULL,
                module_code TEXT NOT NULL,
                channel TEXT NOT NULL,
                platform TEXT NOT NULL,
                created_at TEXT NOT NULL,
                baseline_code TEXT,
                observation_due_at TEXT,
                outcome TEXT,
                outcome_reason TEXT,
                saved_labor_seconds INTEGER,
                evaluated_at TEXT
            );
            CREATE TABLE IF NOT EXISTS runs (
                task_id TEXT NOT NULL,
                run_id TEXT NOT NULL,
                delivery_id TEXT,
                channel TEXT NOT NULL,
                platform TEXT NOT NULL,
                task_type TEXT NOT NULL,
                module_code TEXT NOT NULL,
                action TEXT,
                started_at TEXT NOT NULL,
                finished_at TEXT,
                duration_seconds REAL,
                result TEXT NOT NULL,
                cost_amount REAL,
                cost_currency TEXT,
                cost_tier TEXT,
                cost_verified INTEGER NOT NULL DEFAULT 0,
                output_ref TEXT,
                PRIMARY KEY (task_id, run_id)
            );
            CREATE UNIQUE INDEX IF NOT EXISTS runs_delivery_unique
                ON runs(delivery_id) WHERE delivery_id IS NOT NULL;
            CREATE TABLE IF NOT EXISTS events (
                event_key TEXT PRIMARY KEY,
                task_id TEXT,
                run_id TEXT,
                delivery_id TEXT,
                kind TEXT NOT NULL,
                result TEXT,
                recorded_at TEXT NOT NULL,
                extra_json TEXT
            );
            """
        )

    @contextmanager
    def _txn(self):
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                yield
            except Exception:
                self._conn.execute("ROLLBACK")
                raise
            else:
                self._conn.execute("COMMIT")

    def _start(
        self,
        *,
        task_id: str,
        run_id: str,
        task_type: str,
        channel: str,
        module_code: str,
        started_at: datetime,
        platform: str | None = None,
        delivery_id: str | None = None,
        action: str | None = None,
        output_ref: str | None = None,
        baseline_code: str | None = None,
        observation_due_at: datetime | None = None,
        cost_amount: object = None,
        cost_currency: str | None = None,
        cost_tier: str | None = None,
        cost_verified: bool = False,
    ) -> dict:
        ident = _ident(task_id, "task_id")
        run_ident = _ident(run_id, "run_id")
        delivery = _optional_ident(delivery_id, "delivery_id")
        existing = self._run_by_identity(ident, run_ident, delivery)
        if existing is not None:
            return _effect(replayed=True, run=self._public_run(existing))
        classification = self._ensure_task(
            ident,
            task_type=task_type,
            channel=channel,
            module_code=module_code,
            platform=platform or "unknown",
            created_at=_stamp(_moment(started_at)),
            baseline_code=baseline_code,
            observation_due_at=observation_due_at,
        )
        self._insert_run(
            classification,
            run_id=run_ident,
            delivery_id=delivery,
            action=action,
            started_at=_stamp(_moment(started_at)),
            finished_at=None,
            duration_seconds=None,
            result="unknown",
            output_ref=_output_ref(output_ref),
            cost=_normalize_cost(cost_amount, cost_currency, cost_tier, cost_verified),
        )
        return _effect(created=True, run=self._run_detail(ident, run_ident))

    def _finish(
        self,
        *,
        task_id: str,
        run_id: str,
        result: str,
        finished_at: datetime,
        started_at: datetime | None = None,
        task_type: str | None = None,
        channel: str | None = None,
        module_code: str | None = None,
        platform: str | None = None,
        delivery_id: str | None = None,
        action: str | None = None,
        output_ref: str | None = None,
        cost_amount: object = None,
        cost_currency: str | None = None,
        cost_tier: str | None = None,
        cost_verified: bool = False,
    ) -> dict:
        if result not in RESULTS:
            raise LedgerRejected("result")
        ident = _ident(task_id, "task_id")
        run_ident = _ident(run_id, "run_id")
        delivery = _optional_ident(delivery_id, "delivery_id")
        existing = self._run_by_identity(ident, run_ident, delivery)
        cost = _normalize_cost(cost_amount, cost_currency, cost_tier, cost_verified)
        finished = _moment(finished_at)
        if existing is not None:
            if _closed_run(existing):
                return _effect(replayed=True, run=self._public_run(existing))
            duration = _elapsed(existing["started_at"], finished)
            self._conn.execute(
                """
                UPDATE runs
                SET result = ?, finished_at = ?, duration_seconds = ?,
                    cost_amount = ?, cost_currency = ?, cost_tier = ?, cost_verified = ?,
                    output_ref = COALESCE(?, output_ref)
                WHERE task_id = ? AND run_id = ?
                """,
                (
                    result,
                    _stamp(finished),
                    duration,
                    cost[0],
                    cost[1],
                    cost[2],
                    cost[3],
                    _output_ref(output_ref),
                    existing["task_id"],
                    existing["run_id"],
                ),
            )
            return _effect(updated=True, run=self._run_detail(existing["task_id"], existing["run_id"]))
        if started_at is None or task_type is None or channel is None or module_code is None:
            raise LedgerRejected("finish_without_start")
        classification = self._ensure_task(
            ident,
            task_type=task_type,
            channel=channel,
            module_code=module_code,
            platform=platform or "unknown",
            created_at=_stamp(_moment(started_at)),
            baseline_code=None,
            observation_due_at=None,
        )
        started = _moment(started_at)
        self._insert_run(
            classification,
            run_id=run_ident,
            delivery_id=delivery,
            action=action,
            started_at=_stamp(started),
            finished_at=_stamp(finished),
            duration_seconds=_elapsed(_stamp(started), finished),
            result=result,
            output_ref=_output_ref(output_ref),
            cost=cost,
        )
        return _effect(created=True, run=self._run_detail(ident, run_ident))

    def _replay_lookup(self, delivery_id: object, task_id: object, run_id: object) -> dict:
        delivery = _optional_ident(delivery_id, "delivery_id") if delivery_id is not None else None
        row = None
        if delivery is not None:
            row = self._conn.execute(
                SELECT_RUN_DETAIL + " WHERE delivery_id = ?",
                (delivery,),
            ).fetchone()
        elif isinstance(task_id, str) and isinstance(run_id, str):
            row = self._conn.execute(
                SELECT_RUN_DETAIL + " WHERE task_id = ? AND run_id = ?",
                (_ident(task_id, "task_id"), _ident(run_id, "run_id")),
            ).fetchone()
        if row is None:
            return _effect(replayed=True, run=None)
        return _effect(replayed=True, run=self._public_run(row))

    def _ensure_task(
        self,
        task_id: str,
        *,
        task_type: str,
        channel: str,
        module_code: str,
        platform: str,
        created_at: str,
        baseline_code: str | None,
        observation_due_at: datetime | None,
    ) -> dict:
        existing = self._task_row(task_id)
        if existing is not None:
            return existing
        kind = _member(task_type, TASK_TYPES, "task_type")
        baseline = None
        due = None
        if baseline_code is not None or observation_due_at is not None:
            if kind != "optimize" or baseline_code is None or observation_due_at is None:
                raise LedgerRejected("plan")
            baseline = _code(baseline_code, "baseline_code")
            due = _stamp(_moment(observation_due_at))
        self._insert_task(
            task_id,
            task_type=kind,
            channel=_member(channel, CHANNELS, "channel"),
            module_code=_code(module_code, "module_code"),
            platform=_member(platform, PLATFORMS, "platform"),
            created_at=created_at,
            baseline_code=baseline,
            observation_due_at=due,
        )
        return self._task_row(task_id)

    def _insert_task(
        self,
        task_id: str,
        *,
        task_type: str,
        channel: str,
        module_code: str,
        platform: str,
        created_at: str,
        baseline_code: str | None,
        observation_due_at: str | None,
    ) -> None:
        self._conn.execute(
            """
            INSERT INTO tasks (
                task_id, task_type, module_code, channel, platform, created_at,
                baseline_code, observation_due_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (task_id, task_type, module_code, channel, platform, created_at, baseline_code, observation_due_at),
        )

    def _insert_run(
        self,
        task: sqlite3.Row | dict,
        *,
        run_id: str,
        delivery_id: str | None,
        action: str | None,
        started_at: str,
        finished_at: str | None,
        duration_seconds: float | None,
        result: str,
        output_ref: str | None,
        cost: tuple,
    ) -> None:
        safe_action = action if action in ACTIONS else None
        self._conn.execute(
            """
            INSERT INTO runs (
                task_id, run_id, delivery_id, channel, platform, task_type, module_code,
                action, started_at, finished_at, duration_seconds, result,
                cost_amount, cost_currency, cost_tier, cost_verified, output_ref
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                task["task_id"],
                run_id,
                delivery_id,
                task["channel"],
                task["platform"],
                task["task_type"],
                task["module_code"],
                safe_action,
                started_at,
                finished_at,
                duration_seconds,
                result,
                cost[0],
                cost[1],
                cost[2],
                cost[3],
                output_ref,
            ),
        )

    def _task_row(self, task_id: str) -> sqlite3.Row | None:
        return self._conn.execute("SELECT * FROM tasks WHERE task_id = ?", (task_id,)).fetchone()

    def _run_by_identity(self, task_id: str, run_id: str, delivery_id: str | None) -> sqlite3.Row | None:
        row = self._conn.execute(
            SELECT_RUN_DETAIL + " WHERE task_id = ? AND run_id = ?",
            (task_id, run_id),
        ).fetchone()
        if row is not None:
            return row
        if delivery_id is None:
            return None
        return self._conn.execute(
            SELECT_RUN_DETAIL + " WHERE delivery_id = ?",
            (delivery_id,),
        ).fetchone()

    def _run_detail(self, task_id: object, run_id: object) -> dict | None:
        if not isinstance(task_id, str) or not isinstance(run_id, str):
            return None
        row = self._conn.execute(
            SELECT_RUN_DETAIL + " WHERE task_id = ? AND run_id = ?",
            (task_id, run_id),
        ).fetchone()
        if row is None:
            return None
        return self._public_run(row)

    def _public_run(self, row: sqlite3.Row | dict) -> dict:
        verified = row["cost_verified"] == 1
        amount = _number(row["cost_amount"]) if verified else None
        return {
            "task_id": row["task_id"],
            "run_id": row["run_id"],
            "delivery_id": row["delivery_id"],
            "channel": row["channel"],
            "platform": row["platform"],
            "task_type": row["task_type"],
            "module_code": row["module_code"],
            "action": row["action"],
            "started_at": row["started_at"],
            "finished_at": row["finished_at"],
            "duration_seconds": _number(row["duration_seconds"]),
            "result": row["result"] if row["result"] in RESULTS else "unknown",
            "cost_amount": amount,
            "cost_currency": row["cost_currency"] if verified and amount is not None else None,
            "cost_tier": row["cost_tier"] if verified and row["cost_tier"] in COST_TIERS else None,
        }


def build_aggregate(tasks: list[dict], runs: list[dict], now: datetime) -> dict:
    moment = _moment(now)
    groups: dict[tuple[str, str, str], dict] = {}
    counted_runs: list[dict] = []
    for run in runs:
        module_code = run.get("module_code")
        channel = run.get("channel")
        task_type = run.get("task_type")
        result = run.get("result")
        if not isinstance(module_code, str) or not CODE_RE.fullmatch(module_code):
            continue
        if channel not in CHANNELS or task_type not in TASK_TYPES or result not in RESULTS:
            continue
        key = (module_code, channel, task_type)
        bucket = groups.get(key)
        if bucket is None:
            bucket = {
                "module_code": module_code,
                "channel": channel,
                "task_type": task_type,
                "tasks": set(),
                "success_count": 0,
                "failure_count": 0,
                "canceled_count": 0,
                "unknown_count": 0,
                "durations": [],
            }
            groups[key] = bucket
        task_id = run.get("task_id")
        if isinstance(task_id, str):
            bucket["tasks"].add(task_id)
        bucket[result + "_count"] = bucket.get(result + "_count", 0) + 1
        duration = _number(run.get("duration_seconds"))
        if duration is not None:
            bucket["durations"].append(duration)
        counted_runs.append(run)

    task_labor: dict[tuple[str, str, str], list[float]] = {}
    due = 0
    covered = 0
    evaluated = 0
    attained = 0
    labor_values: list[float] = []
    for task in tasks:
        task_type = task.get("task_type")
        outcome = task.get("outcome")
        if task_type not in TASK_TYPES:
            continue
        if outcome in OUTCOMES:
            evaluated += 1
            if outcome in ATTAINED_OUTCOMES:
                attained += 1
            labor = task.get("saved_labor_seconds")
            if isinstance(labor, int) and not isinstance(labor, bool) and labor >= 0:
                labor_values.append(float(labor))
                module_code = task.get("module_code")
                channel = task.get("channel")
                if isinstance(module_code, str) and CODE_RE.fullmatch(module_code) and channel in CHANNELS:
                    task_labor.setdefault((module_code, channel, task_type), []).append(float(labor))
        if task_type != "optimize":
            continue
        due_at = _parse_stamp(task.get("observation_due_at"))
        if due_at is None or due_at > moment:
            continue
        due += 1
        if outcome in OUTCOMES:
            covered += 1

    group_rows = []
    total_success = total_failure = total_canceled = total_unknown = 0
    total_tasks: set[str] = set()
    total_durations: list[float] = []
    for key in sorted(groups):
        bucket = groups[key]
        success = bucket["success_count"]
        failure = bucket["failure_count"]
        canceled = bucket["canceled_count"]
        unknown = bucket["unknown_count"]
        terminal = success + failure + canceled
        row = {
            "module_code": bucket["module_code"],
            "channel": bucket["channel"],
            "task_type": bucket["task_type"],
            "task_count": len(bucket["tasks"]),
            "run_count": success + failure + canceled + unknown,
            "success_count": success,
            "failure_count": failure,
            "canceled_count": canceled,
            "unknown_count": unknown,
            "terminal_run_count": terminal,
            "failure_rate": _ratio(failure, terminal),
            "machine_duration_seconds": _sum_duration(bucket["durations"]),
        }
        labor_for_group = task_labor.get(key)
        if labor_for_group:
            row[LABOR_KEY] = _sum_duration(labor_for_group)
        group_rows.append(row)
        total_success += success
        total_failure += failure
        total_canceled += canceled
        total_unknown += unknown
        total_tasks.update(bucket["tasks"])
        total_durations.extend(bucket["durations"])

    terminal = total_success + total_failure + total_canceled
    totals = _totals(
        len(total_tasks),
        len(counted_runs),
        total_success,
        total_failure,
        total_canceled,
        total_unknown,
        _sum_duration(total_durations),
    )
    if labor_values:
        totals[LABOR_KEY] = _sum_duration(labor_values)
    payload = {
        "schema": SCHEMA,
        "available": True,
        "evaluation_coverage_denominator": COVERAGE_DENOMINATOR,
        "evaluation_due_count": due,
        "evaluation_covered_count": covered,
        "evaluation_coverage": _ratio(covered, due),
        "evaluated_task_count": evaluated,
        "groups": group_rows,
        "totals": totals,
    }
    if evaluated > 0:
        payload["attained_task_count"] = attained
        payload["attainment_rate"] = _ratio(attained, evaluated)
    return payload


def _totals(tasks: int, runs: int, success: int, failure: int, canceled: int, unknown: int, duration: float | None) -> dict:
    terminal = success + failure + canceled
    return {
        "task_count": tasks,
        "run_count": runs,
        "success_count": success,
        "failure_count": failure,
        "canceled_count": canceled,
        "unknown_count": unknown,
        "terminal_run_count": terminal,
        "failure_rate": _ratio(failure, terminal),
        "machine_duration_seconds": duration,
    }


def _validate_aggregate(payload: dict) -> None:
    keys = set(payload)
    if not BASE_AGGREGATE_KEYS <= keys or not keys <= (BASE_AGGREGATE_KEYS | ATTAINMENT_KEYS):
        raise LedgerError("aggregate_keys")
    evaluated = payload["evaluated_task_count"]
    if evaluated == 0 and ATTAINMENT_KEYS & keys:
        raise LedgerError("attainment_without_evaluation")
    if isinstance(evaluated, int) and not isinstance(evaluated, bool) and evaluated > 0 and not ATTAINMENT_KEYS <= keys:
        raise LedgerError("attainment_missing")
    if payload["schema"] != SCHEMA or payload["evaluation_coverage_denominator"] != COVERAGE_DENOMINATOR:
        raise LedgerError("aggregate_contract")
    if not isinstance(payload["available"], bool):
        raise LedgerError("aggregate_contract")
    _validate_counts(payload["totals"], TOTAL_KEYS)
    if not isinstance(payload["groups"], list):
        raise LedgerError("aggregate_contract")
    for group in payload["groups"]:
        _validate_counts(group, GROUP_KEYS)
        for name in ("module_code", "channel", "task_type"):
            if not isinstance(group[name], str) or not CODE_RE.fullmatch(group[name]):
                raise LedgerError("aggregate_contract")
            if name == "channel" and group[name] not in CHANNELS:
                raise LedgerError("aggregate_contract")
            if name == "task_type" and group[name] not in TASK_TYPES:
                raise LedgerError("aggregate_contract")
    for name in ("evaluation_due_count", "evaluation_covered_count", "evaluated_task_count"):
        if isinstance(payload[name], bool) or not isinstance(payload[name], int) or payload[name] < 0:
            raise LedgerError("aggregate_contract")
    for name in ("evaluation_coverage", "attainment_rate"):
        if name in payload:
            _optional_number(payload[name])


def _validate_counts(section: dict, allowed: frozenset[str]) -> None:
    keys = set(section)
    if not TOTAL_KEYS <= keys or not keys <= (allowed | {LABOR_KEY}):
        raise LedgerError("aggregate_contract")
    for name in TOTAL_KEYS:
        if name in {"failure_rate", "machine_duration_seconds"}:
            _optional_number(section[name])
        elif isinstance(section[name], bool) or not isinstance(section[name], int) or section[name] < 0:
            raise LedgerError("aggregate_contract")
    if LABOR_KEY in section:
        _optional_number(section[LABOR_KEY])
        if section[LABOR_KEY] is None:
            raise LedgerError("aggregate_contract")


def _optional_number(value: object) -> None:
    if value is None:
        return
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise LedgerError("aggregate_contract")
    if isinstance(value, float) and not math.isfinite(value):
        raise LedgerError("aggregate_contract")


def _effect(*, created: bool = False, updated: bool = False, replayed: bool = False, run: dict | None = None) -> dict:
    return {"created": created, "updated": updated, "replayed": replayed, "run": run}


def _closed_run(row: sqlite3.Row | dict) -> bool:
    return row["finished_at"] is not None or row["result"] != "unknown"


def _run_order(row: dict) -> tuple:
    return (row.get("finished_at") or "", row.get("started_at") or "", row.get("run_id") or "")


def _normalize_cost(amount: object, currency: object, tier: object, verified: object) -> tuple:
    """Unverified money is stored as null, including a caller-supplied zero."""
    if verified is not True:
        return None, None, None, 0
    tier_value = tier if tier in COST_TIERS else None
    if amount is None:
        if tier_value is None:
            return None, None, None, 0
        return None, None, tier_value, 1
    if isinstance(amount, bool) or not isinstance(amount, (int, float)):
        return None, None, None, 0
    if isinstance(amount, float) and not math.isfinite(amount):
        return None, None, None, 0
    if amount < 0 or currency not in CURRENCIES:
        return None, None, None, 0
    return float(amount), currency, tier_value, 1


def _labor(value: object) -> int | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise LedgerRejected("saved_labor_seconds")
    return value


def _extra_json(extra: dict | None) -> str | None:
    if extra is None:
        return None
    if not isinstance(extra, dict):
        raise LedgerRejected("extra")
    encoded = json.dumps(extra, ensure_ascii=False, separators=(",", ":"))
    if len(encoded) > 4000:
        raise LedgerRejected("extra")
    return encoded


def _ident(value: object, label: str) -> str:
    if not isinstance(value, str) or not ID_RE.fullmatch(value):
        raise LedgerRejected(label)
    return value


def _optional_ident(value: object, label: str) -> str | None:
    if value is None:
        return None
    return _ident(value, label)


def _member(value: object, allowed: frozenset[str], label: str) -> str:
    if not isinstance(value, str) or value not in allowed:
        raise LedgerRejected(label)
    return value


def _code(value: object, label: str) -> str:
    if not isinstance(value, str) or not CODE_RE.fullmatch(value):
        raise LedgerRejected(label)
    return value


def _output_ref(value: object) -> str | None:
    if isinstance(value, str) and OUTPUT_REF_RE.fullmatch(value):
        return value
    return None


def _moment(value: datetime) -> datetime:
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def _stamp(value: datetime) -> str:
    return _moment(value).isoformat(timespec="seconds")


def _parse_stamp(value: object) -> datetime | None:
    if isinstance(value, datetime):
        return _moment(value)
    if not isinstance(value, str) or not value.strip():
        return None
    text = value.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return None
    return parsed.astimezone(timezone.utc)


def _elapsed(started_text: object, finished: datetime) -> float | None:
    started = _parse_stamp(started_text)
    if started is None:
        return None
    seconds = (_moment(finished) - started).total_seconds()
    if seconds < 0:
        return None
    return float(seconds)


def _number(value: object) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    if isinstance(value, float) and not math.isfinite(value):
        return None
    if value < 0:
        return None
    return float(value)


def _ratio(part: int, whole: int) -> float | None:
    if whole <= 0:
        return None
    return round(part / whole, 6)


def _sum_duration(values: list[float]) -> float | None:
    if not values:
        return None
    return round(sum(values), 6)
