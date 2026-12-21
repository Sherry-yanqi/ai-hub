"""Architecture briefing, public repo profiles, and click-only Qwen dives."""

import io
import json
import os
from email.message import Message
from pathlib import Path
import shutil
import subprocess
import unittest
from datetime import datetime, timezone
from unittest.mock import Mock, patch

from scripts import architecture_briefing, dashboard_api, qwen_deep_dive, repo_profile


ROOT = Path(__file__).resolve().parents[1]
NODE = shutil.which("node")
NOW = datetime(2026, 12, 2, 8, 0, tzinfo=timezone.utc)
SHA = "a" * 40


def git(repo: Path, *args: str) -> None:
    subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True, text=True)


def commit_agents(repo: Path, text: str) -> str:
    repo.mkdir(parents=True, exist_ok=True)
    (repo / "AGENTS.md").write_text(text, encoding="utf-8")
    git(repo, "init", "-q")
    git(repo, "add", "AGENTS.md")
    git(repo, "-c", "user.email=dev@example.com", "-c", "user.name=dev", "commit", "-q", "-m", "agents")
    return subprocess.run(
        ["git", "-C", str(repo), "log", "-1", "--format=%H", "--", "AGENTS.md"],
        check=True, capture_output=True, text=True,
    ).stdout.strip()


HUB_TEXT = """# 规范

## 1. 普通说明
- 这不是红线 SENTINEL_NORMAL

## 2. 隐私红线
- 私有数据放在 /home/synthetichost/vault/secret 不得外发
- sk-testkey12 不得出现
- 雇主资料不得交给外部模型
- 预期年化 20% 不引用

## 7. 基础设施与运维安全红线
- 后端端口只绑定回环地址
"""

PEER_TEXT = """# 投资研究

## 2. 负面清单（严禁引入的复杂度）
- 禁止未经确认的自动实盘
- 余额 100 不得进入简报
"""


class ArchitectureBriefingTests(unittest.TestCase):
    def test_cites_committed_redlines_and_drops_worktree_secrets(self):
        workspace = Path(self.enterContext(__import__("tempfile").TemporaryDirectory()))
        hub = workspace / "ai-hub"
        peer = workspace / "investment-research-system"
        hub_sha = commit_agents(hub, HUB_TEXT)
        peer_sha = commit_agents(peer, PEER_TEXT)
        (hub / "AGENTS.md").write_text(HUB_TEXT + "\n- 工作区密钥 sk-worktree99 WORKTREE_ONLY\n", encoding="utf-8")
        record = architecture_briefing.load_agents(hub, architecture_briefing.HUB_AGENTS)
        encoded = json.dumps(record, ensure_ascii=False)
        self.assertEqual(record["commit_sha"], hub_sha)
        self.assertIn("雇主资料不得交给外部模型", encoded)
        self.assertIn("后端端口只绑定回环地址", encoded)
        self.assertIn("〔路径已省略〕", encoded)
        self.assertNotIn("SENTINEL_NORMAL", encoded)
        self.assertNotIn("/home/", encoded)
        self.assertNotIn("sk-", encoded)
        self.assertNotIn("WORKTREE_ONLY", encoded)
        self.assertNotIn("预期年化", encoded)
        peer_record = architecture_briefing.load_agents(peer, architecture_briefing.PEER_AGENTS)
        self.assertEqual(peer_record["commit_sha"], peer_sha)
        self.assertIn("禁止未经确认的自动实盘", json.dumps(peer_record, ensure_ascii=False))
        self.assertNotIn("余额", json.dumps(peer_record, ensure_ascii=False))

    def test_symlink_agents_file_is_not_read(self):
        workspace = Path(self.enterContext(__import__("tempfile").TemporaryDirectory()))
        repo = workspace / "repo"
        repo.mkdir()
        outside = workspace / "outside.md"
        outside.write_text("## 隐私红线\n- 外部内容 OUTSIDE_SECRET\n", encoding="utf-8")
        (repo / "AGENTS.md").symlink_to(outside)
        record = architecture_briefing.load_agents(repo, architecture_briefing.HUB_AGENTS)
        self.assertIsNone(record["commit_sha"])
        self.assertEqual(record["bullets"], [])
        self.assertNotIn("OUTSIDE_SECRET", json.dumps(record))

    def test_briefing_keeps_whitelist_summary_public_pulls_and_privacy_line(self):
        workspace = Path(self.enterContext(__import__("tempfile").TemporaryDirectory()))
        hub = workspace / "ai-hub"
        peer = workspace / "investment-research-system"
        commit_agents(hub, HUB_TEXT)
        commit_agents(peer, PEER_TEXT)
        seen = []

        def transport(url, headers=None, token=""):
            seen.append((url, headers or {}, token))
            self.assertNotIn("investment-research-system", url)
            self.assertNotIn("Authorization", headers or {})
            self.assertEqual(token, "")
            return 200, {}, [
                {
                    "number": 23,
                    "title": "安全状态卡",
                    "merged_at": "2026-12-02T05:27:07Z",
                    "html_url": "https://github.com/Sherry-yanqi/ai-hub/pull/23",
                },
                {
                    "number": 3,
                    "title": "私有仓标题 PRIVATE_TITLE",
                    "merged_at": "2026-12-01T00:00:00Z",
                    "html_url": "https://github.com/Sherry-yanqi/investment-research-system/pull/3",
                },
                {
                    "number": 9,
                    "title": "尚未合并",
                    "merged_at": None,
                    "html_url": "https://github.com/Sherry-yanqi/ai-hub/pull/9",
                },
                {
                    "number": 10,
                    "title": "泄漏 sk-testkey12",
                    "merged_at": "2026-12-02T01:00:00Z",
                    "html_url": "https://github.com/Sherry-yanqi/ai-hub/pull/10",
                },
            ]

        pulls = architecture_briefing.fetch_merged_pulls(transport=transport)
        self.assertEqual([item["number"] for item in pulls["items"]], [23])
        ignored = architecture_briefing.fetch_merged_pulls("Sherry-yanqi/investment-research-system", transport=transport)
        self.assertEqual(ignored["items"], [])
        self.assertEqual(len(seen), 1)
        summary = {
            "module_code": "employer-secret-name",
            "collected_at": "2020-01-01T00:00:00+00:00",
            "freshness": "fresh",
            "consistency": "consistent",
            "reason_code": "running_version_unverified",
            "stale_count": 0,
            "unresolved_count": 1,
            "disk_used_pct": 10,
            "mem_avail_mib": 100,
            "log_tail": "SECRET_LOG",
            "hostname": "ecs.internal",
            "balance": 149565.11,
        }
        briefing = architecture_briefing.build_briefing(hub, now=NOW, summary=summary, pulls=pulls, peer=peer)
        encoded = json.dumps(briefing, ensure_ascii=False)
        self.assertEqual(set(briefing["summary"]), set(architecture_briefing.SAFETY_SUMMARY_KEYS))
        self.assertEqual(briefing["summary"]["collected_at"], "2020-01-01T00:00:00+00:00")
        self.assertEqual(briefing["summary"]["freshness"], "stale")
        self.assertEqual(briefing["summary"]["module_code"], "ai-hub")
        self.assertEqual(briefing["privacy_statement"], architecture_briefing.PRIVACY_STATEMENT)
        self.assertFalse(briefing["archive"]["used_as_default"])
        self.assertEqual(briefing["archive"]["role"], "historical_archive")
        self.assertIn(architecture_briefing.PRIVACY_STATEMENT, briefing["copy_text"])
        self.assertIn(briefing["agents"][0]["commit_sha"], briefing["copy_text"])
        self.assertLessEqual(len(briefing["copy_text"]), architecture_briefing.COPY_LIMIT)
        self.assertNotIn("SECRET_LOG", encoded)
        self.assertNotIn("PRIVATE_TITLE", encoded)
        self.assertNotIn("ecs.internal", encoded)
        self.assertNotIn("149565", encoded)
        self.assertNotIn("employer-secret-name", encoded)
        self.assertNotIn("system_status", encoded)
        huge = dict(briefing)
        huge["agents"] = [{
            "path": "ai-hub/AGENTS.md",
            "commit_sha": SHA,
            "bullets": [{"heading": "隐私红线", "text": "甲" * 5000}],
        }]
        capped = architecture_briefing.render_copy(huge)
        self.assertTrue(capped.startswith("【架构简报】\n隐私声明：" + architecture_briefing.PRIVACY_STATEMENT))
        self.assertLessEqual(len(capped), architecture_briefing.COPY_LIMIT)
        self.assertTrue(capped.endswith(architecture_briefing.COPY_NOTE))

    def test_real_hub_agents_file_is_cited_without_rewriting_a_second_policy(self):
        record = architecture_briefing.load_agents(ROOT, architecture_briefing.HUB_AGENTS)
        self.assertRegex(record["commit_sha"], r"^[0-9a-f]{40}$")
        joined = "\n".join(item["text"] for item in record["bullets"])
        self.assertIn("雇主", joined)
        self.assertIn("严禁进", joined)
        self.assertNotIn("/home/", joined)
        context = architecture_briefing.public_model_context(ROOT)
        self.assertIn(record["commit_sha"], context)
        self.assertNotIn("investment-research-system/AGENTS.md", context)
        self.assertNotIn("/home/", context)


class DashboardBriefingApiTests(unittest.TestCase):
    def test_api_briefing_does_not_publish_raw_status_or_archive_body(self):
        import tempfile
        workspace = Path(self.enterContext(tempfile.TemporaryDirectory()))
        root = workspace / "ai-hub"
        vault = workspace / "vault"
        peer = workspace / "investment-research-system"
        vault.mkdir()
        commit_agents(root, HUB_TEXT)
        commit_agents(peer, PEER_TEXT)
        (root / "outputs").mkdir()
        (root / "outputs" / "system_status.summary.json").write_text(json.dumps({
            "module_code": "ai-hub",
            "collected_at": "2026-12-02T03:06:42+00:00",
            "freshness": "fresh",
            "consistency": "unknown",
            "reason_code": "running_version_unverified",
            "stale_count": 0,
            "unresolved_count": 1,
            "disk_used_pct": 41,
            "mem_avail_mib": 512,
            "log_tail": "SECRET_LOG",
        }), encoding="utf-8")
        (root / "outputs" / "system_status.json").write_text(
            '{"log_tail":"RAW_STATUS","host":"ecs.internal","balance":149565}',
            encoding="utf-8",
        )
        (root / "context").mkdir()
        (root / "context" / "my_architecture.md").write_text("旧档 ARCHIVE_SENTINEL 与 Nginx\n", encoding="utf-8")
        data = dashboard_api.DashboardData(root, vault, Mock())
        pulls = {"status": "ok", "items": [{
            "number": 23,
            "title": "安全状态卡",
            "merged_at": "2026-12-02T05:27:07Z",
            "html_url": "https://github.com/Sherry-yanqi/ai-hub/pull/23",
        }]}
        with patch("scripts.architecture_briefing.fetch_merged_pulls", return_value=pulls):
            status, _, body = self.request(data, "architecture_briefing")
        encoded = json.dumps(body, ensure_ascii=False)
        self.assertEqual(status, 200)
        self.assertEqual(body["data"]["summary"]["collected_at"], "2026-12-02T03:06:42+00:00")
        self.assertEqual(body["data"]["merged_pulls"][0]["title"], "安全状态卡")
        self.assertFalse(body["data"]["archive"]["used_as_default"])
        self.assertNotIn("RAW_STATUS", encoded)
        self.assertNotIn("SECRET_LOG", encoded)
        self.assertNotIn("ARCHIVE_SENTINEL", encoded)
        self.assertNotIn("ecs.internal", encoded)
        archive_status, _, archive = self.request(data, "context/my_architecture.md")
        self.assertEqual(archive_status, 200)
        self.assertIn("ARCHIVE_SENTINEL", archive["data"])

    def request(self, data, source):
        handler = dashboard_api.Handler.__new__(dashboard_api.Handler)
        handler.server = type("Server", (), {"dashboard": data})()
        handler.path = "/api/dashboard?source=" + source
        handler.send_response = Mock()
        handler.send_header = Mock()
        handler.end_headers = Mock()
        handler.wfile = io.BytesIO()
        handler.do_GET()
        return handler.send_response.call_args.args[0], None, json.loads(handler.wfile.getvalue())


class RepoProfileTests(unittest.TestCase):
    def transport(self, bodies, calls, token_echo=""):
        def transport(url, headers=None, token=""):
            headers = headers or {}
            calls.append((url, dict(headers), token))
            if headers.get("If-None-Match"):
                return 304, {}, None
            if not url.startswith("https://api.github.com/"):
                raise AssertionError(url)
            body = bodies[url]
            if token_echo and url.endswith("/readme") and isinstance(body, str):
                body = body + token_echo
            return 200, {"ETag": "abc"}, body
        return transport

    def test_facts_keep_source_and_time_and_mark_readme_numbers(self):
        owner_repo = "https://api.github.com/repos/octo/demo"
        bodies = {
            owner_repo: {"topics": ["llm"], "license": {"spdx_id": "MIT"}, "pushed_at": "2026-12-01T00:00:00Z"},
            owner_repo + "/languages": {"Python": 75, "Markdown": 25},
            owner_repo + "/releases?per_page=1": [{"published_at": "2026-11-01T00:00:00Z"}],
            owner_repo + "/readme": "它有 12 个示例。\n没有数字的下一句。",
            owner_repo + "/contents/": [
                {"name": "tests", "type": "dir"},
                {"name": "docs", "type": "dir"},
                {"name": "examples", "type": "dir"},
                {"name": ".github", "type": "dir"},
                {"name": "requirements.txt", "type": "file"},
                {"name": ".env", "type": "file"},
                {"name": "README.md", "type": "file"},
            ],
            owner_repo + "/contents/requirements.txt": "requests==2.31.0\n",
        }
        calls = []
        cache = Path(self.enterContext(__import__("tempfile").TemporaryDirectory())) / "cache.json"
        moment = NOW
        profiles = repo_profile.RepoProfiles(
            transport=self.transport(bodies, calls, token_echo="DASHBOARD_SYNTHETIC_VALUE"),
            cache_path=cache,
            token="DASHBOARD_SYNTHETIC_VALUE",
        )
        first = profiles.one("octo", "demo", moment)
        second = profiles.one("octo", "demo", moment.replace(year=2027))
        facts = first["facts"]
        encoded = json.dumps(first, ensure_ascii=False)
        self.assertEqual(first["status"], "ok")
        self.assertEqual(facts["languages"]["source"], "/repos/octo/demo/languages")
        self.assertEqual(facts["languages"]["fetched_at"], moment.isoformat(timespec="seconds"))
        self.assertEqual(facts["languages"]["value"][0], {"language": "Python", "bytes": 75, "share": 0.75})
        self.assertEqual(facts["topics"]["value"], ["llm"])
        self.assertEqual(facts["license"]["value"], "MIT")
        self.assertEqual(facts["pushed_at"]["value"], "2026-12-01T00:00:00Z")
        self.assertEqual(facts["released_at"]["value"], "2026-11-01T00:00:00Z")
        self.assertEqual(facts["released_at"]["source"], "/repos/octo/demo/releases?per_page=1")
        self.assertIn("12", facts["readme_excerpt"]["value"])
        self.assertIn("仓库自述，未验证", facts["readme_excerpt"]["value"])
        self.assertEqual(facts["readme_excerpt"]["verification"], "unverified_repo_statement")
        self.assertEqual(facts["signals"]["value"], {"tests": True, "docs": True, "examples": True, "ci": True})
        self.assertEqual(facts["dependencies"]["value"][0]["lines"], ["requests==2.31.0"])
        self.assertEqual(facts["dependencies"]["value"][0]["source"], "/repos/octo/demo/contents/requirements.txt")
        self.assertNotIn(".env", encoded)
        self.assertNotIn("DASHBOARD_SYNTHETIC_VALUE", encoded)
        self.assertNotIn("git clone", (ROOT / "scripts" / "repo_profile.py").read_text(encoding="utf-8"))
        self.assertNotIn("subprocess", (ROOT / "scripts" / "repo_profile.py").read_text(encoding="utf-8"))
        self.assertEqual(second["facts"]["pushed_at"]["fetched_at"], facts["pushed_at"]["fetched_at"])
        self.assertTrue(any(item[1].get("If-None-Match") == "abc" for item in calls))

    def test_missing_fields_stay_null_and_foreign_hosts_are_refused(self):
        def transport(url, headers=None, token=""):
            if url.endswith("/languages"):
                return 500, {}, None
            if url.endswith("/demo"):
                return 200, {}, {}
            return 404, {}, None
        profile = repo_profile.RepoProfiles(transport=transport).one("octo", "demo", NOW)
        self.assertIsNone(profile["facts"]["languages"]["value"])
        self.assertIsNot(profile["facts"]["languages"]["value"], 0)
        self.assertIsNone(profile["facts"]["license"]["value"])
        with self.assertRaises(OSError):
            repo_profile.public_github_json("https://example.test/repos/octo/demo")
        with self.assertRaises(ValueError):
            repo_profile.build_profile("https://example.test/octo/demo", transport=transport)


class DeepDiveTests(unittest.TestCase):
    def test_only_operator_click_calls_the_model(self):
        workspace = Path(self.enterContext(__import__("tempfile").TemporaryDirectory()))
        hub = workspace / "ai-hub"
        hub.mkdir()
        (hub / "AGENTS.md").write_text("## 隐私红线\n- 路径 /home/synthetichost/vault 不外发\n", encoding="utf-8")
        called = []

        def call(messages, api_key, base_url, model, timeout):
            called.append((messages, api_key, base_url, model, timeout))
            return {
                "what_it_does": "它在做解析。预期年化 20%。下一步看 README 的 3 个例子。",
                "engineering_point": "用状态机解析 sk-testkey12",
                "deep_dive": "强烈建议深研",
                "deep_dive_reason": "协议边界清楚",
                "arch_fit": "建议纳入体系",
                "arch_target": "不在枚举里",
            }

        with self.assertRaises(qwen_deep_dive.InteractiveOnly):
            qwen_deep_dive.interactive_deep_dive(
                trigger="cron", url="https://github.com/octo/demo", hub=hub, api_key="synthetic-key", call=call,
            )
        with self.assertRaises(qwen_deep_dive.LlmUnconfigured):
            qwen_deep_dive.interactive_deep_dive(
                trigger="operator_click", url="https://github.com/octo/demo", hub=hub, api_key="", call=call,
            )
        self.assertEqual(called, [])
        result = qwen_deep_dive.interactive_deep_dive(
            trigger="operator_click",
            url="https://github.com/octo/demo",
            hub=hub,
            api_key="synthetic-key",
            profile={"repo": "octo/demo", "status": "ok", "facts": {}},
            call=call,
        )
        self.assertEqual(len(called), 1)
        prompt = json.dumps(called[0][0], ensure_ascii=False)
        self.assertNotIn("/home/", prompt)
        self.assertNotIn("synthetic-key", prompt)
        self.assertIsNone(result["usage"])
        self.assertEqual(result["trigger"], "operator_click")
        self.assertNotIn("预期年化", result["fields"]["what_it_does"])
        self.assertIn("仓库自述，未验证", result["fields"]["what_it_does"])
        self.assertEqual(result["fields"]["engineering_point"], "")
        self.assertEqual(result["fields"]["deep_dive"], "强烈建议深研")
        self.assertEqual(result["fields"]["arch_fit"], "建议纳入体系")
        self.assertEqual(result["fields"]["arch_target"], "")
        with self.assertRaises(ValueError):
            qwen_deep_dive.save_deep_dive(workspace, result)
        saved = qwen_deep_dive.save_deep_dive(workspace / "outputs", result)
        stored = json.loads(saved.read_text(encoding="utf-8"))
        self.assertIsNone(stored["https://github.com/octo/demo"]["usage"])
        self.assertNotIn("synthetic-key", saved.read_text(encoding="utf-8"))

    def test_http_entry_rejects_unattended_callers_before_the_model(self):
        import tempfile
        workspace = Path(self.enterContext(tempfile.TemporaryDirectory()))
        root = workspace / "repo"
        vault = workspace / "vault"
        root.mkdir()
        vault.mkdir()
        (vault / "outputs").mkdir()
        data = dashboard_api.DashboardData(root, vault, Mock())
        data.profiles.one = Mock(side_effect=AssertionError("profile should not run"))
        model = Mock(side_effect=AssertionError("model should not run"))
        with patch("scripts.qwen_deep_dive.interactive_deep_dive", model), patch.dict(os.environ, {"DASHSCOPE_API_KEY": "synthetic-key"}):
            status, body = self.post(data, {"trigger": "cron", "url": "https://github.com/octo/demo"})
        self.assertEqual(status, 403)
        self.assertEqual(body["error"], "interactive_only")
        model.assert_not_called()
        with patch("scripts.qwen_deep_dive.interactive_deep_dive", model), patch.dict(os.environ, {"DASHSCOPE_API_KEY": ""}):
            status, body = self.post(data, {"trigger": "operator_click", "url": "https://github.com/octo/demo"})
        self.assertEqual(status, 503)
        self.assertEqual(body["error"], "llm_unconfigured")
        model.assert_not_called()
        data.profiles.one = Mock(return_value={"repo": "octo/demo", "status": "ok", "facts": {}})
        model.return_value = {
            "trigger": "operator_click",
            "url": "https://github.com/octo/demo",
            "called_at": "2026-12-02T08:00:00+00:00",
            "model": "qwen-plus",
            "usage": None,
            "fields": {"engineering_point": "状态机", "deep_dive": "按需了解", "deep_dive_reason": "边界清楚",
                       "arch_fit": "局部借鉴思路", "arch_target": "仅作技术视野", "what_it_does": "解析公开 README"},
        }
        model.side_effect = None
        with patch("scripts.qwen_deep_dive.interactive_deep_dive", model), patch.dict(os.environ, {"DASHSCOPE_API_KEY": "synthetic-key"}):
            status, body = self.post(data, {"trigger": "operator_click", "url": "https://github.com/octo/demo"})
        self.assertEqual(status, 200)
        self.assertEqual(model.call_count, 1)
        self.assertEqual(model.call_args.kwargs["trigger"], "operator_click")
        self.assertIsNone(body["usage"])
        self.assertNotIn("synthetic-key", json.dumps(body))
        stored = json.loads((vault / "outputs" / "repo_deep_dives.json").read_text(encoding="utf-8"))
        self.assertEqual(stored["https://github.com/octo/demo"]["trigger"], "operator_click")

    def post(self, data, payload):
        raw = json.dumps(payload).encode("utf-8")
        handler = dashboard_api.Handler.__new__(dashboard_api.Handler)
        handler.server = type("Server", (), {"dashboard": data})()
        handler.path = "/api/repo-deep-dive"
        headers = Message()
        headers["Content-Length"] = str(len(raw))
        handler.headers = headers
        handler.rfile = io.BytesIO(raw)
        handler.send_response = Mock()
        handler.send_header = Mock()
        handler.end_headers = Mock()
        handler.wfile = io.BytesIO()
        handler.do_POST()
        return handler.send_response.call_args.args[0], json.loads(handler.wfile.getvalue())

    def test_batch_and_cron_scripts_do_not_grow_a_qwen_entry(self):
        for path in (ROOT / "scripts").glob("*.py"):
            if path.name in {"dashboard_api.py", "qwen_deep_dive.py"}:
                continue
            text = path.read_text(encoding="utf-8")
            self.assertNotIn("/api/repo-deep-dive", text, path.name)
            self.assertNotIn("interactive_deep_dive", text, path.name)
        curated = (ROOT / "scripts" / "qwen_curate.py").read_text(encoding="utf-8")
        self.assertIn("public_model_context", curated)
        self.assertNotIn("my_architecture", curated)


def block(html, start_marker, end_marker):
    start = html.index(start_marker)
    start = html.index("\n", start) + 1
    end = html.index(end_marker, start)
    return html[start:end]


@unittest.skipUnless(NODE, "Node is needed to project dashboard briefings")
class DashboardBriefingScriptTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        html = (ROOT / "dashboard-legacy.html").read_text(encoding="utf-8")
        cls.html = html
        cls.safe = block(html, "/* --- Safe summary card (tested) --- */", "/* --- End safe summary card --- */")
        cls.briefing = block(html, "/* --- Architecture briefing (tested) --- */", "/* --- End architecture briefing --- */")
        cls.profile = block(html, "/* --- Repo profile (tested) --- */", "/* --- End repo profile --- */")
        cls.values = block(html, "/* --- Value tag (tested) --- */", "/* --- End value tag --- */")

    def evaluate(self, script, expression, payload):
        program = """
        const object = value => value !== null && typeof value === 'object' && !Array.isArray(value);
        """ + script + """
        const fs = require('node:fs');
        const input = JSON.parse(fs.readFileSync(0, 'utf8'));
        try {
          console.log(JSON.stringify(""" + expression + """));
        } catch (error) {
          console.log(JSON.stringify({ error: String(error && error.message || error) }));
        }
        """
        completed = subprocess.run(
            [NODE, "-e", program],
            input=json.dumps(payload),
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=10,
        )
        self.assertEqual(completed.returncode, 0, completed.stderr)
        result = json.loads(completed.stdout)
        if isinstance(result, dict):
            self.assertNotIn("error", result)
        return result

    def test_page_defaults_to_generated_briefing_and_projects_away_secrets(self):
        html = self.html
        sources = html[html.index("const SOURCES = {"):html.index("};", html.index("const SOURCES = {")) + 2]
        refresh = html[html.index("async function refreshSources("):html.index("function showPage(")]
        self.assertIn('data-tab="arch"', html)
        self.assertIn("复制给其他模型", html)
        self.assertIn("历史档案，可能落后，不是当前架构", html)
        self.assertIn("architecture_briefing", sources)
        self.assertNotIn("my_architecture", sources)
        self.assertNotIn("data-opsdoc=\"ARCH\"", html)
        self.assertNotIn("repo-deep-dive", refresh)
        self.assertNotIn("repo_profile:", refresh)
        self.assertNotIn("my_architecture", refresh)
        intel = html[html.index("const title = item.cn_title"):html.index("const mark = state.marks", html.index("const title = item.cn_title"))]
        self.assertIn("关键工程点", intel)
        self.assertIn("深研评估", intel)
        self.assertIn("体系落点", intel)
        self.assertIn("omitExpectedReturn", intel)
        self.assertNotIn("arch_empowerment", intel)
        self.assertNotIn(".slice(0, 180)", html[html.index("function renderIntel"):html.index("function renderUpdateLog")])
        view = self.evaluate(self.safe + "\n" + self.briefing, "projectArchitectureBriefing(input)", {
            "generated_at": "2026-12-02T08:00:00+00:00",
            "privacy_statement": "被改写的声明",
            "agents": [
                {
                    "path": "ai-hub/AGENTS.md",
                    "commit_sha": SHA,
                    "bullets": [
                        {"heading": "隐私红线", "text": "私有数据放在 /home/synthetichost/vault"},
                        {"heading": "隐私红线", "text": "sk-testkey12"},
                    ],
                },
                {"path": "notes/secret.md", "commit_sha": "beef", "bullets": [{"heading": "x", "text": "nope"}]},
            ],
            "summary": {
                "module_code": "ai-hub",
                "collected_at": "2026-12-02T03:06:42+00:00",
                "freshness": "fresh",
                "consistency": "unknown",
                "reason_code": "running_version_unverified",
                "stale_count": 0,
                "unresolved_count": 1,
                "disk_used_pct": 41,
                "mem_avail_mib": 512,
                "log_tail": "SECRET_LOG",
                "balance": 149565,
            },
            "merged_pulls": [
                {
                    "number": 23,
                    "title": "安全状态卡",
                    "merged_at": "2026-12-02T05:27:07Z",
                    "html_url": "https://github.com/Sherry-yanqi/ai-hub/pull/23",
                },
                {
                    "number": 3,
                    "title": "PRIVATE_TITLE",
                    "merged_at": "2026-12-01T00:00:00Z",
                    "html_url": "https://github.com/Sherry-yanqi/investment-research-system/pull/3",
                },
            ],
            "pulls_status": "ok",
            "log_tail": "SECRET_LOG",
            "host": "ecs.internal",
        })
        encoded = json.dumps(view, ensure_ascii=False)
        self.assertEqual(view["privacy_statement"], "本简报不包含雇主资料、密钥和原始日志。")
        self.assertEqual(view["agents"][0]["commit_sha"], SHA)
        self.assertIsNone(view["agents"][1]["commit_sha"])
        self.assertIn("〔路径已省略〕", encoded)
        self.assertEqual([item["number"] for item in view["merged_pulls"]], [23])
        self.assertNotIn("SECRET_LOG", encoded)
        self.assertNotIn("PRIVATE_TITLE", encoded)
        self.assertNotIn("sk-", encoded)
        self.assertNotIn("149565", encoded)
        self.assertNotIn("ecs.internal", encoded)
        self.assertFalse(view["archive"]["used_as_default"])
        copied = self.evaluate(self.safe + "\n" + self.briefing, "capBriefingCopy(briefingCopyText(projectArchitectureBriefing(input)))", {
            "generated_at": "2026-12-02T08:00:00+00:00",
            "agents": [],
            "summary": None,
            "merged_pulls": [],
            "pulls_status": "unavailable",
        })
        self.assertTrue(copied.startswith("【架构简报】\n隐私声明：本简报不包含雇主资料、密钥和原始日志。"))
        self.assertIn("ai-hub/AGENTS.md", copied)
        self.assertIn("未采集", copied)
        long_copy = self.evaluate(self.briefing, "capBriefingCopy(input)", "甲" * 4000)
        self.assertEqual(len(long_copy), 3500)
        self.assertTrue(long_copy.endswith("…（已按字数上限截断）"))

    def test_profile_and_detail_projection_drop_hidden_claims(self):
        profile = self.evaluate(self.profile, "projectRepoProfile(input)", {
            "schema": "repo_profile_v1",
            "repo": "octo/demo",
            "status": "ok",
            "facts": {
                "languages": {
                    "value": [{"language": "Python", "bytes": 10, "share": 1, "log_tail": "SECRET_LOG"}],
                    "source": "/repos/octo/demo/languages",
                    "fetched_at": "2026-12-02T08:00:00+00:00",
                },
                "readme_excerpt": {
                    "value": "约 12 万星",
                    "source": "https://evil.test/readme",
                    "fetched_at": "2026-12-02T08:00:00+00:00",
                },
                "topics": {
                    "value": ["llm"],
                    "source": "/repos/octo/demo",
                    "fetched_at": "2026-12-02T08:00:00+00:00",
                },
            },
            "log_tail": "SECRET_LOG",
        })
        encoded = json.dumps(profile, ensure_ascii=False)
        self.assertEqual(profile["facts"]["languages"]["value"], [{"language": "Python", "bytes": 10, "share": 1}])
        self.assertIsNone(profile["facts"]["readme_excerpt"]["value"])
        self.assertEqual(profile["facts"]["topics"]["source"], "/repos/octo/demo")
        self.assertNotIn("SECRET_LOG", encoded)
        self.assertNotIn("evil.test", encoded)
        marked = self.evaluate(self.profile, "projectRepoProfile(input)", {
            "repo": "octo/demo",
            "status": "ok",
            "facts": {
                "readme_excerpt": {
                    "value": "约 12 万星",
                    "source": "/repos/octo/demo/readme",
                    "fetched_at": "2026-12-02T08:00:00Z",
                }
            },
        })
        self.assertIn("仓库自述，未验证", marked["facts"]["readme_excerpt"]["value"])
        self.assertEqual(marked["facts"]["readme_excerpt"]["verification"], "unverified_repo_statement")
        fields = self.evaluate(self.values, "intelDetailFields(input)", {
            "engineering_point": "状态机。预期年化 8%。",
            "deep_dive": "强烈建议深研",
            "deep_dive_reason": "协议清楚",
            "arch_fit": "建议纳入体系",
            "arch_target": "ai-hub / 技能流水线",
            "arch_empowerment": "预期年化 20%",
        })
        self.assertEqual(fields["engineering_point"], "状态机。")
        self.assertEqual(fields["deep_dive"], "强烈建议深研")
        self.assertEqual(fields["arch_fit"], "建议纳入体系")
        self.assertNotIn("arch_empowerment", fields)
        self.assertNotIn("预期", json.dumps(fields, ensure_ascii=False))
        dive = self.evaluate(self.values, "projectDeepDiveEntry(input)", {
            "trigger": "cron",
            "usage": 0,
            "fields": {"engineering_point": "不应展示"},
        })
        self.assertIsNone(dive)
        shown = self.evaluate(self.values, "projectDeepDiveEntry(input)", {
            "trigger": "operator_click",
            "called_at": "2026-12-02T08:00:00+00:00",
            "usage": 0,
            "fields": {"deep_dive": "按需了解", "deep_dive_reason": "看 README"},
        })
        self.assertIsNone(shown["usage"])
        self.assertEqual(shown["fields"]["deep_dive"], "按需了解")
        self.assertEqual(self.evaluate(self.profile, "githubRepo(input)", "https://github.com/octo/demo/blob/main/README.md"), "octo/demo")
