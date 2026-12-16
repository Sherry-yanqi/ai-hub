"""ai-hub 驾驶舱 V2 后端单元测试（纯标准库 + unittest，离线）。"""

import json
from io import StringIO
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

import cockpit_v2  # noqa: E402

UTC = timezone.utc
CN_TZ = timezone(timedelta(hours=8))
NOW = datetime.now(UTC).replace(microsecond=0)

_MISSING = object()


def iso(dt: datetime) -> str:
    return dt.astimezone(UTC).isoformat(timespec="seconds")


def iso_cn(dt: datetime) -> str:
    return dt.astimezone(CN_TZ).isoformat()


def zulu(dt: datetime) -> str:
    return dt.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def fname_prefix(dt: datetime) -> str:
    return dt.astimezone(UTC).strftime("%Y%m%dT%H%M%SZ")


def write_json(path: Path, obj) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(obj, ensure_ascii=False), encoding="utf-8")


def write_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def set_mtime(path: Path, dt: datetime) -> None:
    ts = dt.timestamp()
    os.utime(path, (ts, ts))


def _raiser(*args, **kwargs):
    raise RuntimeError("source unavailable")


def make_dash(case, read_map=None, ledger_path=None, github_latest=_MISSING, pulls=_MISSING,
              identity=None, with_published=False):
    tmp = Path(tempfile.mkdtemp(prefix="cockpit_test_"))
    case.addCleanup(shutil.rmtree, tmp, ignore_errors=True)
    root = tmp / "repo"
    vault = tmp / "vault"
    (root / "outputs").mkdir(parents=True)
    (root / "docs").mkdir(parents=True)
    vault.mkdir(parents=True)
    reads = dict(read_map or {})

    def read(source):
        if source in reads:
            val = reads[source]
            if isinstance(val, Exception):
                raise val
            return val
        raise FileNotFoundError(source)

    def _published_file(rel):
        for base in (vault, root):
            cand = base / rel
            if cand.is_file():
                return cand
        raise FileNotFoundError(rel)

    if github_latest is _MISSING:
        github = SimpleNamespace(latest=_raiser)
    else:
        github = SimpleNamespace(latest=lambda: github_latest)
    if pulls is _MISSING:
        cached = _raiser
    else:
        cached = lambda: pulls  # noqa: E731

    dash = SimpleNamespace(
        root=root,
        vault=vault,
        read=read,
        ledger_path=ledger_path,
        github=github,
        startup_identity=identity or {"version_id": "abc1234def5678", "started_at": iso(NOW - timedelta(hours=2))},
    )
    dash._cached_pulls = cached
    if with_published:
        dash._published_file = _published_file
    return dash


def swap(case, name, value):
    old = getattr(cockpit_v2, name)
    setattr(cockpit_v2, name, value)
    case.addCleanup(setattr, cockpit_v2, name, old)


class FakeProc:
    def __init__(self, returncode=0, stdout="", stderr=""):
        self.returncode = returncode
        self.stdout = stdout
        self.stderr = stderr


def quiet_runner(args, **kwargs):
    return FakeProc(1, "", "")


def false_tcp(host, port):
    return False


def none_tls():
    return None


def all_up_runner(args, **kwargs):
    key = " ".join(args)
    if "name=caddy" in key:
        return FakeProc(0, "caddy|Up 3 hours")
    if "name=newsnow" in key:
        return FakeProc(0, "newsnow|Up 1 hour")
    if args[:2] == ["systemctl", "is-active"]:
        return FakeProc(0, "active\n")
    return FakeProc(1, "")


def all_up_tcp(host, port):
    return port in (443, 8765)


def seed_fresh_artifacts(dash, now):
    """为新鲜度「全绿」场景铺好所有产物。"""
    recent = iso_cn(now - timedelta(hours=1))
    root = Path(dash.root)
    write_json(root / "outputs" / "quant_signals.json",
               {"strategy_framework": "框架", "updated_at": recent, "market_regime": "平稳", "signals": []})
    write_json(root / "outputs" / "quant_sync_health.json", {"updated_at": recent, "ok": True})
    write_json(root / "outputs" / "sector_cards.json", {"updated_at": recent, "sectors": []})
    write_json(root / "outputs" / "system_status.json", {"generated_at": recent, "ok": True})
    write_json(root / "outputs" / "curated_candidates.json", {"updated_at": iso_cn(now - timedelta(days=2)), "items": [1]})
    write_text(root / "outputs" / "latest_report.md", "# 周报\n内容")
    write_text(root / "outputs" / "wechat_digest.txt", "摘要内容")
    for p in (root / "outputs").iterdir():
        set_mtime(p, now - timedelta(hours=1))
    pdir = Path(dash.vault) / "inbox" / "muse" / "pending"
    pdir.mkdir(parents=True, exist_ok=True)
    draft = pdir / f"{fname_prefix(now - timedelta(minutes=30))}_aaaa.json"
    write_json(draft, {"schema": "muse_inbox_v1", "task_id": "seed-draft", "result_text": "种子草稿"})
    set_mtime(draft, now - timedelta(minutes=30))


PLAN_TEXT = """
## 实施路线与优先级
### P0 前置硬锁
<!-- AUTO-SYNC:P0-BRANCH-PROTECTION:START -->
状态：已完成（已通过 GitHub 分支保护 API 核验生效）
- 最近核验（Asia/Shanghai，UTC+8）：2026-12-04 00:26
<!-- AUTO-SYNC:P0-BRANCH-PROTECTION:END -->
三处对账证据（人工核验记录）：
1. CI 绿 / PR：PR #37（validate CI 通过，合并提交 86b4e9b）。
2. 线上验活：Repository Ruleset Protect main 实查 2026-12-04 00:34。
3. 文档同步：AUTO-SYNC 区块与线上规则集核对后落盘。

### P0 完成声明门禁（「已完成」三处对账铁律）
状态：已完成
三处对账证据：
1. CI 绿 / PR：PR #38（validate CI 通过，合并提交 32b6819）。

### P1 门禁下沉，加上高频页面的可视化验收
状态：已纳入更新计划（待实施）

### P2 系统操作地图
状态：已纳入更新计划（待实施）

### P3 技能三题考卷与规则分层
状态：已纳入更新计划（待实施）

## 已纳入更新计划（待实施）
### 1. 可视化证据回传验收
状态：已纳入更新计划（待实施）  
优先级：P1，依赖 P0 的必需状态检查已经强制

### 进行中示例
状态：进行中

```
### 代码围栏里的条目
状态：已完成
```

<!--
多行注释
### 注释里的条目
状态：已完成
-->
"""


def create_ledger(path: Path, rows):
    con = sqlite3.connect(path)
    con.execute(
        "CREATE TABLE runs(task_id TEXT, run_id TEXT, delivery_id TEXT, channel TEXT, platform TEXT,"
        " task_type TEXT, module_code TEXT, action TEXT, started_at TEXT, finished_at TEXT,"
        " duration_seconds REAL, result TEXT, cost_amount REAL, cost_currency TEXT, cost_tier TEXT,"
        " cost_verified INTEGER, output_ref TEXT)"
    )
    for r in rows:
        con.execute(
            "INSERT INTO runs VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                r["task_id"], "run-secret", "delivery-secret", r.get("channel", "webhook"),
                r.get("platform", "ecs"), r.get("task_type", "deploy"), "ops", "deploy",
                iso(r["started_at"]), iso(r["started_at"]), r.get("duration", 10.6),
                r.get("result", "success"), 0.0, "CNY", "free", 1, "outputs/secret_ref.json",
            ),
        )
    con.commit()
    con.close()


class TestAssessArtifact(unittest.TestCase):
    def test_boundaries(self):
        self.assertEqual(cockpit_v2.assess_artifact(NOW - timedelta(hours=36), "daily", NOW), "ok")
        self.assertEqual(cockpit_v2.assess_artifact(NOW - timedelta(hours=36, seconds=1), "daily", NOW), "stale")
        self.assertEqual(cockpit_v2.assess_artifact(NOW - timedelta(days=3, hours=12), "daily", NOW), "stale")
        self.assertEqual(cockpit_v2.assess_artifact(NOW - timedelta(days=8), "weekly", NOW), "ok")
        self.assertEqual(cockpit_v2.assess_artifact(NOW - timedelta(days=8, seconds=1), "weekly", NOW), "stale")
        self.assertEqual(cockpit_v2.assess_artifact(None, "daily", NOW), "missing")


class TestFind(unittest.TestCase):
    def test_quant_read_and_match_failures_only_log_types(self):
        dash = make_dash(self)
        write_text(dash.root / "outputs/quant_signals.json", "private\nmalformed")
        with patch("sys.stderr", new_callable=StringIO) as log:
            self.assertEqual(cockpit_v2._load_quant_signal_index(dash), [])
            with patch.object(cockpit_v2, "_find", side_effect=OSError("private\ncredential")):
                self.assertEqual(cockpit_v2._load_quant_signal_index(dash), [])
            sector = next(iter(cockpit_v2.QUANT_ASSET_KEYS))
            self.assertIsNone(cockpit_v2._match_quant_signal(sector, [None]))
        self.assertEqual(log.getvalue().splitlines(), [
            "dashboard JSON read: JSONDecodeError", "quant signal index: OSError",
            "quant signal match: AttributeError",
        ])

    def test_quant_reader_does_not_swallow_programming_errors(self):
        with patch.object(cockpit_v2, "_find", side_effect=AssertionError), self.assertRaises(AssertionError):
            cockpit_v2._load_quant_signal_index(make_dash(self))

    def test_fallback_and_rejections(self):
        dash = make_dash(self)
        target = Path(dash.root) / "outputs" / "a.json"
        write_json(target, {"v": 1})
        self.assertEqual(cockpit_v2._find(dash, "outputs/a.json"), target)
        with self.assertRaises(FileNotFoundError):
            cockpit_v2._find(dash, "../escape.json")
        link = Path(dash.root) / "outputs" / "link.json"
        try:
            os.symlink(target, link)
        except OSError:
            self.skipTest("不支持符号链接")
        self.addCleanup(os.unlink, link)
        dash2 = make_dash(self)
        link2 = Path(dash2.root) / "outputs" / "link.json"
        os.symlink(Path(dash2.root) / "nowhere.json", link2)
        self.addCleanup(os.unlink, link2)
        with self.assertRaises(FileNotFoundError):
            cockpit_v2._find(dash2, "outputs/link.json")

    def test_published_file_priority(self):
        dash = make_dash(self, with_published=True)
        write_json(Path(dash.vault) / "outputs" / "pub.json", {"where": "vault"})
        write_json(Path(dash.root) / "outputs" / "pub.json", {"where": "root"})
        self.assertEqual(cockpit_v2._find(dash, "outputs/pub.json"), Path(dash.vault) / "outputs" / "pub.json")


class TestRedaction(unittest.TestCase):
    def test_direct_redact(self):
        payload = {
            "a": "连接 8.8.8.8 成功",
            "b": "文档段 192.0.2.10 允许",
            "c": {"d": "Bearer abc123"},
            "e": ["ghp_abcdefghijk", "正常文本", "/home/lixianrui/secret"],
            "v": "版本 1.2.3 发布",
        }
        out = cockpit_v2._redact_check(payload)
        self.assertEqual(out["a"], "[已脱敏]")
        self.assertEqual(out["b"], "文档段 192.0.2.10 允许")
        self.assertEqual(out["c"]["d"], "[已脱敏]")
        self.assertEqual(out["e"][0], "[已脱敏]")
        self.assertEqual(out["e"][1], "正常文本")
        self.assertEqual(out["e"][2], "[已脱敏]")
        self.assertEqual(out["v"], "版本 1.2.3 发布")
        self.assertEqual(out["redactions"], 4)

    def test_build_level_redaction(self):
        dash = make_dash(self)
        write_json(
            Path(dash.root) / "outputs" / "quant_signals.json",
            {
                "strategy_framework": "框架",
                "updated_at": iso_cn(NOW - timedelta(hours=1)),
                "market_regime": "文档段 192.0.2.10 正常",
                "signals": [{"asset": "测试", "action_hint": "密钥 sk-abcdef1234567890 泄漏"}],
            },
        )
        data = cockpit_v2.build("decision", dash, NOW)
        self.assertEqual(data["quant"]["signals"][0]["action_hint"], "[已脱敏]")
        self.assertIn("192.0.2.10", data["quant"]["market_regime"])
        self.assertGreaterEqual(data["redactions"], 1)


class TestRoadmap(unittest.TestCase):
    def test_parse_and_counts(self):
        dash = make_dash(self)
        write_text(Path(dash.root) / "docs" / "system-upgrade-plan.md", PLAN_TEXT)
        roadmap = cockpit_v2.build("tasks", dash, NOW)["roadmap"]
        items = roadmap["items"]
        # PLAN_TEXT 明细节只有 P1 项，故仅丢掉路线节 P1 概览；P2/P3 概览因没有对应明细而保留。
        self.assertEqual(len(items), 6)
        self.assertFalse(any("代码围栏" in it["key"] for it in items))
        self.assertFalse(any("注释里" in it["key"] for it in items))
        self.assertFalse(any(it["key"].startswith("P1 ") for it in items))
        self.assertTrue(any(it["key"].startswith("P2 ") for it in items))
        self.assertTrue(any(it["key"].startswith("P3 ") for it in items))

        def find(kw):
            return next(it for it in items if kw in it["key"])

        lock = find("前置硬锁")
        self.assertEqual(lock["status"], "done")
        self.assertEqual(lock["level"], "P0")
        self.assertEqual(len(lock["evidence"]), 3)
        self.assertEqual([e["kind"] for e in lock["evidence"]], ["CI/PR", "线上验活", "文档同步"])
        self.assertTrue(all(e["ok"] for e in lock["evidence"]))
        self.assertLessEqual(len(lock["status_line"]), 80)

        visual = find("可视化证据回传验收")
        self.assertEqual(visual["title"], "可视化证据回传验收")
        self.assertEqual(visual["level"], "P1")
        self.assertEqual(visual["status"], "planned")
        self.assertEqual(visual["group"], "已纳入更新计划（待实施）")

        ongoing = find("进行中示例")
        self.assertEqual(ongoing["status"], "in_progress")
        self.assertEqual(ongoing["status_label"], "进行中")
        self.assertIsNone(ongoing["level"])

        self.assertEqual(roadmap["counts"], {"done": 2, "in_progress": 1, "planned": 3, "unknown": 0})
        self.assertIsNotNone(roadmap["updated_at"])

        issues = cockpit_v2.upgrade_plan_inventory_issues(PLAN_TEXT)
        self.assertTrue(issues)
        self.assertTrue(any("重复登记" in msg and "P1 " in msg for msg in issues))
        self.assertFalse(any("P2 " in msg or "P3 " in msg for msg in issues))



    def test_route_only_plan_keeps_priority_items(self):
        # 没有明细节时，路线节里的待实施 P1/P2/P3 仍是权威条目。
        text = """
## 实施路线与优先级
### P0 前置硬锁
状态：已完成
### P1 门禁下沉
状态：已纳入更新计划（待实施）
### P2 系统操作地图
状态：已纳入更新计划（待实施）
"""
        items = cockpit_v2._parse_upgrade_plan(text)
        self.assertEqual([it["key"] for it in items], ["P0 前置硬锁", "P1 门禁下沉", "P2 系统操作地图"])
        self.assertEqual(cockpit_v2.upgrade_plan_inventory_issues(text), [])

    def test_duplicate_titles_collapsed_and_flagged(self):
        text = """
## 已纳入更新计划（待实施）
### 2. 系统操作地图
状态：已纳入更新计划（待实施）
优先级：P2
### 系统操作地图（Feature / Ops Map）
状态：已纳入更新计划（待实施）
优先级：P2
"""
        items = cockpit_v2._parse_upgrade_plan(text)
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0]["title"], "系统操作地图（Feature / Ops Map）")
        issues = cockpit_v2.upgrade_plan_inventory_issues(text)
        self.assertTrue(any("规范化标题相同" in msg for msg in issues))

    def test_real_upgrade_plan_is_unique_and_complete(self):
        root = Path(__file__).resolve().parent.parent
        plan = (root / "docs" / "system-upgrade-plan.md").read_text(encoding="utf-8")
        items = cockpit_v2._parse_upgrade_plan(plan)
        self.assertEqual(cockpit_v2.upgrade_plan_inventory_issues(plan), [])
        titles = [it["title"] for it in items]
        self.assertEqual(
            titles,
            [
                "前置硬锁",
                "完成声明门禁（「已完成」三处对账铁律）",
                "可视化证据回传验收",
                "系统操作地图（Feature / Ops Map）",
                "技能三题考卷验收与规则分层",
                "机器硬锁持续下沉",
                "决策页四格回测与改版",
                "Muse 交卷卡片摘要完整与链接内联",
                "订阅余量统一账本",
                "驾驶舱全景规划页签",
            ],
        )
        counts = {"done": 0, "in_progress": 0, "planned": 0, "unknown": 0}
        for it in items:
            counts[it["status"]] += 1
        # P0 两项、第 1、2、5、6 项已完成；第 4、7、8 项为进行中；第 3 项待实施。
        self.assertEqual(counts, {"done": 6, "in_progress": 3, "planned": 1, "unknown": 0})
        by_title = {it["title"]: it["status"] for it in items}
        self.assertEqual(by_title["可视化证据回传验收"], "done")
        self.assertEqual(by_title["系统操作地图（Feature / Ops Map）"], "done")
        self.assertEqual(by_title["决策页四格回测与改版"], "done")
        self.assertEqual(by_title["Muse 交卷卡片摘要完整与链接内联"], "done")
        self.assertEqual(by_title["技能三题考卷验收与规则分层"], "planned")
        self.assertEqual(by_title["机器硬锁持续下沉"], "in_progress")
        self.assertEqual(by_title["订阅余量统一账本"], "in_progress")
        self.assertEqual(by_title["驾驶舱全景规划页签"], "in_progress")
        identities = [cockpit_v2._normalize_plan_identity(it["title"]) for it in items]
        self.assertEqual(len(identities), len(set(identities)))
        self.assertTrue(all(it["level"] for it in items))

    def test_rewritten_overview_status_is_flagged(self):
        root = Path(__file__).resolve().parent.parent
        plan = (root / "docs" / "system-upgrade-plan.md").read_text(encoding="utf-8")
        polluted = plan.replace(
            "路线索引（非独立任务，不写状态行，不计入驾驶舱条目）：对应下方权威清单第 3 项。",
            "状态：已纳入更新计划（待实施）\n\n对应下方权威清单第 2 项。",
            1,
        )
        items = cockpit_v2._parse_upgrade_plan(polluted)
        # 路线索引被去重后：第 3 项待实施，第 4、7、8 项进行中，第 1、2、5、6 项已完成。
        self.assertEqual(sum(1 for it in items if it["status"] == "planned"), 1)
        self.assertEqual(sum(1 for it in items if it["status"] == "in_progress"), 3)
        self.assertFalse(any(it["key"] == "P3 技能三题考卷与规则分层" for it in items))
        issues = cockpit_v2.upgrade_plan_inventory_issues(polluted)
        self.assertTrue(any("P3 技能三题考卷与规则分层" in msg and "重复登记" in msg for msg in issues))

    def test_inventory_cli_passes_real_doc_and_blocks_duplicates(self):
        root = Path(__file__).resolve().parent.parent
        script = root / "scripts" / "guards" / "upgrade_plan_inventory.py"
        good = subprocess.run(["python3", str(script)], capture_output=True, text=True)
        self.assertEqual(good.returncode, 0, good.stderr)
        self.assertIn("权威条目 10 条", good.stdout)
        with tempfile.TemporaryDirectory() as tmp:
            polluted = (root / "docs" / "system-upgrade-plan.md").read_text(encoding="utf-8")
            polluted = polluted.replace(
                "路线索引（非独立任务，不写状态行，不计入驾驶舱条目）：对应下方权威清单第 3 项。",
                "状态：已纳入更新计划（待实施）\n\n对应下方权威清单第 2 项。",
                1,
            )
            path = Path(tmp) / "plan.md"
            path.write_text(polluted, encoding="utf-8")
            bad = subprocess.run(["python3", str(script), "--doc", str(path)], capture_output=True, text=True)
            self.assertEqual(bad.returncode, 1)
            self.assertIn("阻断", bad.stderr)
            self.assertIn("P3 技能三题考卷与规则分层", bad.stderr)


class TestDeploys(unittest.TestCase):
    def test_details(self):
        dash = make_dash(self)
        db = Path(tempfile.mkdtemp(prefix="ledger_")) / "work_ledger.sqlite"
        self.addCleanup(shutil.rmtree, db.parent, ignore_errors=True)
        sha40 = "35494a0919b29b31cab78b265a6d087b34c0770b"
        create_ledger(db, [
            {"task_id": f"deploy-ai-hub-{sha40}", "started_at": NOW - timedelta(hours=1), "result": "success", "duration": 10.6},
            {"task_id": f"deploy-ai-hub-{'0' * 40}", "started_at": NOW - timedelta(hours=2), "result": "failure"},
            {"task_id": "misc-task", "task_type": "research", "started_at": NOW - timedelta(minutes=30)},
        ])
        dash.ledger_path = db
        deploys = cockpit_v2.build("tasks", dash, NOW)["deploys"]
        self.assertTrue(deploys["available"])
        self.assertEqual(len(deploys["items"]), 3)
        first = deploys["items"][0]
        self.assertEqual(first["sha"], "35494a0")
        self.assertEqual(first["repo"], "ai-hub")
        self.assertEqual(first["result_label"], "成功")
        self.assertEqual(first["duration_seconds"], 10.6)
        self.assertEqual(deploys["items"][1]["result"], "failure")
        self.assertEqual(deploys["total_7d"], 2)
        self.assertEqual(deploys["failures_7d"], 1)
        self.assertIsNotNone(deploys["last_success_at_cn"])
        dumped = json.dumps(deploys, ensure_ascii=False)
        self.assertNotIn("run_id", dumped)
        self.assertNotIn("output_ref", dumped)
        self.assertNotIn("delivery-secret", dumped)

    def test_corrupt_db(self):
        dash = make_dash(self)
        bad = Path(tempfile.mkdtemp(prefix="ledger_bad_")) / "work_ledger.sqlite"
        self.addCleanup(shutil.rmtree, bad.parent, ignore_errors=True)
        bad.write_bytes(b"this is not sqlite")
        dash.ledger_path = bad
        deploys = cockpit_v2.build("tasks", dash, NOW)["deploys"]
        self.assertFalse(deploys["available"])
        self.assertEqual(deploys["items"], [])

    def test_missing(self):
        dash = make_dash(self)
        deploys = cockpit_v2.build("tasks", dash, NOW)["deploys"]
        self.assertFalse(deploys["available"])


class TestFreshness(unittest.TestCase):
    def test_items_and_json_older_wins(self):
        dash = make_dash(self)
        swap(self, "RUNNER", quiet_runner)
        swap(self, "TCP_PROBE", false_tcp)
        swap(self, "TLS_PROBE", none_tls)
        root = Path(dash.root)
        # JSON 时间比 mtime 旧 → 取旧 → stale
        write_json(root / "outputs" / "quant_signals.json", {"updated_at": iso_cn(NOW - timedelta(hours=37))})
        set_mtime(root / "outputs" / "quant_signals.json", NOW)
        # JSON 新、mtime 旧 → 取旧 mtime → stale
        write_json(root / "outputs" / "sector_cards.json", {"updated_at": iso_cn(NOW - timedelta(hours=1)), "sectors": []})
        set_mtime(root / "outputs" / "sector_cards.json", NOW - timedelta(hours=40))
        # 正常
        write_json(root / "outputs" / "system_status.json", {"generated_at": iso_cn(NOW - timedelta(hours=1))})
        set_mtime(root / "outputs" / "system_status.json", NOW)
        # 目录类
        pdir = Path(dash.vault) / "inbox" / "muse" / "pending"
        pdir.mkdir(parents=True)
        f = pdir / f"{fname_prefix(NOW - timedelta(minutes=10))}_x.json"
        write_json(f, {"task_id": "t", "result_text": "x"})
        set_mtime(f, NOW - timedelta(minutes=10))
        ops = cockpit_v2.build("ops", dash, NOW)
        fresh = ops["freshness"]
        self.assertEqual(fresh["rules"], {"daily_hours": 36, "weekly_days": 8})
        by_key = {it["key"]: it for it in fresh["items"]}
        self.assertEqual(by_key["quant_signals"]["status"], "stale")
        self.assertEqual(by_key["sector_cards"]["status"], "stale")
        self.assertEqual(by_key["system_status"]["status"], "ok")
        self.assertEqual(by_key["muse_pending"]["status"], "ok")
        self.assertEqual(by_key["trend_radar"]["status"], "missing")
        self.assertTrue(by_key["trend_radar"]["optional"])
        self.assertEqual(by_key["latest_report"]["status"], "missing")
        # 排序：非可选问题置顶
        self.assertIn(fresh["items"][0]["status"], ("stale", "missing"))
        self.assertFalse(fresh["items"][0].get("optional", False))
        self.assertEqual(fresh["counts"]["ok"], 2)

    def test_dir_missing(self):
        dash = make_dash(self)
        updated = cockpit_v2._dir_latest_mtime(dash, "inbox/muse/pending")
        self.assertIsNone(updated)


class TestMuseFlow(unittest.TestCase):
    def test_merge_states(self):
        dash = make_dash(self)
        vault = Path(dash.vault)
        ack_note = "验收通过：" + "好" * 100
        write_json(vault / "muse" / "outbox.json", {
            "schema": "muse_outbox_v1",
            "items": [
                {"task_id": "t-acked", "topic": "完成的任务", "instruction": "SECRET-INSTRUCTION-FULL",
                 "priority": "high", "created_at": zulu(NOW - timedelta(days=1, hours=1)),
                 "status": "done", "acked_at": zulu(NOW - timedelta(days=1)), "ack_note": ack_note},
                {"task_id": "t-failed", "topic": "失败的任务", "instruction": "x",
                 "priority": "low", "created_at": zulu(NOW - timedelta(hours=20)), "status": "failed"},
                {"task_id": "t-expired", "topic": "过期任务", "priority": "normal",
                 "created_at": zulu(NOW - timedelta(days=2)), "status": "pending",
                 "expires_at": zulu(NOW - timedelta(days=1))},
                {"task_id": "t-submitted", "topic": "已交卷任务", "priority": "high",
                 "created_at": zulu(NOW - timedelta(hours=9)), "status": "pending"},
                {"task_id": "t-dispatched", "topic": "待执行任务", "priority": "normal",
                 "created_at": zulu(NOW - timedelta(hours=5)), "status": "pending"},
            ],
        })
        submitted = NOW - timedelta(hours=8)
        pdir = vault / "inbox" / "muse" / "pending"
        write_json(pdir / f"{fname_prefix(submitted)}_4d105a6d1d32.json",
                   {"schema": "muse_inbox_v1", "task_id": "t-submitted", "result_text": "已交卷内容"})
        write_json(pdir / f"{fname_prefix(NOW - timedelta(hours=7))}_bbbb.json",
                   {"schema": "muse_inbox_v1", "task_id": "t-inbox-only", "result_text": "独立草稿"})
        flow = cockpit_v2.build("tasks", dash, NOW)["muse_flow"]
        by_id = {e["task_id"]: e for e in flow["items"]}
        self.assertEqual(by_id["t-acked"]["state"], "acked")
        self.assertEqual(by_id["t-acked"]["state_label"], "已回执完成")
        self.assertLessEqual(len(by_id["t-acked"]["note"]), 60)
        self.assertTrue(by_id["t-acked"]["note"].startswith("验收通过"))
        self.assertEqual(by_id["t-failed"]["state"], "failed")
        self.assertEqual(by_id["t-expired"]["state"], "expired")
        self.assertEqual(by_id["t-submitted"]["state"], "submitted")
        self.assertEqual(by_id["t-submitted"]["origin"], "outbox")
        self.assertEqual(by_id["t-submitted"]["at"], iso(submitted))
        self.assertEqual(by_id["t-dispatched"]["state"], "dispatched")
        self.assertEqual(by_id["t-inbox-only"]["origin"], "inbox")
        self.assertEqual(by_id["t-inbox-only"]["state"], "submitted")
        self.assertEqual(flow["counts"]["submitted"], 2)
        self.assertEqual(flow["counts"]["acked"], 1)
        self.assertEqual(flow["counts"]["expired"], 1)
        self.assertTrue(flow["outbox_available"] and flow["inbox_available"])
        dumped = json.dumps(flow, ensure_ascii=False)
        self.assertNotIn("SECRET-INSTRUCTION", dumped)


SECTOR_CARD_SEED = {
    "updated_at": None,
    "sectors": [
        {"id": "cn-broad", "name": "A股宽基", "tier": "core", "quant": {"ma10_above": True, "momentum_rank": 1, "valuation_pct": 20.0}},
        {"id": "chinext-50", "name": "创业50", "tier": "core", "quant": {"ma10_above": False, "momentum_rank": 9, "valuation_pct": None}},
        {"id": "hang-seng-tech", "name": "恒生科技", "tier": "core", "quant": {"ma10_above": True, "momentum_rank": 3, "valuation_pct": 15.0}},
        {"id": "nasdaq-100", "name": "纳指100", "tier": "core", "quant": {"ma10_above": True, "momentum_rank": 2, "valuation_pct": None}},
        {"id": "dividend-low-vol", "name": "红利低波", "tier": "core", "quant": {"ma10_above": True, "momentum_rank": 5, "valuation_pct": 40.0}},
        {"id": "gold", "name": "黄金", "tier": "satellite", "quant": {"ma10_above": True, "momentum_rank": 4, "valuation_pct": None}},
        {"id": "robotics", "name": "机器人", "tier": "satellite", "quant": {"ma10_above": False, "momentum_rank": 6, "valuation_pct": None}},
        {"id": "brokerages", "name": "券商", "tier": "satellite", "quant": {"ma10_above": False, "momentum_rank": 7, "valuation_pct": 3.5}},
        {"id": "semiconductors", "name": "半导体", "tier": "satellite", "quant": {"ma10_above": True, "momentum_rank": 8, "valuation_pct": None}},
        {"id": "low-altitude", "name": "低空经济", "tier": "satellite", "quant": {"ma10_above": False, "momentum_rank": 10, "valuation_pct": None}},
        {"id": "silver-economy", "name": "银发经济", "tier": "satellite", "quant": {"ma10_above": False, "momentum_rank": 11, "valuation_pct": None}},
    ],
}


class TestSectorsAndOverseas(unittest.TestCase):
    def setUp(self):
        self.dash = make_dash(self)
        cards = json.loads(json.dumps(SECTOR_CARD_SEED))
        cards["updated_at"] = iso_cn(NOW - timedelta(hours=1))
        cards["sectors"][0]["last_report_date"] = (NOW - timedelta(days=2)).astimezone(CN_TZ).date().isoformat()
        cards["sectors"][0]["evidence_chain"] = ["report-a"]
        cards["sectors"][5]["last_report_date"] = (NOW - timedelta(days=30)).astimezone(CN_TZ).date().isoformat()
        cards["sectors"][5]["evidence_chain"] = ["old"]
        write_json(Path(self.dash.root) / "outputs" / "sector_cards.json", cards)
        pdir = Path(self.dash.vault) / "inbox" / "muse" / "pending"
        write_json(pdir / "20261203T164309Z_4d105a6d1d32.json", {
            "schema": "muse_inbox_v1",
            "task_id": "muse-20261203T151149Z-443e3160",
            "result_text": "纳斯达克100与黄金补缺（窗口 2026-12-03）：纳斯达克 100 交 2 条，黄金交 3 条。\n\n纳斯达克100：\n1. 观点一",
            "sources": [
                {"title": "高盛：2027 Outlook", "url": "https://example.com/report"},
                {"title": "坏链接", "url": "https://example.org/%5Cx"},
                {"title": "非加密", "url": "http://example.org"},
                {"title": "本机", "url": "https://127.0.0.1/x"},
            ],
        })
        write_json(pdir / "20261204T020000Z_bbbb.json", {
            "schema": "muse_inbox_v1",
            "task_id": "muse-lowalt",
            "result_text": "低空经济与创业板50补缺（窗口 2026-12-04）：两个板块均为空窗，如实报空，不凑数。",
        })
        write_json(pdir / "20261204T030000Z_cccc.json", {
            "schema": "muse_inbox_v1",
            "task_id": "overseas-radar-20261204",
            "result_text": ("今日海外源抓取（2026-12-04，Reddit 与 Polymarket 为主，顺带提及纳斯达克100）：共 9 条。\n"
                            "AI 开源：\n1. 某开源项目发布 2026-12-03，值得关注。\n2. 新模型仓库更新。\n"
                            "预测市场：\n1. 某事件概率上升。"),
            "sources": [
                {"title": "ok", "url": "https://example.org/a"},
                {"title": "bad", "url": "https://example.org/%5Cx"},
            ],
        })
        self.decision = cockpit_v2.build("decision", self.dash, NOW)

    def test_sector_states(self):
        sectors = self.decision["sectors"]
        by_id = {it["id"]: it for it in sectors["items"]}
        self.assertEqual(len(sectors["items"]), 11)
        self.assertEqual(by_id["cn-broad"]["report_state"], "latest")
        self.assertEqual(by_id["cn-broad"]["report_state_label"], "有最新研报")
        nas = by_id["nasdaq-100"]
        self.assertEqual(nas["report_state"], "pending_review")
        self.assertIsNotNone(nas["pending_draft"])
        self.assertFalse(nas["pending_draft"]["empty_window"])
        self.assertTrue(nas["pending_draft"]["headline"].startswith("纳斯达克100与黄金补缺"))
        self.assertEqual(by_id["gold"]["report_state"], "pending_review")
        self.assertTrue(by_id["low-altitude"]["pending_draft"]["empty_window"])
        self.assertTrue(by_id["chinext-50"]["pending_draft"]["empty_window"])
        self.assertEqual(by_id["silver-economy"]["report_state"], "missing")
        self.assertEqual(sectors["counts"], {"latest": 1, "pending_review": 4, "digested": 0, "missing": 6})

    def test_overseas(self):
        overseas = self.decision["overseas"]
        self.assertTrue(overseas["available"])
        latest = overseas["latest"]
        self.assertEqual(latest["item_count"], 9)
        self.assertEqual(overseas["history_count"], 1)
        names = [g["name"] for g in latest["groups"]]
        self.assertIn("AI 开源", names)
        ai = next(g for g in latest["groups"] if g["name"] == "AI 开源")
        self.assertEqual(ai["items"][0]["date"], "2026-12-03")
        self.assertEqual(len(latest["sources"]), 1)
        self.assertEqual(latest["sources"][0]["domain"], "example.org")


class TestOverseasFullSummaryAndLinks(unittest.TestCase):
    def setUp(self):
        self.dash = make_dash(self)
        pdir = Path(self.dash.vault) / "inbox" / "muse" / "pending"
        long_body = (
            "Example Beta 报告更新；这是一段非常长的正文内容，"
            "用来测试摘要是否会被截断，确保完整保留中文分号后面的所有内容，"
            "字数必须超过八十个字符才能通过断言检查，这里继续补充一些文字以满足长度要求。"
        )
        text = (
            "共 3 条\n\n"
            "AI 开源：\n"
            "1. Example Alpha 最新动态 2026-12-03\n"
            "Polymarket（2026-12-03 16:40 UTC 快照，赔率实时变动）：\n"
            f"2. {long_body}\n"
            "其他：\n"
            "3. 毫无关联的条目 C\n"
        )
        write_json(pdir / "20261204T040000Z_linktest.json", {
            "schema": "muse_inbox_v1",
            "task_id": "overseas-radar-linktest",
            "result_text": text,
            "sources": [
                {"title": "Example Alpha News", "url": "https://example.org/alpha"},
                {"title": "Example Beta 报告", "url": "https://example.org/beta-report"},
                {"title": "Example Beta 仓库", "url": "https://example.com/beta-repo"},
                {"title": "Unrelated Source", "url": "https://example.org/unrelated"},
            ],
        })
        self.decision = cockpit_v2.build("decision", self.dash, NOW)
        self.overseas = self.decision["overseas"]
        self.latest = self.overseas["latest"]
        self.long_body = long_body

    def test_available_and_counts(self):
        self.assertTrue(self.overseas["available"])
        self.assertEqual(self.latest["item_count"], 3)
        self.assertEqual(self.overseas["history_count"], 1)

    def test_long_group_heading_preserved(self):
        names = [g["name"] for g in self.latest["groups"]]
        self.assertIn("Polymarket（2026-12-03 16:40 UTC 快照，赔率实时变动）", names)

    def test_full_summary_not_truncated(self):
        poly = next(g for g in self.latest["groups"] if g["name"].startswith("Polymarket"))
        item_b = poly["items"][0]
        self.assertEqual(item_b["summary"], self.long_body)
        self.assertIn("；", item_b["summary"])
        self.assertGreater(len(item_b["summary"]), 80)

    def test_item_a_matched(self):
        ai = next(g for g in self.latest["groups"] if g["name"] == "AI 开源")
        item_a = ai["items"][0]
        self.assertEqual(item_a["link_status"], "matched")
        urls = [s["url"] for s in item_a["sources"]]
        self.assertIn("https://example.org/alpha", urls)

    def test_item_b_matched_two_sources(self):
        poly = next(g for g in self.latest["groups"] if g["name"].startswith("Polymarket"))
        item_b = poly["items"][0]
        self.assertEqual(item_b["link_status"], "matched")
        urls = sorted(s["url"] for s in item_b["sources"])
        self.assertEqual(urls, ["https://example.com/beta-repo", "https://example.org/beta-report"])

    def test_item_c_unmatched(self):
        other = next(g for g in self.latest["groups"] if g["name"] == "其他")
        item_c = other["items"][0]
        self.assertEqual(item_c["link_status"], "未匹配链接")
        self.assertEqual(item_c["sources"], [])

    def test_unmatched_sources(self):
        unmatched = self.latest.get("unmatched_sources", [])
        urls = [s["url"] for s in unmatched]
        self.assertIn("https://example.org/unrelated", urls)
        titles = [s["title"] for s in unmatched]
        self.assertIn("Unrelated Source", titles)

    def test_top_level_sources_cleaned(self):
        top_urls = [s["url"] for s in self.latest["sources"]]
        self.assertIn("https://example.org/alpha", top_urls)
        self.assertNotIn("https://example.org/%5Cx", top_urls)


class TestOverseasRealWorldLinkMapping(unittest.TestCase):
    def setUp(self):
        self.dash = make_dash(self)
        pdir = Path(self.dash.vault) / "inbox" / "muse" / "pending"
        text = (
            "共 4 条\n"
            "AI 开源：\n"
            "1. OpenAI 十项数学进展与公开仓库 openai/math：后半段正文保持完整。\n"
            "美国科技大事件：\n"
            "2. NSA/CISA/ONCD 联合声明，2026-12-02：正文提到密码学安全。\n"
            "3. 英伟达与 SpaceX 合作轨道数据中心，2026-12-01/02：后半段正文。\n"
            "Polymarket（2026-12-03 16:40 UTC 快照，赔率实时变动）：\n"
            "4. 黄仁勋参议院听证会说了什么：后半段正文。\n"
        )
        write_json(pdir / "20261204T050000Z_linktest2.json", {
            "schema": "muse_inbox_v1",
            "task_id": "overseas-radar-linktest2",
            "result_text": text,
            "sources": [
                {"title": "OpenAI：十项数学进展", "url": "https://example.org/openai-article"},
                {"title": "OpenAI：math GitHub 仓库", "url": "https://example.com/openai-math-repo"},
                {"title": "NSA：AI 与密码学联合声明", "url": "https://example.org/nsa-statement"},
                {"title": "英伟达：SpaceX 轨道数据中心", "url": "https://example.org/nvidia-spacex"},
                {"title": "Polymarket：黄仁勋听证会", "url": "https://example.org/huang-hearing"},
                {"title": "Unrelated Source", "url": "https://example.org/unrelated2"},
            ],
        })
        self.decision = cockpit_v2.build("decision", self.dash, NOW)
        self.latest = self.decision["overseas"]["latest"]

    def _item(self, pred):
        for g in self.latest["groups"]:
            for it in g["items"]:
                if pred(it):
                    return it
        self.fail("item not found")

    def test_openai_gets_article_and_repo(self):
        it = self._item(lambda x: "OpenAI" in (x.get("title") or ""))
        urls = [s["url"] for s in it["sources"]]
        self.assertEqual(it["link_status"], "matched")
        self.assertIn("https://example.org/openai-article", urls)
        self.assertIn("https://example.com/openai-math-repo", urls)

    def test_nsa_nvidia_huang_matched(self):
        nsa = self._item(lambda x: "NSA" in (x.get("title") or ""))
        nv = self._item(lambda x: "英伟达" in (x.get("title") or ""))
        hu = self._item(lambda x: "黄仁勋" in (x.get("title") or ""))
        self.assertIn("https://example.org/nsa-statement", [s["url"] for s in nsa["sources"]])
        self.assertIn("https://example.org/nvidia-spacex", [s["url"] for s in nv["sources"]])
        self.assertIn("https://example.org/huang-hearing", [s["url"] for s in hu["sources"]])

    def test_unrelated_unmatched(self):
        urls = [s["url"] for s in self.latest.get("unmatched_sources", [])]
        self.assertEqual(urls, ["https://example.org/unrelated2"])


class TestProcessedMuseDrafts(unittest.TestCase):
    """消化后草稿只在 processed/ 时，Tab 1 海外前沿与板块卡仍能展示。"""

    def setUp(self):
        self.dash = make_dash(self)
        cards = json.loads(json.dumps(SECTOR_CARD_SEED))
        cards["updated_at"] = iso_cn(NOW - timedelta(hours=1))
        cards["sectors"][0]["last_report_date"] = (NOW - timedelta(days=2)).astimezone(CN_TZ).date().isoformat()
        cards["sectors"][0]["evidence_chain"] = ["report-a"]
        write_json(Path(self.dash.root) / "outputs" / "sector_cards.json", cards)
        pdir = Path(self.dash.vault) / "inbox" / "muse" / "pending"
        pdir.mkdir(parents=True, exist_ok=True)
        processed = Path(self.dash.vault) / "inbox" / "muse" / "processed"
        write_json(processed / "20261203T164309Z_4d105a6d1d32.json", {
            "schema": "muse_inbox_v1",
            "task_id": "muse-20261203T151149Z-443e3160",
            "result_text": "纳斯达克100与黄金补缺（窗口 2026-12-03）：纳斯达克 100 交 2 条，黄金交 3 条。",
        })
        write_json(processed / "20261204T020000Z_bbbb.json", {
            "schema": "muse_inbox_v1",
            "task_id": "muse-lowalt",
            "result_text": "低空经济与创业板50补缺（窗口 2026-12-04）：两个板块均为空窗，如实报空，不凑数。",
        })
        write_json(processed / "20261203T165928Z_4048641f5283.json", {
            "schema": "muse_inbox_v1",
            "task_id": "overseas-radar-20261204",
            "result_text": "今日海外源抓取（2026-12-04）：共 9 条。\nAI 开源：\n1. 某项目 2026-12-03。",
            "sources": [{"title": "ok", "url": "https://example.org/a"}],
        })
        self.decision = cockpit_v2.build("decision", self.dash, NOW)

    def test_sectors_use_digested_state(self):
        sectors = self.decision["sectors"]
        by_id = {it["id"]: it for it in sectors["items"]}
        self.assertEqual(by_id["cn-broad"]["report_state"], "latest")
        nas = by_id["nasdaq-100"]
        self.assertEqual(nas["report_state"], "digested")
        self.assertEqual(nas["report_state_label"], "交卷已处理")
        self.assertEqual(nas["pending_draft"]["inbox_folder"], "processed")
        self.assertTrue(nas["pending_draft"]["headline"].startswith("纳斯达克100与黄金补缺"))
        self.assertEqual(by_id["gold"]["report_state"], "digested")
        self.assertTrue(by_id["low-altitude"]["pending_draft"]["empty_window"])
        self.assertEqual(by_id["chinext-50"]["report_state"], "digested")
        self.assertEqual(by_id["silver-economy"]["report_state"], "missing")
        self.assertEqual(sectors["counts"]["pending_review"], 0)
        self.assertGreaterEqual(sectors["counts"]["digested"], 3)

    def test_overseas_still_available(self):
        overseas = self.decision["overseas"]
        self.assertTrue(overseas["available"])
        self.assertEqual(overseas["latest"]["task_id"], "overseas-radar-20261204")
        self.assertEqual(overseas["latest"]["item_count"], 9)
        self.assertGreaterEqual(overseas["history_count"], 1)

    def test_freshness_ok_from_processed_only(self):
        ops = cockpit_v2.build("ops", self.dash, NOW)
        by_key = {it["key"]: it for it in ops["freshness"]["items"]}
        self.assertEqual(by_key["muse_pending"]["status"], "ok")
        self.assertEqual(by_key["muse_pending"]["name"], "Muse 交卷")


class TestTrendRadar(unittest.TestCase):
    def test_present(self):
        dash = make_dash(self)
        write_json(Path(dash.root) / "outputs" / "trend_radar.json", {
            "schema": "trend_radar_v1",
            "updated_at": iso_cn(NOW - timedelta(hours=2)),
            "summary": {"matched_items": 12, "new_items": 3, "platforms": 8, "platforms_ok": 7,
                        "last_crawl": iso(NOW - timedelta(hours=1)), "group_counts": {"AI": 5}},
            "items": [
                {"title": "热帖", "url": "https://example.com/a", "source": "reddit", "category": "AI",
                 "rank": 1, "is_new": True, "last_seen": iso(NOW - timedelta(minutes=20))},
                {"title": "坏链接", "url": "http://example.com/b"},
            ],
        })
        trend = cockpit_v2.build("decision", dash, NOW)["trend_radar"]
        self.assertTrue(trend["connected"])
        self.assertEqual(len(trend["items"]), 1)
        self.assertIsNotNone(trend["summary"]["last_crawl_cn"])
        self.assertEqual(trend["freshness"]["status"], "ok")

    def test_missing(self):
        dash = make_dash(self)
        trend = cockpit_v2.build("decision", dash, NOW)["trend_radar"]
        self.assertFalse(trend["connected"])
        self.assertIn("T-75", trend["note"])


class TestReviewQueue(unittest.TestCase):
    def test_items_and_overdue(self):
        reads = {
            "review_queue_preview": {
                "schema": "review_preview_v1",
                "items": [
                    {"item_id": "a", "source": "muse", "title": "甲", "url": "https://example.com",
                     "enqueued_at": iso(NOW - timedelta(hours=20)), "dwell_hours": 20.0, "status": "pending"},
                    {"item_id": "b", "source": "wechat", "title": "乙", "url": "https://example.org",
                     "enqueued_at": iso(NOW - timedelta(hours=2)), "dwell_hours": 2.0, "status": "pending"},
                ],
                "skipped_count": 0,
            },
            "review_queue_health": {"pending_count": 2, "max_dwell_hours": 20.0, "alert_over_12h": 1,
                                    "digested_24h": 5, "timeout_rejected_24h": 0},
            "inbox_pending_summary": {"count": 3, "newest_at": iso(NOW), "oldest_at": iso(NOW - timedelta(days=1))},
        }
        dash = make_dash(self, read_map=reads)
        rq = cockpit_v2.build("decision", dash, NOW)["review_queue"]
        self.assertEqual(rq["items"][0]["item_id"], "a")
        self.assertTrue(rq["items"][0]["overdue"])
        self.assertEqual(rq["items"][0]["source_label"], "Muse 交卷")
        self.assertEqual(rq["items"][0]["queued_at"], rq["items"][0]["enqueued_at"])
        self.assertTrue(rq["items"][0]["queued_at_cn"])
        self.assertFalse(rq["items"][1]["overdue"])
        self.assertEqual(rq["health"]["pending_count"], 2)
        self.assertEqual(rq["overdue_threshold_hours"], 12)
        self.assertEqual(rq["muse_pending"]["count"], 3)
        self.assertEqual(len(rq["by_source"]), 2)


class TestDeliveries(unittest.TestCase):
    def test_deliveries(self):
        gh = {
            "pulls": [{"number": 40, "title": "进行中", "html_url": "https://example.com/pr/40",
                       "draft": True, "updated_at": iso(NOW - timedelta(hours=1))}],
            "validate.yml": {"status": "completed", "conclusion": "success",
                             "updated_at": iso(NOW - timedelta(minutes=30)), "head_sha": "86b4e9bfffff"},
        }
        pulls = {"status": "ok", "items": [{"number": 37, "title": "已合并", "merged_at": iso(NOW - timedelta(days=1)),
                                            "html_url": "https://example.com/pr/37"}]}
        dash = make_dash(self, github_latest=gh, pulls=pulls)
        delivery = cockpit_v2.build("tasks", dash, NOW)["deliveries"]
        self.assertEqual(delivery["github_status"], "ok")
        self.assertEqual(len(delivery["merged"]), 1)
        self.assertIsNotNone(delivery["merged"][0]["merged_at_cn"])
        self.assertTrue(delivery["open"][0]["draft"])
        self.assertEqual(delivery["ci"]["sha"], "86b4e9b")

    def test_github_unavailable(self):
        dash = make_dash(self)
        delivery = cockpit_v2.build("tasks", dash, NOW)["deliveries"]
        self.assertEqual(delivery["github_status"], "unavailable")
        self.assertIsNone(delivery["ci"])


class TestHost(unittest.TestCase):
    def test_proc_injection(self):
        tmp = Path(tempfile.mkdtemp(prefix="proc_"))
        self.addCleanup(shutil.rmtree, tmp, ignore_errors=True)
        (tmp / "loadavg").write_text("1.50 1.00 0.75 2/300 1234\n")
        (tmp / "meminfo").write_text("MemTotal:       8388608 kB\nMemAvailable:   4194304 kB\n")
        (tmp / "uptime").write_text("7200.00 10000.00\n")
        metrics = cockpit_v2._host_metrics(NOW, proc_root=tmp)
        self.assertEqual(metrics["load_1m"], 1.5)
        self.assertEqual(metrics["mem_total_mb"], 8192)
        self.assertEqual(metrics["mem_avail_mb"], 4096)
        self.assertEqual(metrics["mem_used_pct"], 50)
        self.assertEqual(metrics["uptime_hours"], 2.0)
        self.assertIn(metrics["status"], ("ok", "warn", "error"))

    def test_missing_proc(self):
        tmp = Path(tempfile.mkdtemp(prefix="proc_empty_"))
        self.addCleanup(shutil.rmtree, tmp, ignore_errors=True)
        metrics = cockpit_v2._host_metrics(NOW, proc_root=tmp)
        self.assertIsNone(metrics["load_1m"])
        self.assertIsNone(metrics["mem_used_pct"])

    def test_status_thresholds(self):
        self.assertEqual(cockpit_v2._host_status(95, 10, 10), "error")
        self.assertEqual(cockpit_v2._host_status(10, 91, 10), "error")
        self.assertEqual(cockpit_v2._host_status(10, 10, 92), "error")
        self.assertEqual(cockpit_v2._host_status(80, 10, 10), "warn")
        self.assertEqual(cockpit_v2._host_status(10, 86, 10), "warn")
        self.assertEqual(cockpit_v2._host_status(10, 10, 86), "warn")
        self.assertEqual(cockpit_v2._host_status(10, 10, 10), "ok")
        self.assertEqual(cockpit_v2._host_status(None, None, None), "ok")


class TestServices(unittest.TestCase):
    def test_services_up_paths(self):
        dash = make_dash(self)
        swap(self, "RUNNER", all_up_runner)
        swap(self, "TCP_PROBE", all_up_tcp)
        services = cockpit_v2._services_block(dash, NOW)
        by_id = {s["id"]: s for s in services}
        self.assertEqual(by_id["dashboard_api"]["status"], "up")
        self.assertEqual(by_id["caddy"]["status"], "up")
        self.assertEqual(by_id["crond"]["status"], "up")
        self.assertEqual(by_id["newsnow"]["status"], "up")
        self.assertEqual(by_id["webhook"]["status"], "up")
        dumped = json.dumps(services, ensure_ascii=False)
        self.assertNotIn("127.0.0.1", dumped)

    def test_services_degraded_paths(self):
        dash = make_dash(self)
        swap(self, "RUNNER", quiet_runner)

        def tcp_only_443(host, port):
            return port == 443

        swap(self, "TCP_PROBE", tcp_only_443)
        services = cockpit_v2._services_block(dash, NOW)
        by_id = {s["id"]: s for s in services}
        self.assertEqual(by_id["caddy"]["status"], "up")
        self.assertEqual(by_id["caddy"]["detail"], "HTTPS 端口可达")
        self.assertEqual(by_id["crond"]["status"], "down")
        self.assertEqual(by_id["newsnow"]["status"], "unknown")
        self.assertEqual(by_id["newsnow"]["detail"], "docker 不可用，无法确认")
        self.assertEqual(by_id["webhook"]["status"], "down")

    def test_newsnow_not_deployed(self):
        dash = make_dash(self)

        def runner(args, **kwargs):
            key = " ".join(args)
            if "name=newsnow" in key:
                return FakeProc(0, "")
            if "name=caddy" in key:
                return FakeProc(0, "caddy|Up 1 hour")
            return FakeProc(1, "")

        swap(self, "RUNNER", runner)
        swap(self, "TCP_PROBE", false_tcp)
        services = cockpit_v2._services_block(dash, NOW)
        by_id = {s["id"]: s for s in services}
        self.assertEqual(by_id["newsnow"]["status"], "unknown")
        self.assertEqual(by_id["newsnow"]["detail"], "未部署或未接入")


class TestTls(unittest.TestCase):
    def setUp(self):
        self.dash = make_dash(self)
        cockpit_v2._MUSE_ACCESS.update({"count": 0, "errors": 0, "last_at": None, "last_status": None})

    def test_levels(self):
        for days, level in ((6, "ok"), (3, "warn"), (1, "error")):
            swap(self, "TLS_PROBE", lambda d=days: NOW + timedelta(days=d))
            sec = cockpit_v2._security_block(self.dash, NOW)
            self.assertEqual(sec["tls"]["level"], level, f"days={days}")
            self.assertTrue(sec["tls"]["available"])
        swap(self, "TLS_PROBE", none_tls)
        sec = cockpit_v2._security_block(self.dash, NOW)
        self.assertFalse(sec["tls"]["available"])
        self.assertEqual(sec["tls"]["level"], "error")

    def test_access_log_counters(self):
        cockpit_v2.record_muse_access(200, NOW)
        cockpit_v2.record_muse_access(404, NOW)
        sec = cockpit_v2._security_block(self.dash, NOW)
        log = sec["muse_access_log"]
        self.assertTrue(log["enabled"])
        self.assertEqual(log["count_since_start"], 2)
        self.assertEqual(log["error_count_since_start"], 1)
        self.assertEqual(log["last_status"], 404)
        self.assertIsNotNone(log["last_seen_at_cn"])
        self.assertEqual(len(sec["redlines"]), 3)


class TestOverview(unittest.TestCase):
    def test_levels(self):
        dash = make_dash(self, read_map={
            "review_queue_health": {"pending_count": 2, "max_dwell_hours": 3.0, "alert_over_12h": 0},
            "review_queue_preview": {"items": []},
            "quota_status": {"a": {"status": "unconfigured"}},
        })
        seed_fresh_artifacts(dash, NOW)
        swap(self, "RUNNER", all_up_runner)
        swap(self, "TCP_PROBE", all_up_tcp)
        swap(self, "TLS_PROBE", lambda: NOW + timedelta(days=6))
        overview = cockpit_v2.build("overview", dash, NOW)
        self.assertEqual(overview["health"]["level"], "ok")
        self.assertEqual(overview["health"]["label"], "系统正常")
        self.assertEqual(overview["review_backlog"]["count"], 2)
        self.assertEqual(overview["auto_refresh_seconds"], 60)

        # 服务掉线 → error
        swap(self, "TCP_PROBE", false_tcp)
        swap(self, "RUNNER", quiet_runner)
        overview = cockpit_v2.build("overview", dash, NOW)
        self.assertEqual(overview["health"]["level"], "error")

        # 服务恢复但有超时积压 → warn
        swap(self, "TCP_PROBE", all_up_tcp)
        swap(self, "RUNNER", all_up_runner)
        dash2 = make_dash(self, read_map={
            "review_queue_health": {"pending_count": 3, "max_dwell_hours": 20.0, "alert_over_12h": 2},
            "review_queue_preview": {"items": [{"item_id": "x", "dwell_hours": 20}]},
        })
        seed_fresh_artifacts(dash2, NOW)
        overview = cockpit_v2.build("overview", dash2, NOW)
        self.assertEqual(overview["health"]["level"], "warn")
        self.assertEqual(overview["review_backlog"]["overdue_count"], 2)


class TestArchitecture(unittest.TestCase):
    def test_nodes_and_edges(self):
        dash = make_dash(self)
        write_text(Path(dash.root) / "docs" / "system-upgrade-plan.md", PLAN_TEXT)
        write_text(Path(dash.root) / "scripts" / "guards" / "doc_completion_guard.py", "# guard")
        write_text(Path(dash.root) / "scripts" / "guards" / "outbound_guard.py", "# guard")
        write_json(Path(dash.root) / "outputs" / "quant_signals.json",
                   {"updated_at": iso_cn(NOW - timedelta(hours=1)), "signals": []})
        write_json(Path(dash.root) / "outputs" / "trend_radar.json",
                   {"schema": "trend_radar_v1", "updated_at": iso_cn(NOW - timedelta(hours=1)),
                    "summary": {}, "items": []})
        write_json(Path(dash.vault) / "muse" / "outbox.json",
                   {"schema": "muse_outbox_v1", "items": []})
        set_mtime(Path(dash.vault) / "muse" / "outbox.json", NOW - timedelta(hours=2))
        db = Path(tempfile.mkdtemp(prefix="ledger_arch_")) / "work_ledger.sqlite"
        self.addCleanup(shutil.rmtree, db.parent, ignore_errors=True)
        create_ledger(db, [{"task_id": "deploy-ai-hub-" + "a" * 40, "started_at": NOW - timedelta(hours=3)}])
        dash.ledger_path = db
        swap(self, "TLS_PROBE", lambda: NOW + timedelta(days=6))
        arch = cockpit_v2.build("architecture", dash, NOW)
        self.assertEqual(len(arch["layers"]), 4)
        self.assertEqual(len(arch["edges"]), 10)
        nodes = {n["id"]: n for layer in arch["layers"] for n in layer["nodes"]}
        self.assertEqual(nodes["jarvis"]["status"], "live")
        self.assertEqual(nodes["cockpit"]["status"], "running")
        self.assertIn("abc1234", nodes["cockpit"]["evidence"])
        self.assertEqual(nodes["protect_main"]["status"], "live")
        self.assertEqual(nodes["completion_gate"]["status"], "live")
        self.assertEqual(nodes["outbound_guard"]["status"], "live")
        self.assertEqual(nodes["muse_box"]["status"], "running")
        self.assertEqual(nodes["quant_job"]["status"], "running")
        self.assertEqual(nodes["trend_radar"]["status"], "running")
        self.assertEqual(nodes["vault"]["status"], "live")
        self.assertEqual(nodes["ledger"]["status"], "live")
        self.assertIn("最近部署", nodes["ledger"]["evidence"])
        self.assertEqual(nodes["caddy"]["status"], "running")
        self.assertIn("证书剩余", nodes["caddy"]["evidence"])
        self.assertIn("历史档案", arch["archive_note"])
        self.assertEqual(arch["ops_map"]["repo_path"], "docs/ops-map.md")
        self.assertEqual(arch["ops_map"]["href"], "./docs/ops-map.md")
        self.assertIn("系统操作地图", arch["ops_map"]["title"])
        self.assertNotIn("://", arch["ops_map"]["href"])


class TestPlaceholders(unittest.TestCase):
    def test_shell_detection(self):
        dash = make_dash(self, read_map={"quota_status": {"litellm": {"status": "unconfigured"}}})
        write_json(Path(dash.root) / "outputs" / "research_reports.json", {"reports": []})
        write_json(Path(dash.root) / "outputs" / "media_opportunities.json", {"items": [{"x": 1}]})
        ph = cockpit_v2.build("ops", dash, NOW)["placeholders"]
        keys = {it["key"] for it in ph["items"]}
        self.assertIn("research_reports", keys)
        self.assertIn("pr_review_status", keys)
        self.assertIn("quota_status", keys)
        self.assertNotIn("media_opportunities", keys)
        self.assertTrue(ph["collapsed"])


class TestBuildSections(unittest.TestCase):
    def test_all_sections_serializable(self):
        dash = make_dash(self, read_map={
            "review_queue_health": {"pending_count": 1, "max_dwell_hours": 1.0, "alert_over_12h": 0},
            "review_queue_preview": {"items": []},
            "inbox_pending_summary": {"count": 1, "newest_at": iso(NOW), "oldest_at": iso(NOW)},
            "quota_status": {},
        }, github_latest={"pulls": [], "validate.yml": None},
            pulls={"status": "ok", "items": []})
        seed_fresh_artifacts(dash, NOW)
        write_text(Path(dash.root) / "docs" / "system-upgrade-plan.md", PLAN_TEXT)
        write_json(Path(dash.vault) / "muse" / "outbox.json", {"schema": "muse_outbox_v1", "items": []})
        swap(self, "RUNNER", all_up_runner)
        swap(self, "TCP_PROBE", all_up_tcp)
        swap(self, "TLS_PROBE", lambda: NOW + timedelta(days=6))
        for section in ("overview", "decision", "tasks", "architecture", "ops", "commander"):
            data = cockpit_v2.build(section, dash, NOW)
            text = json.dumps(data, ensure_ascii=False)
            self.assertGreater(len(text), 10)
            self.assertEqual(data["schema"], "cockpit_v2")
            self.assertEqual(data["section"], section)
            self.assertTrue(data["generated_at"].endswith("+00:00"))
            self.assertIsInstance(data["redactions"], int)

    def test_unknown_section(self):
        dash = make_dash(self)
        with self.assertRaises(FileNotFoundError):
            cockpit_v2.build("nope", dash, NOW)

    def test_naive_now_accepted(self):
        dash = make_dash(self)
        data = cockpit_v2.build("overview", dash, NOW.replace(tzinfo=None))
        self.assertTrue(data["generated_at"].endswith("+00:00"))


if __name__ == "__main__":
    unittest.main()
