"""Run the browser registry parser with Node when a JavaScript runtime is available."""

import json
from pathlib import Path
import shutil
import subprocess
import unittest


ROOT = Path(__file__).resolve().parents[1]
NODE = shutil.which("node")


@unittest.skipUnless(NODE, "Node is needed to run the browser's JavaScript parser")
class DashboardModuleTests(unittest.TestCase):
    def parse(self, payload):
        return self.evaluate("parseModules(input)", payload)

    def evaluate(self, expression, payload=None):
        dashboard = (ROOT / "dashboard.html").read_text(encoding="utf-8")
        start = dashboard.index("const object =")
        end = dashboard.index("function selectItems(", start)
        parser = dashboard[start:end] + """
        const fs = require('node:fs');
        const input = JSON.parse(fs.readFileSync(0, 'utf8'));
        try {
          console.log(JSON.stringify(""" + expression + """));
        } catch (error) {
          console.log(JSON.stringify({error: error.message}));
        }
        """
        result = subprocess.run(
            [NODE, "-e", parser], input=json.dumps(payload), capture_output=True,
            text=True, encoding="utf-8", check=True, timeout=10,
        )
        return json.loads(result.stdout)

    def test_shipped_registry_has_valid_businesses_and_templates(self):
        path = ROOT / "config/dashboard_modules.json"
        result = self.parse(json.loads(path.read_text(encoding="utf-8")))
        self.assertEqual(result["rejected"], [])
        self.assertEqual([item["id"] for item in result["modules"]], [
            "quant", "sector-cards", "media", "native-template", "external-template",
        ])
        self.assertEqual(sum(item["template"] for item in result["modules"]), 2)

    def test_invalid_entries_do_not_hide_valid_siblings(self):
        base = {
            "id": "good", "name": "Example", "category": "Demo", "icon": "◇",
            "summary": "Synthetic example", "status": "active",
            "entry_type": "native_data", "source": "outputs/sample.json",
            "metrics": [{"label": "Count", "path": "metrics.pending", "format": "number"}],
        }
        result = self.parse([
            None,
            {**base, "id": "escape", "source": "outputs/../../secret.json"},
            base,
            {**base, "id": "unsafe-url", "entry_type": "iframe", "source": "javascript:alert(1)"},
            {**base, "id": "unsafe-metric", "metrics": [{"label": "Bad", "path": "__proto__.x"}]},
            {**base, "name": "Duplicate"},
            {**base, "id": "embed", "entry_type": "iframe", "source": "https://example.com/"},
        ])
        self.assertEqual(result["rejected"], [1, 2, 4, 5, 6])
        self.assertEqual([item["id"] for item in result["modules"]], ["good", "embed"])

    def test_corrupt_registry_shape_has_a_clear_error(self):
        self.assertEqual(self.parse({"items": []}), {"error": "注册表必须是数组"})

    def test_https_only_and_native_paths_are_restricted(self):
        self.assertEqual(self.evaluate("input.map(safeRemote)", [
            "https://example.com/path", "http://example.com", "javascript:alert(1)",
            "//example.com", "https://user:pass@example.com"
        ]), ["https://example.com/path", "", "", "", ""])
        self.assertEqual(self.evaluate("input.map(nativePath)", [
            "archives/safe/result.json", "outputs/../secret.json", "/outputs/result.json",
            "outputs/%2e%2e/private.json", "context/result.json"
        ]), [True, False, False, False, False])

    def test_metric_path_rejects_pollution_and_preserves_real_zero(self):
        result = self.evaluate("""
          (() => {
            const metrics = Object.create({inherited:91});
            metrics.zero = 0;
            metrics.blank = null;
            return [
              metricValue({metrics},{path:'metrics.zero',format:'number'}),
              metricValue({metrics},{path:'metrics.blank',format:'number'}),
              metricValue({metrics},{path:'metrics.missing'}),
              metricValue({metrics},{path:'metrics.inherited'}),
              metricValue(JSON.parse('{"__proto__":{"nested":2}}'),{path:'__proto__.nested'}),
              metricValue({constructor:{field:3}},{path:'constructor.field'}),
              metricValue({prototype:{field:4}},{path:'prototype.field'})
            ];
          })()
        """)
        self.assertEqual(result, ["0", "—", "—", "—", "—", "—", "—"])
