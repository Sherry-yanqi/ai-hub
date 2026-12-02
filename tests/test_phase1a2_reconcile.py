"""Phase 1A-2 deterministic checks for observation state and release binding.

Scenario D (the 1A-1 guards) stays in the existing test modules and must keep passing.
"""
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import collect_status


NOW = datetime(2026, 12, 2, 8, 0, tzinfo=timezone.utc)
YESTERDAY = datetime(2026, 12, 1, 8, 0, tzinfo=timezone.utc)
SHA_A = "a" * 40
SHA_B = "b" * 40
EXPECTED_SUMMARY_KEYS = {
    "module_code",
    "collected_at",
    "freshness",
    "consistency",
    "reason_code",
    "stale_count",
    "unresolved_count",
    "disk_used_pct",
    "mem_avail_mib",
}


def _attempt(object_id, *, ok, state=None, reason="unspecified"):
    return {"id": object_id, "ok": ok, "state": state, "reason_code": reason}


class ObservationStateTests(unittest.TestCase):
    def test_failed_and_expired_collection_keeps_confirmed_drift(self):
        confirmed = YESTERDAY.isoformat(timespec="seconds")
        failed_at = NOW.isoformat(timespec="seconds")
        drifted = collect_status.apply_collection(
            None,
            _attempt("worktree", ok=True, state="drift", reason="mounted_worktree_dirty"),
            collected_at=confirmed,
        )
        failed = collect_status.apply_collection(
            drifted,
            _attempt("worktree", ok=False, reason="collection_failed"),
            collected_at=failed_at,
        )
        inconclusive = collect_status.apply_collection(
            failed,
            _attempt("worktree", ok=True, state="unknown", reason="mount_unconfirmed"),
            collected_at=failed_at,
        )
        self.assertEqual(inconclusive["comparison_state"], "drift")
        self.assertEqual(inconclusive["comparison_confirmed_at"], confirmed)

        view = collect_status.project_observation(failed, now=NOW + timedelta(hours=48))
        self.assertEqual(view["display_state"], "drift")
        self.assertEqual(view["comparison_state"], "drift")
        self.assertEqual(view["comparison_confirmed_at"], confirmed)
        self.assertEqual(view["collection_result"], "failed")
        self.assertEqual(view["collection_at"], failed_at)
        self.assertEqual(view["freshness"], "stale")
        self.assertTrue(view["unresolved_drift"])

        projected = collect_status.build_observation_view(
            [failed], now=NOW + timedelta(hours=48), uncovered=list(collect_status.DEFAULT_UNCOVERED),
        )
        self.assertEqual(projected["overall_state"], "drift")
        self.assertEqual(projected["freshness"], "stale")
        self.assertEqual(projected["unresolved_drift"][0]["confirmed_at"], confirmed)
        self.assertEqual(projected["unresolved_drift"][0]["id"], "worktree")

    def test_only_a_conclusive_match_clears_drift(self):
        drifted = collect_status.apply_collection(
            None,
            _attempt("worktree", ok=True, state="drift", reason="mounted_worktree_dirty"),
            collected_at=YESTERDAY.isoformat(timespec="seconds"),
        )
        cleared = collect_status.apply_collection(
            drifted,
            _attempt("worktree", ok=True, state="match", reason="worktree_clean"),
            collected_at=NOW.isoformat(timespec="seconds"),
        )
        self.assertEqual(cleared["comparison_state"], "match")
        self.assertEqual(cleared["comparison_confirmed_at"], NOW.isoformat(timespec="seconds"))
        view = collect_status.project_observation(cleared, now=NOW)
        self.assertEqual(view["display_state"], "match")
        self.assertFalse(view["unresolved_drift"])

    def test_matched_checks_stay_unknown_while_anything_is_uncovered(self):
        ledger = [
            collect_status.apply_collection(
                None,
                _attempt(object_id, ok=True, state="match", reason="worktree_clean"),
                collected_at=NOW.isoformat(timespec="seconds"),
            )
            for object_id in ("webhook", "caddy", "cron", "tracked_files", "worktree")
        ]
        closed = collect_status.build_observation_view(ledger, now=NOW, uncovered=[])
        self.assertEqual(closed["overall_state"], "match")
        open_set = collect_status.build_observation_view(
            ledger, now=NOW, uncovered=list(collect_status.DEFAULT_UNCOVERED),
        )
        self.assertNotEqual(open_set["overall_state"], "match")
        self.assertEqual(open_set["overall_state"], "unknown")
        self.assertEqual(list(open_set["uncovered"]), list(collect_status.DEFAULT_UNCOVERED))
        tampered = collect_status.reproject_stored_observations(
            {"observations": {"ledger": ledger, "uncovered": []}}, NOW,
        )
        self.assertNotEqual(tampered["overall_state"], "match")
        self.assertTrue(tampered["uncovered"])

    def test_unmounted_dirty_worktree_is_development_not_production_drift(self):
        attempt, developments = collect_status.classify_worktree(dirty=True, mounted_production=False)
        self.assertEqual(attempt["state"], "unknown")
        self.assertNotEqual(attempt["state"], "drift")
        self.assertEqual(developments, [{
            "id": "worktree", "state": "dirty", "reason_code": "unmounted_worktree_dirty",
        }])
        mounted, none = collect_status.classify_worktree(dirty=True, mounted_production=True)
        self.assertEqual(mounted["state"], "drift")
        self.assertEqual(none, [])
        unknown, quiet = collect_status.classify_worktree(dirty=True, mounted_production=None)
        self.assertEqual(unknown["state"], "unknown")
        self.assertEqual(quiet, [])

    def test_publish_failure_keeps_prior_drift_and_drops_probe_text(self):
        hub = Path(tempfile.mkdtemp()) / "hub"
        confirmed = YESTERDAY.isoformat(timespec="seconds")
        (hub / "outputs").mkdir(parents=True)
        (hub / "outputs" / "system_status.json").write_text(json.dumps({
            "log_tail": "SENTINEL_LOG_TAIL",
            "observations": {"ledger": [{
                "id": "worktree",
                "comparison_state": "drift",
                "comparison_confirmed_at": confirmed,
                "comparison_reason": "SENTINEL_/tmp/secret",
                "collection_result": "succeeded",
                "collection_at": confirmed,
                "collection_reason": "mounted_worktree_dirty",
            }]},
        }), encoding="utf-8")

        def explode(*_args, **_kwargs):
            raise RuntimeError("SENTINEL_/tmp/secret")

        with patch.object(collect_status, "ops_status", side_effect=explode):
            document, summary = collect_status.publish_status(hub, now=NOW)
        encoded = json.dumps(document, ensure_ascii=False)
        summary_text = json.dumps(summary, ensure_ascii=False)
        item = next(entry for entry in document["observations"]["ledger"] if entry["id"] == "worktree")
        self.assertEqual(item["comparison_state"], "drift")
        self.assertEqual(item["comparison_confirmed_at"], confirmed)
        self.assertEqual(item["collection_result"], "failed")
        self.assertEqual(item["comparison_reason"], "unspecified")
        later = collect_status.reproject_stored_observations(document, NOW + timedelta(hours=48))
        shown = next(entry for entry in later["items"] if entry["id"] == "worktree")
        self.assertEqual(shown["display_state"], "drift")
        self.assertEqual(shown["freshness"], "stale")
        self.assertEqual(later["unresolved_drift"][0]["confirmed_at"], confirmed)
        self.assertNotIn("SENTINEL_/tmp/secret", encoded)
        self.assertNotIn("SENTINEL_LOG_TAIL", encoded)
        self.assertNotIn("log_tail", document)
        self.assertEqual(set(summary), EXPECTED_SUMMARY_KEYS)
        self.assertNotIn("SENTINEL_/tmp/secret", summary_text)
        self.assertGreaterEqual(summary["unresolved_count"], 1)

    def test_publish_records_unmounted_dirty_without_a_production_drift(self):
        hub = Path(tempfile.mkdtemp()) / "hub"
        (hub / "outputs").mkdir(parents=True)
        ops = {
            "security_clean": True,
            "leaked_file_count": 0,
            "services": [
                {"endpoint": "webhook", "status": "unknown", "reason_code": "endpoint_unreachable"},
                {"endpoint": "caddy", "status": "unknown", "reason_code": "container_not_observed"},
                {"endpoint": "cron", "status": "unknown", "reason_code": "crontab_entry_absent"},
            ],
            "scripts": [],
            "templates": [],
        }
        with patch.object(collect_status, "read_cron_state", return_value=False), \
             patch.object(collect_status, "ops_status", return_value=ops), \
             patch.object(collect_status, "probe_worktree", return_value={"ok": True, "dirty": True}), \
             patch.object(collect_status, "host_metrics", return_value={"disk_used_pct": 10, "mem_avail_mb": 256}):
            document, summary = collect_status.publish_status(hub, now=NOW, worktree_mounted=False)
        self.assertEqual(document["observations"]["development"], [{
            "id": "worktree", "state": "dirty", "reason_code": "unmounted_worktree_dirty",
        }])
        worktree = next(item for item in document["observations"]["ledger"] if item["id"] == "worktree")
        self.assertNotEqual(worktree["comparison_state"], "drift")
        self.assertEqual(document["observations"]["unresolved_drift"], [])
        self.assertNotEqual(document["observations"]["overall_state"], "match")
        self.assertTrue(document["observations"]["uncovered"])
        self.assertEqual(set(summary), EXPECTED_SUMMARY_KEYS)
        self.assertEqual(summary["consistency"], "unknown")


class ReleaseBindingTests(unittest.TestCase):
    def _accept(self, version, *, ok=True, at="2026-12-02T03:00:00+00:00"):
        return {
            "ok": ok,
            "version_id": version,
            "responded_version_id": version,
            "accepted_at": at,
        }

    def test_version_a_acceptance_does_not_cover_landed_b_even_if_started_later(self):
        landed_at = "2026-12-02T02:00:00+00:00"
        started_at = "2026-12-02T03:00:00+00:00"
        running_a = collect_status.reconcile_release(
            target_sha=SHA_B,
            landed_sha=SHA_B,
            landed_at=landed_at,
            startup_version_id=SHA_A,
            started_at=started_at,
            acceptance=self._accept(SHA_A),
        )
        self.assertTrue(running_a["workspace_updated"])
        self.assertEqual(running_a["landed_sha"], SHA_B)
        self.assertEqual(running_a["running_version_id"], SHA_A)
        self.assertEqual(running_a["running_state"], "not_running")
        self.assertFalse(running_a["accepted"])
        self.assertIsNone(running_a["accepted_version_id"])
        self.assertEqual(running_a["release_step"], 2)

        claimed_b = collect_status.reconcile_release(
            target_sha=SHA_B,
            landed_sha=SHA_B,
            landed_at=landed_at,
            startup_version_id=SHA_A,
            started_at=started_at,
            acceptance=self._accept(SHA_B),
        )
        self.assertFalse(claimed_b["accepted"])
        self.assertIsNone(claimed_b["accepted_version_id"])
        self.assertEqual(claimed_b["running_state"], "not_running")

    def test_matching_startup_can_be_accepted_and_time_or_silence_cannot(self):
        landed_at = "2026-12-02T02:00:00+00:00"
        accepted = collect_status.reconcile_release(
            target_sha=SHA_B,
            landed_sha=SHA_B,
            landed_at=landed_at,
            startup_version_id=SHA_B,
            started_at="2026-12-02T02:00:00+00:00",
            acceptance=self._accept(SHA_B),
        )
        self.assertEqual(accepted["running_state"], "match")
        self.assertTrue(accepted["accepted"])
        self.assertEqual(accepted["accepted_version_id"], SHA_B)
        self.assertEqual(accepted["release_step"], 4)

        too_early = collect_status.reconcile_release(
            target_sha=SHA_B,
            landed_sha=SHA_B,
            landed_at=landed_at,
            startup_version_id=SHA_B,
            started_at="2026-12-02T01:00:00+00:00",
            acceptance=self._accept(SHA_B),
        )
        self.assertEqual(too_early["running_state"], "not_running")
        self.assertFalse(too_early["accepted"])
        self.assertEqual(too_early["release_step"], 2)

        silent = collect_status.reconcile_release(
            target_sha=SHA_B,
            landed_sha=SHA_B,
            landed_at=landed_at,
            startup_version_id=None,
            started_at=None,
            acceptance=self._accept(SHA_B),
        )
        self.assertEqual(silent["running_state"], "unknown")
        self.assertFalse(silent["accepted"])
        self.assertIsNone(silent["accepted_version_id"])

    def test_pending_collection_blocks_acceptance_of_a_matching_version(self):
        stored = {
            "target_sha": SHA_B,
            "landed_sha": SHA_B,
            "landed_at": "2026-12-02T02:00:00+00:00",
            "running_state": "pending_confirmation",
            "acceptance_state": "pending_confirmation",
            "acceptance": self._accept(SHA_B),
            "last_accepted_sha": SHA_A,
        }
        view = collect_status.resolve_release_view(stored, {
            "version_id": SHA_B,
            "started_at": "2026-12-02T03:00:00+00:00",
        })
        self.assertEqual(view["running_state"], "pending_confirmation")
        self.assertEqual(view["acceptance_state"], "pending_confirmation")
        self.assertFalse(view["accepted"])
        self.assertIsNone(view["accepted_version_id"])
        self.assertEqual(view["last_accepted_sha"], SHA_A)
        self.assertLessEqual(view["release_step"], 2)

    def test_startup_identity_is_captured_once_and_summary_stays_on_the_whitelist(self):
        calls = {"count": 0}

        def reader():
            calls["count"] += 1
            return SHA_A

        identity = collect_status.capture_startup_identity(Path("."), now=NOW, reader=reader)
        self.assertEqual(calls["count"], 1)
        self.assertEqual(identity["version_id"], SHA_A)
        hub = Path(tempfile.mkdtemp()) / "hub"
        (hub / "outputs").mkdir(parents=True)

        def reader_again():
            calls["count"] += 1
            return SHA_B

        with patch.object(collect_status, "read_cron_state", return_value=None), \
             patch.object(collect_status, "ops_status", side_effect=RuntimeError("hidden")), \
             patch.object(collect_status, "read_head_sha", side_effect=reader_again):
            document, summary = collect_status.publish_status(
                hub, now=NOW, collector_identity=identity,
            )
        self.assertEqual(calls["count"], 1)
        self.assertEqual(document["collector_identity"]["version_id"], SHA_A)
        self.assertNotEqual(document["collector_identity"]["version_id"], SHA_B)
        raw = {
            "generated_at": NOW.isoformat(),
            "head_sha": SHA_B,
            "secret_path": "/tmp/secret-version",
            "log_tail": "SENTINEL_LOG",
            "host": {"disk_used_pct": 11, "mem_avail_mb": 128},
            "ops": {"services": []},
            "observations": {"unresolved_drift": [{"id": "worktree"}, {"id": "not-an-id"}]},
            "metrics": {"raw_count": 99},
        }
        projected = collect_status.build_safety_summary(raw, now=NOW)
        encoded = json.dumps(projected)
        self.assertEqual(set(projected), EXPECTED_SUMMARY_KEYS)
        self.assertEqual(projected["consistency"], "unknown")
        self.assertEqual(projected["unresolved_count"], 1)
        self.assertNotIn(SHA_B, encoded)
        self.assertNotIn("/tmp/secret-version", encoded)
        self.assertNotIn("SENTINEL_LOG", encoded)
        self.assertNotIn("99", encoded)
        self.assertEqual(set(summary), EXPECTED_SUMMARY_KEYS)


if __name__ == "__main__":
    unittest.main()
