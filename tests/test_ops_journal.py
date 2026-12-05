
"""ops_journal 单测：权限、字段校验、并发追加、null 语义、周汇总统计、脱敏。

全部使用临时目录与环境变量 AI_HUB_OPS_JOURNAL_DIR 覆盖；不联网、不依赖主机路径。
运行：python3.11 -m unittest discover -s tests
"""

from __future__ import annotations

import io
import json
import multiprocessing
import os
import stat
import sys
import tempfile
import threading
import unittest
from datetime import date, timedelta
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "scripts") not in sys.path:
    sys.path.insert(0, str(ROOT / "scripts"))

import ops_journal  # noqa: E402


def _mode(path: Path) -> int:
    return stat.S_IMODE(os.stat(path).st_mode)


class JournalEnvTestCase(unittest.TestCase):
    """每个用例独立临时目录 + 环境变量覆盖。"""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        self.journal_root = self.tmp / "journal"
        patch = mock.patch.dict(
            os.environ, {ops_journal.ENV_JOURNAL_DIR: str(self.journal_root)}
        )
        patch.start()
        self.addCleanup(patch.stop)

    def append(self, **fields) -> Path:
        record = {"ts": "2026-12-05T10:39:00+08:00"}
        record.update(fields)
        return ops_journal.append_record(record)

    def read_records(self, path: Path):
        return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


class AppendAndPermissionTests(JournalEnvTestCase):
    def test_dir_700_file_600_and_fields(self):
        path = self.append(command="ls", msg_id="m-1", result="ok")
        self.assertEqual(path.name, "journal-2026-12.jsonl")
        self.assertEqual(_mode(self.journal_root), 0o700)
        self.assertEqual(_mode(path), 0o600)
        rec = self.read_records(path)[0]
        self.assertEqual(rec["command"], "ls")
        self.assertEqual(rec["msg_id"], "m-1")
        self.assertEqual(rec["result"], "ok")
        self.assertTrue(rec["ts"].endswith("+08:00"))

    def test_missing_fields_become_null_and_ts_autofill(self):
        path = ops_journal.append_record({"command": "pwd"})
        rec = self.read_records(path)[0]
        for field in ("msg_id", "intent", "playbook", "route", "search_strategy",
                      "tools", "models", "result", "failures", "usage_estimate",
                      "corrections", "new_problem", "notes", "source"):
            self.assertIsNone(rec[field], field)
        self.assertIsInstance(rec["ts"], str)
        self.assertTrue(rec["ts"].endswith("+08:00"))

    def test_type_validation_rejects_bad_records(self):
        bad_records = [
            {"result": "done"},
            {"tools": "git"},
            {"tools": [1]},
            {"models": ["qwen", 2]},
            {"usage_estimate": {"tokens": "100"}},
            {"usage_estimate": {"tokens": True}},
            {"usage_estimate": [1]},
            {"failures": [{"step": 1}]},
            {"failures": "x"},
            {"new_problem": "yes"},
            {"source": "replay"},
            {"ts": "2026-12-05 10:00:00"},  # 无时区
            {"ts": "not-a-time"},
            "not-a-dict",
        ]
        for bad in bad_records:
            with self.assertRaises(ValueError, msg=repr(bad)):
                ops_journal.append_record(bad)
        # 校验失败不得落盘
        self.assertFalse(self.journal_root.exists() and any(self.journal_root.iterdir()))

    def test_null_usage_kept_as_null_not_zero(self):
        path = self.append(command="x", usage_estimate={"tokens": None, "calls": None})
        rec = self.read_records(path)[0]
        self.assertIsNone(rec["usage_estimate"]["tokens"])
        self.assertIsNone(rec["usage_estimate"]["calls"])

    def test_concurrent_append_no_loss_no_interleave(self):
        n_threads, per_thread = 8, 25
        fixed_ts = "2026-12-03T10:00:00+08:00"
        barrier = threading.Barrier(n_threads)

        def worker(index: int):
            barrier.wait()
            for i in range(per_thread):
                self.append(command=f"t{index}-{i}", msg_id=f"m-{index}-{i}", ts=fixed_ts)

        threads = [threading.Thread(target=worker, args=(i,)) for i in range(n_threads)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        path = self.journal_root / "journal-2026-12.jsonl"
        lines = path.read_text(encoding="utf-8").splitlines()
        self.assertEqual(len(lines), n_threads * per_thread)
        ids = {json.loads(line)["msg_id"] for line in lines}
        self.assertEqual(len(ids), n_threads * per_thread)
        self.assertEqual(_mode(path), 0o600)

    def test_append_cli_stdin_jsonl_and_json_array_file(self):
        jsonl = "\n".join([
            json.dumps({"ts": "2026-12-02T08:00:00+08:00", "command": "a", "source": "backfill"}),
            json.dumps({"ts": "2026-12-02T08:05:00+08:00", "command": "b", "source": "backfill"}),
        ]) + "\n"
        with mock.patch("sys.stdin", io.StringIO(jsonl)):
            self.assertEqual(ops_journal.main(["append"]), 0)
        path = self.journal_root / "journal-2026-12.jsonl"
        records = self.read_records(path)
        self.assertEqual(len(records), 2)
        self.assertEqual(records[0]["source"], "backfill")

        batch = self.tmp / "batch.json"
        batch.write_text(json.dumps([
            {"ts": "2026-12-02T09:00:00+08:00", "command": "c"},
            {"ts": "2026-12-02T09:10:00+08:00", "command": "d"},
        ]), encoding="utf-8")
        self.assertEqual(ops_journal.main(["append", "--json", str(batch)]), 0)
        self.assertEqual(len(self.read_records(path)), 4)

        with mock.patch("sys.stdin", io.StringIO("{not json")):
            self.assertEqual(ops_journal.main(["append"]), 1)


class WeeklySummaryTests(JournalEnvTestCase):
    def _seed(self):
        records = [
            {"ts": "2026-12-02T09:00:00+08:00", "msg_id": "r1", "command": "调研A",
             "intent": "research", "playbook": "research_public", "route": "qwen_token_plan",
             "search_strategy": "none", "tools": ["browser"], "models": ["qwen"],
             "result": "ok", "usage_estimate": {"tokens": 100, "calls": 1}},
            {"ts": "2026-12-03T09:00:00+08:00", "msg_id": "r2", "command": "调研B",
             "intent": "research", "playbook": "research_public", "route": "qwen_token_plan",
             "models": ["qwen"], "result": "failed",
             "failures": [{"step": "fetch", "error": "超时", "handling": "降级本地"}],
             "usage_estimate": {"tokens": 50, "calls": 1}},
            {"ts": "2026-12-04T09:00:00+08:00", "msg_id": "r3", "command": "代码修复",
             "intent": "code", "playbook": "code_pr", "route": "codex", "result": "partial",
             "tools": ["git"], "models": [], "new_problem": True,
             "notes": "新问题：需要补充X", "corrections": ["改用Y口径"]},
            {"ts": "2026-12-09T09:00:00+08:00", "msg_id": "out", "command": "窗口外", "result": "ok"},
        ]
        for rec in records:
            ops_journal.append_record(rec)

    def test_weekly_summary_stats(self):
        self._seed()
        # 追加一行坏数据，验证跳过计数
        (self.journal_root / "journal-2026-12.jsonl").open("a", encoding="utf-8").write("{broken\n")

        text, info = ops_journal.build_weekly_summary(date(2026, 12, 1), days=7)
        self.assertEqual(info["total"], 3)
        self.assertGreaterEqual(info["broken"], 1)
        self.assertEqual(info["result_counts"], {"ok": 1, "failed": 1, "partial": 1})
        self.assertEqual(info["route_counts"], {"qwen_token_plan": 2, "codex": 1})
        self.assertEqual(info["tool_counts"], {"browser": 1, "git": 1})
        self.assertEqual(info["model_counts"], {"qwen": 2})
        self.assertEqual(info["usage_totals"], {"tokens": 150, "calls": 2})
        self.assertEqual(info["usage_missing"], {"tokens": 1, "calls": 1})
        self.assertEqual(info["failure_top"], [("fetch", "降级本地", 1)])
        self.assertEqual(info["new_problem_count"], 1)
        self.assertEqual(info["correction_count"], 1)
        self.assertIn("请据此提出架构优化建议：固定化执行、减少用量、新问题兜底。", text)
        self.assertIn("| fetch | 降级本地 | 1 |", text)
        self.assertIn("缺测", text)

    def test_weekly_summary_cli_output_is_600(self):
        self._seed()
        out = self.tmp / "summary.md"
        rc = ops_journal.main([
            "weekly-summary", "--week-start", "2026-12-01", "--days", "7", "--out", str(out),
        ])
        self.assertEqual(rc, 0)
        self.assertTrue(out.exists())
        self.assertEqual(_mode(out), 0o600)
        self.assertIn("# 运维全程记录周报", out.read_text(encoding="utf-8"))

    def test_default_week_start_is_last_monday(self):
        today = date(2026, 12, 5)
        expected = today - timedelta(days=today.weekday()) - timedelta(days=7)
        self.assertEqual(ops_journal.default_week_start(today), expected)
        self.assertEqual(ops_journal.default_week_start(today).weekday(), 0)

    def test_null_usage_counts_as_missing_not_zero(self):
        self.append(command="x", ts="2026-12-02T10:00:00+08:00",
                    usage_estimate={"tokens": None, "calls": None})
        _text, info = ops_journal.build_weekly_summary(date(2026, 12, 1), days=7)
        self.assertEqual(info["usage_totals"].get("tokens", 0), 0)
        self.assertEqual(info["usage_missing"]["tokens"], 1)
        self.assertEqual(info["usage_missing"]["calls"], 1)


class RedactTests(unittest.TestCase):
    def test_company_lines_removed_whole(self):
        text = "这行是 PICC 内部流程\n人保 团单数据如下\n普通行保留\n"
        out, stats = ops_journal.redact_text(text)
        self.assertNotIn("PICC", out)
        self.assertNotIn("人保", out)
        self.assertIn("普通行保留", out)
        self.assertEqual(stats["removed_lines_company"], 2)
        self.assertEqual(stats["removed_lines"], 2)

    def test_partner_lines_removed_whole(self):
        text = "女友生日提醒\n正常运维记录\n"
        out, stats = ops_journal.redact_text(text)
        self.assertNotIn("女友", out)
        self.assertIn("正常运维记录", out)
        self.assertEqual(stats["removed_lines_partner"], 1)

    def test_public_ipv4_replaced_private_kept(self):
        text = "公共 203.0.113.7 回环 127.0.0.1 内网 10.2.3.4 与 172.16.0.9 与 172.31.9.9 与 192.168.7.7"
        out, stats = ops_journal.redact_text(text)
        self.assertNotIn("203.0.113.7", out)
        self.assertIn("<ip>", out)
        for kept in ("127.0.0.1", "10.2.3.4", "172.16.0.9", "172.31.9.9", "192.168.7.7"):
            self.assertIn(kept, out)
        self.assertEqual(stats["ipv4"], 1)

    def test_email_phone_card_amount_replaced(self):
        text = "联系 dev@example.com 或 13812345678，卡号 6222020011223344 与 62220200112233445，价格 ¥1234.56 和 500元 和 $99 和 CNY 88.8 完毕"
        out, stats = ops_journal.redact_text(text)
        for secret in ("dev@example.com", "13812345678", "6222020011223344",
                       "62220200112233445", "¥1234.56", "500元", "$99", "CNY 88.8"):
            self.assertNotIn(secret, out)
        self.assertIn("<email>", out)
        self.assertIn("<phone>", out)
        self.assertEqual(stats["long_number"], 2)
        self.assertEqual(stats["amount"], 4)

    def test_tokens_replaced(self):
        sha40 = "f" * 40
        b64 = "M" * 44
        text = (
            "sk-" + "Ab12" * 8 + " ghp_" + "A" * 24 + " gho_" + "B" * 24
            + " github" + "_pat_a1B2c3D4e5F6g7H8 " + "AKIA" + "ABCDEFGH1234 " + "xo" + "xb-12345678-abcdefghijklmnop "
            + "Authorization: Bearer eyJhbGciOiJIUzI1NiJ9.aaaa-bbbb_ccc " + sha40 + " " + b64
        )
        out, stats = ops_journal.redact_text(text)
        for secret in ("Ab12" * 8, "A" * 24, "B" * 24, "a1B2c3D4e5F6g7H8",
                       "AKIA" + "ABCDEFGH1234", "xo" + "xb-12345678", "eyJhbGciOiJIUzI1NiJ9",
                       sha40, b64):
            self.assertNotIn(secret, out)
        self.assertIn("<token>", out)
        self.assertIn("Bearer <token>", out)
        self.assertGreaterEqual(stats["token"], 7)


    def test_url_query_token_and_userinfo(self):
        """URL query 敏感参数与 user:password@ 必须脱敏（补回被截断的测试）。"""
        text = (
            "回调 https://example.com/cb?session_id=abc123&token=abcdef123456&user=alice "
            "以及 https://alice:s3cr3t@internal.example.com/path 完毕"
        )
        out, stats = ops_journal.redact_text(text)
        # query 敏感参数值被替换
        self.assertNotIn("abc123", out)
        self.assertNotIn("abcdef123456", out)
        self.assertIn("session_id=<redacted>", out)
        self.assertIn("token=<redacted>", out)
        # user 参数不在敏感词表内，保持原样
        self.assertIn("user=alice", out)
        self.assertGreaterEqual(stats["query_token"], 2)
        # user:password@ 只脱密码部分
        self.assertNotIn("s3cr3t", out)
        self.assertIn("alice:<password>@", out)
        self.assertEqual(stats["userinfo"], 1)


def _mp_append_worker(journal_dir: str, worker_id: int, count: int) -> None:
    """多进程追加 worker：显式用环境变量指定目录，各写 count 条。"""
    os.environ[ops_journal.ENV_JOURNAL_DIR] = journal_dir
    for index in range(count):
        ops_journal.append_record(
            {
                "command": f"mp-{worker_id}-{index}",
                "intent": "concurrency_test",
                "result": "ok",
                "source": "live",
            }
        )


class MultiprocessAppendTests(unittest.TestCase):
    """多进程并发追加（fork）：flock 互斥，不丢条、不串行化失败、每行可解析。"""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.journal_root = Path(tmp.name) / "journal"

    def test_multiprocess_append_no_loss_and_parseable(self):
        worker_count, per_worker = 4, 20
        ctx = multiprocessing.get_context("fork")
        with mock.patch.dict(
            os.environ, {ops_journal.ENV_JOURNAL_DIR: str(self.journal_root)}
        ):
            procs = [
                ctx.Process(
                    target=_mp_append_worker,
                    args=(str(self.journal_root), worker_id, per_worker),
                )
                for worker_id in range(worker_count)
            ]
            for proc in procs:
                proc.start()
            for proc in procs:
                proc.join()
        self.assertTrue(all(proc.exitcode == 0 for proc in procs))

        lines = []
        for path in sorted(self.journal_root.glob("journal-*.jsonl")):
            lines.extend(
                line
                for line in path.read_text(encoding="utf-8").splitlines()
                if line.strip()
            )
        self.assertEqual(len(lines), worker_count * per_worker)
        commands = set()
        for line in lines:
            rec = json.loads(line)  # 每行必须是完整可解析 JSON
            self.assertIn("command", rec)
            commands.add(rec["command"])
        self.assertEqual(len(commands), worker_count * per_worker)


if __name__ == "__main__":
    unittest.main()
