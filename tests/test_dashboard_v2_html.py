"""新版驾驶舱 dashboard.html 静态断言：4 页签、数据源、零外部依赖、零假勾选、零敏感信息。"""

import ipaddress
import re
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
HTML = (ROOT / "dashboard.html").read_text(encoding="utf-8")
NODE = shutil.which("node")


class DashboardV2HtmlTests(unittest.TestCase):
    def test_five_tabs_and_status_bar(self):
        for tab in ("decision", "tasks", "architecture", "ops", "panorama"):
            self.assertIn(f'data-tab="{tab}"', HTML)
            self.assertIn(f'id="tab-{tab}"', HTML)
        for label in ("业务决策", "任务与进展", "系统架构", "服务器与运维", "全景规划"):
            self.assertIn(label, HTML)
        for element_id in ("health-light", "last-refresh", "review-backlog", "refresh-btn"):
            self.assertIn(f'id="{element_id}"', HTML)
        self.assertIn("自动轮询本地实时接口", HTML)

    def test_reads_cockpit_sources(self):
        self.assertIn("const SECTIONS = ['overview','decision','tasks','architecture','ops','panorama']", HTML)
        self.assertIn("./api/dashboard?source=", HTML)
        self.assertIn("cockpit:", HTML)
        self.assertIn('data-tab="panorama"', HTML)
        self.assertIn('id="tab-panorama"', HTML)
        self.assertIn("renderPanorama", HTML)

    def test_panorama_render_does_not_use_innerhtml(self):
        def func_body(name):
            start = HTML.find("function " + name + "(")
            self.assertNotEqual(start, -1)
            brace = HTML.find("{", start)
            self.assertNotEqual(brace, -1)
            depth = 0
            for idx in range(brace, len(HTML)):
                if HTML[idx] == "{":
                    depth += 1
                elif HTML[idx] == "}":
                    depth -= 1
                    if depth == 0:
                        return HTML[brace:idx + 1]
            self.fail("missing closing brace for " + name)

        self.assertNotIn("innerHTML", func_body("renderPanorama"))
        self.assertNotIn("innerHTML", func_body("renderInline"))

    def test_trend_radar_rendered_in_decision_tab(self):
        self.assertIn("trend_radar", HTML)
        self.assertIn("热榜雷达", HTML)
        self.assertIn("connected", HTML)

    def test_no_fake_completion_or_stale_roadmap(self):
        self.assertNotIn("localStorage", HTML)
        self.assertNotIn("sessionStorage", HTML)
        self.assertNotIn("roadmap_tasks.json", HTML)
        self.assertNotIn("标记完成", HTML)

    def test_no_external_dependencies(self):
        self.assertNotRegex(HTML, r"<script[^>]+src=")
        self.assertNotRegex(HTML, r"<link[^>]+href=")
        self.assertNotIn("@import", HTML)
        self.assertNotIn("http://", HTML)
        external = [u for u in re.findall(r"https://[^\s'\"<>)]+", HTML)]
        self.assertEqual(external, [])

    def test_no_secrets_or_public_ips(self):
        for match in re.findall(r"\b\d{1,3}(?:\.\d{1,3}){3}\b", HTML):
            try:
                ip = ipaddress.ip_address(match)
            except ValueError:
                continue
            self.assertFalse(ip.is_global, match)
        self.assertNotRegex(HTML, r"Bearer\s+[A-Za-z0-9]")
        self.assertNotRegex(HTML, r"(sk-[A-Za-z0-9]{16,}|gh[pousr]_[A-Za-z0-9]{20,}|-----BEGIN)")

    def test_no_raw_innerhtml_from_api(self):
        # 渲染全部走 DOM/textContent，不把接口字符串拼进 innerHTML
        self.assertNotRegex(HTML, r"\.innerHTML\s*=\s*[^'\"`\s]")

    def test_tabs_bar_is_sticky(self):
        # 顶部状态栏与四页签合并进同一吸顶容器，滚动时固定在视口顶部且不透字
        self.assertRegex(HTML, r"\.sticky-chrome\s*\{[^}]*position:\s*sticky")
        self.assertRegex(HTML, r"\.sticky-chrome\s*\{[^}]*top:\s*0")
        self.assertRegex(HTML, r"\.sticky-chrome\s*\{[^}]*z-index:\s*[1-9]\d*")
        self.assertRegex(HTML, r"\.sticky-chrome\s*\{[^}]*background:\s*#[0-9a-fA-F]{3,8}")
        self.assertRegex(HTML, r"\.sticky-chrome\s*\{[^}]*box-shadow:")
        self.assertIn('class="sticky-chrome"', HTML)
        self.assertRegex(
            HTML,
            r'<div class="sticky-chrome">[\s\S]*class="topbar"[\s\S]*class="tabs"[\s\S]*</div>',
        )
        # 祖先 html/body 不得 overflow:hidden，否则 position:sticky 会失效
        self.assertNotRegex(HTML, r"html\s*\{[^}]*overflow:\s*hidden")
        self.assertNotRegex(HTML, r"body\s*\{[^}]*overflow:\s*hidden")
        # 顶部状态栏不再单独 sticky，避免与页签栏在换行后重叠
        topbar = re.search(r"\.topbar\s*\{([^}]*)\}", HTML)
        self.assertIsNotNone(topbar)
        self.assertNotIn("position:sticky", topbar.group(1))

    def test_legacy_fallback_link(self):
        self.assertIn("./dashboard-legacy.html", HTML)
        self.assertTrue((ROOT / "dashboard-legacy.html").is_file())

    def test_architecture_tab_links_to_ops_map(self):
        self.assertIn('id="ops-map-link"', HTML)
        self.assertIn('href="./docs/ops-map.md"', HTML)
        self.assertIn("系统操作地图", HTML)
        self.assertTrue((ROOT / "docs" / "ops-map.md").is_file())

    def test_overseas_full_summary_and_unmatched_rendering(self):
            html_src = HTML
            self.assertIn("it.summary", html_src)
            self.assertIn("未匹配链接", html_src)
            self.assertIn("unmatched_sources", html_src)
            self.assertNotIn("ul.appendChild(el('li',{text:it.title || it.text || '--'}));", html_src)

    @unittest.skipUnless(NODE, "Node is needed to syntax-check the inline script")
    def test_inline_script_syntax(self):
        scripts = re.findall(r"<script[^>]*>(.*?)</script>", HTML, re.S)
        self.assertEqual(len(scripts), 1)
        with tempfile.NamedTemporaryFile("w", suffix=".js", delete=False, encoding="utf-8") as handle:
            handle.write(scripts[0])
            path = handle.name
        try:
            result = subprocess.run([NODE, "--check", path], capture_output=True, text=True, timeout=20)
        finally:
            Path(path).unlink()
        self.assertEqual(result.returncode, 0, result.stderr)


if __name__ == "__main__":
    unittest.main()
