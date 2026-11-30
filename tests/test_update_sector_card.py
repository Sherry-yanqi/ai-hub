import importlib.util
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from scripts import qwen_curate

ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location("update_sector_card", ROOT / "ops/scripts/update_sector_card.py")
sector = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(sector)

UPDATE = {
    "action": "update", "sector_id": "robotics", "kind": "change",
    "marginal_change": "行业公开订单增长。", "delta_note": "报告补充了订单同比增速。",
}
REPORT = {
    "text": "公开摘要：订单同比增长，数据来自公开报告。",
    "title": "机器人行业合成研报", "date": "2026-11-29", "source": "公开来源样例",
    "url": "https://example.com/reports/robotics?edition=1", "score": 88,
}


class SectorUpdateTests(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.data_path = root / "outputs/sector_cards.json"
        self.report_path = root / "report.json"
        self.report_path.write_text(json.dumps(REPORT), encoding="utf-8")
        self.data_path.parent.mkdir()
        self.data_path.write_bytes(sector.SEED.read_bytes())
        self.original = self.data_path.read_bytes()
        self.enterContext(patch.dict(os.environ, {"DASHSCOPE_API_KEY": "synthetic-qwen-test"}, clear=True))
        self.model = self.enterContext(patch.object(qwen_curate, "call_llm_json", return_value=UPDATE))
        self.args = ["--data", str(self.data_path), "--report-file", str(self.report_path)]

    def test_seed_contains_six_core_five_satellite_and_no_fabricated_quant(self):
        data = sector.read_cards(self.data_path)
        tiers = [item["tier"] for item in data["sectors"]]
        self.assertEqual((tiers.count("core"), tiers.count("satellite")), (6, 5))
        self.assertEqual(data["watchlist"], [])
        self.assertTrue(all(item["status"] == "active" for item in data["sectors"]))
        self.assertTrue(all(item["quant"] == {
            "ma10_above": None, "momentum_rank": None, "valuation_pct": None,
        } for item in data["sectors"]))
        self.assertTrue(all(item["evidence_chain"] == [] for item in data["sectors"]))

    def test_skip_leaves_data_and_directory_unchanged(self):
        self.model.return_value = {"action": "skip"}
        self.assertEqual(sector.main(self.args), 0)
        self.assertEqual(self.data_path.read_bytes(), self.original)
        self.assertEqual(list(self.data_path.parent.iterdir()), [self.data_path])
        self.model.assert_called_once()

    def test_update_applies_only_to_target_sector_and_uses_original_metadata(self):
        self.assertEqual(sector.main(self.args), 0)
        before = json.loads(self.original)
        after = sector.read_cards(self.data_path)
        self.assertIsNotNone(after["updated_at"])
        for old, new in zip(before["sectors"], after["sectors"]):
            if old["id"] != "robotics":
                self.assertEqual(old, new)
                continue
            expected = {field: REPORT[field] for field in ("date", "source", "score", "title", "url")}
            expected["delta_note"] = UPDATE["delta_note"]
            self.assertEqual(new, {
                **old, "marginal_change": UPDATE["marginal_change"],
                "last_report_date": REPORT["date"], "evidence_chain": [expected],
            })
        self.assertEqual(self.model.call_args.args[3], "qwen-plus")

    def test_url_dedup_does_not_make_a_second_model_call(self):
        self.assertEqual(sector.main(self.args), 0)
        first = self.data_path.read_bytes()
        variant = {**REPORT, "url": "https://EXAMPLE.COM:443/reports/robotics?edition=1#methods"}
        self.report_path.write_text(json.dumps(variant), encoding="utf-8")
        self.assertEqual(sector.main(self.args), 0)
        self.assertEqual(self.data_path.read_bytes(), first)
        self.model.assert_called_once()

    def test_dry_run_has_no_network_or_writes_even_without_existing_data(self):
        self.data_path.unlink()
        with patch.object(sector, "request_decision") as request, patch.object(sector, "write_lock") as lock, patch.object(sector, "save_cards") as save:
            self.assertEqual(sector.main([*self.args, "--dry-run"]), 0)
            self.assertEqual(sector.main(["--data", str(self.data_path), "--init", "--dry-run"]), 0)
        request.assert_not_called()
        lock.assert_not_called()
        save.assert_not_called()
        self.assertEqual(list(self.data_path.parent.iterdir()), [])
        self.model.assert_not_called()

    def test_default_output_falls_back_to_repo_and_honors_vault_override(self):
        repo = self.data_path.parent.parent / "repo"
        vault = self.data_path.parent.parent / "vault"
        with patch.object(sector, "ROOT", repo):
            self.assertEqual(sector.main(["--init"]), 0)
            self.assertTrue((repo / sector.DATA_SOURCE).is_file())
            with patch.dict(os.environ, {"SECTOR_VAULT_DIR": str(vault)}):
                self.assertEqual(sector.main(["--init"]), 0)
            self.assertTrue((vault / sector.DATA_SOURCE).is_file())
        self.model.assert_not_called()

    def test_model_call_uses_radar_endpoint_configuration(self):
        with patch.dict(os.environ, {"DASHSCOPE_BASE_URL": "https://example.test/compatible/v1"}):
            self.assertEqual(sector.main(self.args), 0)
        self.assertEqual(self.model.call_args.args[2:4], ("https://example.test/compatible/v1", "qwen-plus"))

    def test_atomic_staging_uses_target_directory(self):
        with patch.object(sector, "NamedTemporaryFile", wraps=sector.NamedTemporaryFile) as temporary:
            self.assertEqual(sector.main(self.args), 0)
        self.assertEqual(temporary.call_args.kwargs["dir"], self.data_path.parent)
        self.assertEqual(list(self.data_path.parent.glob(".sector-cards-*")), [])

    def test_missing_key_skips_safely(self):
        with patch.dict(os.environ, {}, clear=True):
            self.assertEqual(sector.main(self.args), 0)
        self.assertEqual(self.data_path.read_bytes(), self.original)
        self.model.assert_not_called()

    def test_text_input_records_risk_and_preserves_unknown_score(self):
        self.model.return_value = {**UPDATE, "kind": "risk"}
        self.assertEqual(sector.main([
            "--data", str(self.data_path), "--text", REPORT["text"],
            "--title", REPORT["title"], "--source", REPORT["source"],
            "--date", REPORT["date"], "--url", REPORT["url"],
        ]), 0)
        cards = sector.read_cards(self.data_path)
        self.assertEqual(cards["summary"]["warning_count"], 1)
        robotics = next(item for item in cards["sectors"] if item["id"] == "robotics")
        self.assertTrue(robotics["marginal_change"].startswith("风险："))
        self.assertIsNone(robotics["evidence_chain"][0]["score"])

    def test_init_does_not_overwrite_existing_data(self):
        self.assertEqual(sector.main(self.args), 0)
        updated = self.data_path.read_bytes()
        self.assertEqual(sector.main(["--init", "--data", str(self.data_path)]), 0)
        self.assertEqual(self.data_path.read_bytes(), updated)
