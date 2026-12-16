import json
from io import StringIO
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path
import tempfile
import time
import unittest
import urllib.error
from subprocess import CompletedProcess, TimeoutExpired
from unittest.mock import MagicMock, patch

import collect_status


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
NOW = datetime(2026, 12, 2, 8, 0, tzinfo=timezone.utc)


def write_at(path: Path, text: str, mtime: float) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    os.utime(path, (mtime, mtime))


class SyncVaultTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.hub = self.tmp / "hub"
        self.vault = self.tmp / "vault"
        self.hub.mkdir()
        self.vault.mkdir()
        self.old = time.time() - 10_000
        self.new = time.time()
        self.enterContext(patch.dict(os.environ, {"AI_HUB_SYNC_MODE": "", "AI_HUB_SYNC_AUTHORITY": ""}))

    def sync(self, **kwargs):
        return collect_status.sync_vault(self.vault, self.hub, **kwargs)

    def test_default_mode_never_overwrites_the_authoritative_side(self):
        self.assertEqual(collect_status.DEFAULT_SYNC_MODE, "one_way")
        self.assertEqual(collect_status.DEFAULT_SYNC_AUTHORITY["outputs/sector_cards.json"], "excluded")
        self.assertEqual(collect_status.DEFAULT_SYNC_AUTHORITY["outputs/system_status.json"], "workspace")
        self.assertEqual(collect_status.DEFAULT_SYNC_AUTHORITY["outputs/quant_signals.json"], "unset")

        status = "outputs/system_status.json"
        cards = "outputs/sector_cards.json"
        staging = "outputs/.sector-cards-staging"
        quant = "outputs/quant_signals.json"
        log_name = "logs/cron_radar.log"

        write_at(self.hub / status, "HUB_OLD", self.old)
        write_at(self.vault / status, "VAULT_NEW", self.new)
        write_at(self.hub / cards, "HUB_CARDS_NEW", self.new)
        write_at(self.vault / cards, "VAULT_CARDS_OLD", self.old)
        write_at(self.hub / staging, "HUB_STAGING_NEW", self.new)
        write_at(self.vault / staging, "VAULT_STAGING_OLD", self.old)
        write_at(self.hub / quant, "HUB_QUANT_NEW", self.new)
        write_at(self.vault / quant, "VAULT_QUANT_OLD", self.old)
        write_at(self.hub / log_name, "HUB_LOG_NEW", self.new)
        write_at(self.vault / log_name, "VAULT_LOG_OLD", self.old)

        copied = self.sync()
        self.assertNotIn(("vault_to_workspace", status), copied)
        self.assertEqual((self.hub / status).read_text(encoding="utf-8"), "HUB_OLD")
        self.assertEqual((self.vault / status).read_text(encoding="utf-8"), "VAULT_NEW")
        self.assertEqual((self.vault / cards).read_text(encoding="utf-8"), "VAULT_CARDS_OLD")
        self.assertEqual((self.hub / cards).read_text(encoding="utf-8"), "HUB_CARDS_NEW")
        self.assertEqual((self.vault / staging).read_text(encoding="utf-8"), "VAULT_STAGING_OLD")
        self.assertEqual((self.vault / quant).read_text(encoding="utf-8"), "VAULT_QUANT_OLD")
        self.assertEqual((self.hub / quant).read_text(encoding="utf-8"), "HUB_QUANT_NEW")
        self.assertEqual((self.vault / log_name).read_text(encoding="utf-8"), "VAULT_LOG_OLD")
        self.assertEqual((self.hub / log_name).read_text(encoding="utf-8"), "HUB_LOG_NEW")

    def test_workspace_newer_publishes_forward_without_touching_sector_cards_or_unset_files(self):
        status = "outputs/system_status.json"
        cards = "outputs/sector_cards.json"
        quant = "outputs/quant_signals.json"
        write_at(self.hub / status, "HUB_NEW", self.new)
        write_at(self.vault / status, "VAULT_OLD", self.old)
        write_at(self.hub / cards, "HUB_CARDS_NEW", self.new)
        write_at(self.vault / cards, "VAULT_CARDS_OLD", self.old)
        write_at(self.vault / quant, "VAULT_QUANT_NEW", self.new)
        write_at(self.hub / quant, "HUB_QUANT_OLD", self.old)

        copied = self.sync()
        self.assertIn(("workspace_to_vault", status), copied)
        self.assertEqual((self.hub / status).read_text(encoding="utf-8"), "HUB_NEW")
        self.assertEqual((self.vault / status).read_text(encoding="utf-8"), "HUB_NEW")
        self.assertEqual((self.vault / cards).read_text(encoding="utf-8"), "VAULT_CARDS_OLD")
        self.assertEqual((self.hub / quant).read_text(encoding="utf-8"), "HUB_QUANT_OLD")
        self.assertEqual((self.vault / quant).read_text(encoding="utf-8"), "VAULT_QUANT_NEW")

    def test_replica_does_not_create_a_missing_authority_file(self):
        status = self.vault / "outputs/system_status.json"
        write_at(status, "VAULT_ONLY", self.new)
        self.sync()
        self.assertFalse((self.hub / "outputs/system_status.json").exists())
        self.assertEqual(status.read_text(encoding="utf-8"), "VAULT_ONLY")

    def test_explicit_vault_authority_copies_only_toward_workspace(self):
        rel = "outputs/quant_signals.json"
        write_at(self.hub / rel, "HUB_NEW", self.new)
        write_at(self.vault / rel, "VAULT_OLD", self.old)
        self.sync(authority={rel: "vault"})
        self.assertEqual((self.vault / rel).read_text(encoding="utf-8"), "VAULT_OLD")
        self.assertEqual((self.hub / rel).read_text(encoding="utf-8"), "HUB_NEW")

        write_at(self.hub / rel, "HUB_OLD", self.old)
        write_at(self.vault / rel, "VAULT_NEW", self.new)
        copied = self.sync(authority={rel: "vault"})
        self.assertIn(("vault_to_workspace", rel), copied)
        self.assertEqual((self.hub / rel).read_text(encoding="utf-8"), "VAULT_NEW")
        self.assertEqual((self.vault / rel).read_text(encoding="utf-8"), "VAULT_NEW")

    def test_authority_overlay_cannot_reenable_sector_card_sync(self):
        cards = "outputs/sector_cards.json"
        write_at(self.hub / cards, "HUB_CARDS_NEW", self.new)
        write_at(self.vault / cards, "VAULT_CARDS_OLD", self.old)
        self.sync(authority={cards: "workspace"})
        self.assertEqual((self.vault / cards).read_text(encoding="utf-8"), "VAULT_CARDS_OLD")

    def test_bidirectional_rollback_is_opt_in_and_still_skips_sector_cards(self):
        note = "outputs/note.txt"
        cards = "outputs/sector_cards.json"
        write_at(self.hub / note, "HUB_NOTE", self.new)
        write_at(self.vault / note, "VAULT_NOTE", self.old)
        write_at(self.hub / cards, "HUB_CARDS", self.new)
        write_at(self.vault / cards, "VAULT_CARDS", self.old)
        self.sync()
        self.assertEqual((self.vault / note).read_text(encoding="utf-8"), "VAULT_NOTE")

        self.sync(mode="bidirectional")
        self.assertEqual((self.vault / note).read_text(encoding="utf-8"), "HUB_NOTE")
        self.assertEqual((self.vault / cards).read_text(encoding="utf-8"), "VAULT_CARDS")
        self.assertEqual((self.hub / cards).read_text(encoding="utf-8"), "HUB_CARDS")

        write_at(self.vault / "outputs/other.txt", "VAULT_OTHER", self.new)
        write_at(self.hub / "outputs/other.txt", "HUB_OTHER", self.old)
        with patch.dict(os.environ, {"AI_HUB_SYNC_MODE": "bidirectional"}):
            collect_status.sync_vault(self.vault, self.hub)
        self.assertEqual((self.hub / "outputs/other.txt").read_text(encoding="utf-8"), "VAULT_OTHER")
        self.assertEqual((self.vault / cards).read_text(encoding="utf-8"), "VAULT_CARDS")

    def test_symlink_is_not_copied_onto_the_other_side(self):
        outside = self.tmp / "outside.txt"
        outside.write_text("OUTSIDE", encoding="utf-8")
        link = self.hub / "outputs/system_status.json"
        link.parent.mkdir(parents=True)
        link.symlink_to(outside)
        write_at(self.vault / "outputs/system_status.json", "VAULT_STATUS", self.old)
        self.sync()
        self.assertEqual((self.vault / "outputs/system_status.json").read_text(encoding="utf-8"), "VAULT_STATUS")


class ProbeTests(unittest.TestCase):
    def test_failed_tracking_scan_is_unknown_and_only_logs_error_type(self):
        for failure, kind in (
            (OSError("private\ncredential"), "OSError"),
            (TimeoutExpired("private", 2), "TimeoutExpired"),
            (CompletedProcess(["git"], 1, "private.key", "credential"), "CalledProcessError"),
        ):
            with (
                self.subTest(kind=kind),
                patch.object(collect_status, "probe_webhook", return_value={"reason_code": "endpoint_unreachable"}),
                patch.object(collect_status.subprocess, "run", side_effect=[CompletedProcess([], 0, ""), failure]),
                patch("sys.stderr", new_callable=StringIO) as log,
            ):
                ops = collect_status.ops_status(None, root=Path("/nonexistent"))
            self.assertIsNone(ops["security_clean"])
            self.assertIsNone(ops["leaked_file_count"])
            scan = next(item for item in ops["services"] if item["endpoint"] == "git-tree")
            self.assertEqual(scan["status"], "unknown")
            self.assertEqual(log.getvalue(), f"tracked file scan: {kind}\n")

    def test_http_error_crontab_line_and_container_name_are_not_accepted(self):
        def http_error(*_args, **_kwargs):
            raise urllib.error.HTTPError(
                "http://127.0.0.1:8765/ai-hub/webhook", 500, "PATH_SENTINEL_/tmp/secret", {}, None,
            )

        with patch.object(collect_status.urllib.request, "urlopen", side_effect=http_error):
            webhook = collect_status.probe_webhook()
        self.assertEqual(webhook["status"], "unknown")
        self.assertEqual(webhook["reason_code"], "http_error_unverified")
        self.assertNotIn("PATH_SENTINEL_/tmp/secret", json.dumps(webhook))
        self.assertNotEqual(webhook["status"], "ok")

        response = MagicMock()
        response.__enter__.return_value = response
        with patch.object(collect_status.urllib.request, "urlopen", return_value=response):
            reachable = collect_status.probe_webhook()
        self.assertEqual(reachable["reason_code"], "endpoint_reachable_unverified")
        self.assertNotEqual(reachable["status"], "ok")

        def run(command, **_kwargs):
            if command[0] == "crontab":
                return CompletedProcess(command, 0, "0 * * * * python3 /synthetic/secret/ai_radar.py\n# python3 ai_radar.py\n", "")
            if command[0] == "docker":
                return CompletedProcess(command, 0, "synthetic-caddy\n", "")
            if command[0] == "git":
                return CompletedProcess(command, 0, "outputs/app.db\n", "")
            return CompletedProcess(command, 1, "", "")

        with patch.object(collect_status.subprocess, "run", side_effect=run), \
             patch.object(collect_status.urllib.request, "urlopen", side_effect=http_error):
            observed = collect_status.read_cron_state()
            ops = collect_status.ops_status(observed, root=Path("/tmp/synthetic-hub"))
        encoded = json.dumps(ops, ensure_ascii=False)
        by_endpoint = {item["endpoint"]: item for item in ops["services"]}
        self.assertTrue(observed)
        self.assertEqual(by_endpoint["cron"]["status"], "unknown")
        self.assertEqual(by_endpoint["cron"]["reason_code"], "crontab_entry_unverified")
        self.assertEqual(by_endpoint["caddy"]["status"], "unknown")
        self.assertEqual(by_endpoint["caddy"]["reason_code"], "container_name_unverified")
        self.assertEqual(ops["security_clean"], False)
        self.assertEqual(ops["leaked_file_count"], 1)
        self.assertNotIn("leaked_files", ops)
        for secret in ("/synthetic/secret/ai_radar.py", "synthetic-caddy", "outputs/app.db", "app.db"):
            self.assertNotIn(secret, encoded)

    def test_commented_crontab_line_is_not_observed(self):
        completed = CompletedProcess(["crontab", "-l"], 0, "# 0 * * * * python3 ai_radar.py\n", "")
        with patch.object(collect_status.subprocess, "run", return_value=completed):
            self.assertFalse(collect_status.read_cron_state())
        self.assertEqual(collect_status.cron_reason_code(False), "crontab_entry_absent")


class SnapshotAndSummaryTests(unittest.TestCase):
    def test_published_snapshot_omits_log_body_and_raw_probe_output(self):
        hub = Path(self.enterContext(tempfile.TemporaryDirectory())) / "hub"
        (hub / "logs").mkdir(parents=True)
        (hub / "logs/cron_radar.log").write_text("LOG_SENTINEL_BODY\nTraceback (most recent call last)\n", encoding="utf-8")
        (hub / "outputs").mkdir()

        def run(command, **_kwargs):
            if command[0] == "crontab":
                return CompletedProcess(command, 0, "0 * * * * python3 /synthetic/secret/ai_radar.py\n", "")
            if command[0] == "docker":
                return CompletedProcess(command, 0, "synthetic-caddy (Up)\n", "")
            if command[0] == "git":
                return CompletedProcess(command, 0, "outputs/app.db\n", "")
            return CompletedProcess(command, 1, "", "")

        def http_error(*_args, **_kwargs):
            raise urllib.error.HTTPError("http://probe.example", 404, "PATH_SENTINEL_/tmp/secret", {}, None)

        with patch.object(collect_status.subprocess, "run", side_effect=run), \
             patch.object(collect_status.urllib.request, "urlopen", side_effect=http_error):
            document, summary = collect_status.publish_status(hub, now=NOW)

        status_text = (hub / "outputs/system_status.json").read_text(encoding="utf-8")
        summary_text = (hub / "outputs/system_status.summary.json").read_text(encoding="utf-8")
        self.assertNotIn("log_tail", document)
        self.assertNotIn("log_tail", status_text)
        for secret in (
            "LOG_SENTINEL_BODY", "Traceback", "PATH_SENTINEL_/tmp/secret",
            "/synthetic/secret/ai_radar.py", "synthetic-caddy", "outputs/app.db",
        ):
            self.assertNotIn(secret, status_text)
            self.assertNotIn(secret, summary_text)
        services = {item["endpoint"]: item for item in document["ops"]["services"]}
        self.assertEqual(services["webhook"]["reason_code"], "http_error_unverified")
        self.assertNotEqual(services["webhook"]["status"], "ok")
        self.assertNotEqual(services["cron"]["status"], "ok")
        self.assertNotEqual(services["caddy"]["status"], "ok")
        self.assertIsNone(document["cron"]["active"])
        self.assertEqual(set(summary), EXPECTED_SUMMARY_KEYS)

    def test_safety_summary_whitelist_drops_injected_sensitive_fields(self):
        raw = {
            "generated_at": NOW.isoformat(),
            "pipeline_status": "ok",
            "consistency": "match",
            "reason_code": "all_green",
            "module_code": "/synthetic/secret/path",
            "log_tail": "INJECTED_LOG_TAIL",
            "debug_stack": "INJECTED_DEBUG_STACK",
            "command_line": "INJECTED_COMMAND_LINE",
            "secret_path": "/synthetic/secret/path",
            "employer_metric_count": 424242,
            "head_sha": "0123456789abcdef0123456789abcdef01234567",
            "commit": "untracked",
            "metrics": {"raw_count": 77, "curated_count": 88, "employer_metric_count": 424242},
            "host": {
                "status": "ok",
                "disk_used_pct": 12.5,
                "mem_avail_mb": 256,
                "log_tail": "NESTED_LOG_TAIL",
                "secret_path": "/nested/secret",
                "command_line": "python3 /synthetic/secret/collect_status.py",
            },
            "ops": {"services": [
                {"status": "unknown", "detail": "SECRET_SERVICE_DETAIL", "endpoint": "127.0.0.1:9999"},
                {"status": "error", "detail": "Traceback (most recent call last)"},
                {"status": "ok", "name": "should-not-copy"},
            ]},
            "artifacts": {
                "quant_signals": {"status": "stale", "path": "/synthetic/secret/quant_signals.json"},
                "other": {"status": "ok", "path": "outputs/business-count.json"},
            },
        }
        summary = collect_status.build_safety_summary(raw, now=NOW)
        encoded = json.dumps(summary, ensure_ascii=False)
        self.assertEqual(set(summary), EXPECTED_SUMMARY_KEYS)
        self.assertEqual(set(collect_status.SAFETY_SUMMARY_KEYS), EXPECTED_SUMMARY_KEYS)
        self.assertEqual(summary["module_code"], "ai-hub")
        self.assertEqual(summary["freshness"], "fresh")
        self.assertEqual(summary["consistency"], "unknown")
        self.assertEqual(summary["reason_code"], "running_version_unverified")
        self.assertEqual(summary["stale_count"], 1)
        self.assertEqual(summary["unresolved_count"], 2)
        self.assertEqual(summary["disk_used_pct"], 12.5)
        self.assertEqual(summary["mem_avail_mib"], 256)
        self.assertNotIn("ok", summary.values())
        for secret in (
            "INJECTED_LOG_TAIL", "INJECTED_DEBUG_STACK", "INJECTED_COMMAND_LINE",
            "NESTED_LOG_TAIL", "SECRET_SERVICE_DETAIL", "/synthetic/secret/path",
            "/nested/secret", "/synthetic/secret/quant_signals.json", "outputs/business-count.json",
            "0123456789abcdef0123456789abcdef01234567", "untracked", "all_green", "match",
            "log_tail", "debug_stack", "command_line", "secret_path", "employer_metric_count",
            "head_sha", "127.0.0.1", "424242", "77", "88", "Traceback", "should-not-copy",
        ):
            self.assertNotIn(secret, encoded)

    def test_stale_and_unknown_snapshots_are_not_reported_as_ok(self):
        stale = collect_status.build_safety_summary({
            "generated_at": (NOW - timedelta(hours=48)).isoformat(),
            "pipeline_status": "ok",
            "host": {"status": "ok", "disk_used_pct": 10, "mem_avail_mb": 512},
            "ops": {"services": [{"status": "ok"}]},
        }, now=NOW)
        self.assertEqual(stale["freshness"], "stale")
        self.assertEqual(stale["reason_code"], "snapshot_stale")
        self.assertEqual(stale["consistency"], "unknown")
        self.assertGreaterEqual(stale["stale_count"], 1)
        self.assertNotIn("ok", stale.values())

        unknown = collect_status.build_safety_summary({"pipeline_status": "ok", "generated_at": "snapshot"}, now=NOW)
        self.assertEqual(unknown["freshness"], "unknown")
        self.assertEqual(unknown["reason_code"], "snapshot_time_unknown")
        self.assertGreaterEqual(unknown["unresolved_count"], 1)
        naive = collect_status.build_safety_summary({"generated_at": "2026-12-02T00:00:00"}, now=NOW)
        self.assertEqual(naive["freshness"], "unknown")

        old_summary = collect_status.present_public_summary({
            "collected_at": "2020-01-01T00:00:00+00:00",
            "freshness": "fresh",
            "consistency": "consistent",
            "reason_code": "running_version_unverified",
            "stale_count": 0,
            "disk_used_pct": 10,
            "mem_avail_mib": 100,
            "log_tail": "SECRET_LOG",
            "module_code": "employer-secret-name",
        }, NOW)
        self.assertEqual(set(old_summary), EXPECTED_SUMMARY_KEYS)
        self.assertEqual(old_summary["freshness"], "stale")
        self.assertEqual(old_summary["consistency"], "unknown")
        self.assertEqual(old_summary["module_code"], "ai-hub")
        self.assertNotIn("SECRET_LOG", json.dumps(old_summary))
        self.assertNotIn("employer-secret-name", json.dumps(old_summary))


if __name__ == "__main__":
    unittest.main()
