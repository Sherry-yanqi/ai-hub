import sys
import unittest
from pathlib import Path
from datetime import datetime, timedelta

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_cockpit_v2 import make_dash, write_json, NOW, CN_TZ, iso_cn, SECTOR_CARD_SEED
import cockpit_v2


class TestSectorFrameworkV2(unittest.TestCase):
    def setUp(self):
        self.dash = make_dash(self)

    # ── helpers ──────────────────────────────────────────────
    def _build_with_cards(self, cards, drafts=None, quant=None, framework=None):
        root = Path(self.dash.root)
        outputs = root / "outputs"
        outputs.mkdir(parents=True, exist_ok=True)
        config = root / "config"
        config.mkdir(parents=True, exist_ok=True)
        write_json(outputs / "sector_cards.json", {"updated_at": NOW.isoformat(), "sectors": cards})
        if quant is not None:
            write_json(outputs / "quant_signals.json", quant)
        if framework is not None:
            write_json(config / "sector_framework_evidence.json", framework)
        d = drafts if drafts is not None else []
        result = cockpit_v2._sectors_block(self.dash, NOW, d)
        return {"sectors": result}

    # ── 1. coverage 三态与计数 ───────────────────────────────
    def test_coverage_three_states_and_counts(self):
        today = NOW.astimezone(CN_TZ).date()
        d_recent = (today - timedelta(days=3)).isoformat()
        d_old = (today - timedelta(days=20)).isoformat()
        cards = [
            {"id": "gold", "name": "黄金", "last_report_date": d_recent, "evidence_chain": [{"date": d_recent}]},
            {"id": "brokerages", "name": "券商", "last_report_date": d_old, "evidence_chain": [{"date": d_old}]},
            {"id": "robotics", "name": "机器人", "last_report_date": None, "evidence_chain": []},
        ]
        result = self._build_with_cards(cards)
        sec = result["sectors"]
        cov_map = {i["id"]: i["coverage"] for i in sec["items"]}
        self.assertEqual(cov_map["gold"]["state"], "complete")
        self.assertEqual(cov_map["gold"]["label"], "齐全")
        self.assertEqual(cov_map["gold"]["age_days"], 3)
        self.assertEqual(cov_map["gold"]["evidence_count"], 1)
        self.assertEqual(cov_map["brokerages"]["state"], "stale")
        self.assertEqual(cov_map["brokerages"]["label"], "过期")
        self.assertEqual(cov_map["brokerages"]["age_days"], 20)
        self.assertEqual(cov_map["robotics"]["state"], "empty")
        self.assertEqual(cov_map["robotics"]["label"], "空窗")
        self.assertIsNone(cov_map["robotics"]["age_days"])
        self.assertEqual(cov_map["robotics"]["evidence_count"], 0)
        cc = sec["coverage_counts"]
        self.assertEqual(cc["complete"], 1)
        self.assertEqual(cc["stale"], 1)
        self.assertEqual(cc["empty"], 1)

    # ── 2. 空窗判定两条样例 + 不误标 ────────────────────────
    def test_empty_window_sample_silver_economy_only(self):
        text = (
            "第二批补缺（窗口 2026-11-04 至 2026-12-04，合格线 8/10）："
            "半导体 2 条新报告，机器人 1 条新报告，券商 2 条新报告，共 5 条；"
            "银发经济窗口内无达标新报告，如实报空窗。"
        )
        self.assertTrue(cockpit_v2._empty_window_for_sector(text, "silver-economy"))
        self.assertFalse(cockpit_v2._empty_window_for_sector(text, "semiconductors"))
        self.assertFalse(cockpit_v2._empty_window_for_sector(text, "robotics"))
        self.assertFalse(cockpit_v2._empty_window_for_sector(text, "brokerages"))

    def test_empty_window_sample_two_sectors(self):
        text = "低空经济与创业板50补缺（窗口 2026-12-04）：两个板块均为空窗，如实报空，不凑数。"
        self.assertTrue(cockpit_v2._empty_window_for_sector(text, "low-altitude"))
        self.assertTrue(cockpit_v2._empty_window_for_sector(text, "chinext-50"))
        self.assertFalse(cockpit_v2._empty_window_for_sector(text, "gold"))

    def test_empty_window_no_false_positive_other_sector(self):
        text = "黄金空窗，其余正常。"
        self.assertTrue(cockpit_v2._empty_window_for_sector(text, "gold"))
        self.assertFalse(cockpit_v2._empty_window_for_sector(text, "brokerages"))

    # ── 3. data_gaps 四种 ───────────────────────────────────
    def test_data_gaps_four_kinds(self):
        cards = [{"id": "gold", "name": "黄金", "quant": {"ma10_above": None, "momentum_rank": None, "valuation_pct": None}}]
        result = self._build_with_cards(cards, quant={"signals": []})
        gaps = result["sectors"]["items"][0]["data_gaps"]
        self.assertIn("MA10 缺数据", gaps)
        self.assertIn("动量名次缺数据", gaps)
        self.assertIn("估值分位缺数据", gaps)
        self.assertIn("量化信号缺数据", gaps)

    # ── 4. quant_signal 匹配 ────────────────────────────────
    def test_quant_signal_match(self):
        cards = [{"id": "brokerages", "name": "券商", "quant": {"ma10_above": False, "momentum_rank": 49, "valuation_pct": 2.9}}]
        qs = {"signals": [{"asset": "券商399975", "ma10_trend": "MA10空头 (-6.6%)", "valuation_percentile": 3.5, "action_hint": "回避"}]}
        result = self._build_with_cards(cards, quant=qs)
        item = result["sectors"]["items"][0]
        self.assertIsNotNone(item["quant_signal"])
        self.assertEqual(item["quant_signal"]["asset"], "券商399975")
        self.assertNotIn("量化信号缺数据", item["data_gaps"])
        self.assertNotIn("估值分位缺数据", item["data_gaps"])

    # ── 5. evidence 排序 / 截断 / https 过滤 ─────────────────
    def test_evidence_sort_truncate_https(self):
        chain = [
            {"date": "2026-01-01", "source": "A", "title": "old", "url": "http://bad.com", "delta_note": "n1"},
            {"date": "2026-10-05", "source": "B", "title": "new", "url": "https://good.com/x", "delta_note": "n2"},
            {"date": "2026-06-01", "source": "C", "title": "mid", "url": "ftp://nope", "delta_note": "n3"},
            "not_a_dict",
            {"date": "2026-03-01", "source": "D", "title": "t4", "url": "https://ok.com", "delta_note": "n4"},
            {"date": "2026-04-01", "source": "E", "title": "t5", "url": None, "delta_note": "n5"},
            {"date": "2026-05-01", "source": "F", "title": "t6", "url": "https://six.com", "delta_note": "n6"},
        ]
        cards = [{"id": "gold", "name": "黄金", "evidence_chain": chain}]
        result = self._build_with_cards(cards)
        ev = result["sectors"]["items"][0]["evidence"]
        self.assertEqual(len(ev), 5)
        dates = [e["date"] for e in ev]
        self.assertEqual(dates, sorted(dates, reverse=True))
        self.assertIsNone([e for e in ev if e["date"] == "2026-06-01"][0]["url"])
        self.assertIsNone([e for e in ev if e["date"] == "2026-04-01"][0]["url"])
        self.assertEqual(ev[-1]["date"], "2026-03-01")
        self.assertTrue(all(e["url"] is None or e["url"].startswith("https://") for e in ev))
        self.assertEqual(result["sectors"]["items"][0]["coverage"]["evidence_count"], 7)

    # ── 6. framework 读取与文件缺失 ──────────────────────────
    def test_framework_loaded(self):
        fw = {
            "schema": "sector_framework_evidence_v1",
            "as_of_month": "2026-10",
            "verdict": "not_proven",
            "verdict_label": "不能证明有效",
            "positioning": "配置/等待/回避是规则信号，不是投资建议。",
            "conclusion": ["不能证明有效。"],
            "evidence_strength": {"full": {"label": "不支持", "reason": "r1"}, "mom_only": {"label": "弱", "reason": "r2"}},
            "sectors": {
                "brokerages": {
                    "name": "券商", "signal": "回避", "rule": "full", "as_of_month": "2026-10",
                    "inputs": {"ma10_above": False}, "falsify": "xxx",
                }
            },
        }
        cards = [{"id": "brokerages", "name": "券商", "quant": {"ma10_above": True, "momentum_rank": 1, "valuation_pct": 50}}]
        result = self._build_with_cards(cards, framework=fw)
        sec = result["sectors"]
        item = sec["items"][0]
        self.assertIsNotNone(item["framework"])
        self.assertEqual(item["framework"]["signal"], "回避")
        self.assertEqual(item["framework"]["evidence_strength"]["label"], "不支持")
        self.assertIsNotNone(sec["framework_meta"])
        self.assertEqual(sec["framework_meta"]["verdict"], "not_proven")

    def test_framework_missing_file(self):
        cards = [{"id": "gold", "name": "黄金", "quant": {"ma10_above": True, "momentum_rank": 1, "valuation_pct": 50}}]
        result = self._build_with_cards(cards)
        self.assertIsNone(result["sectors"]["items"][0]["framework"])
        self.assertIsNone(result["sectors"]["framework_meta"])

    def test_framework_bad_schema(self):
        fw = {"schema": "wrong"}
        cards = [{"id": "gold", "name": "黄金", "quant": {"ma10_above": True, "momentum_rank": 1, "valuation_pct": 50}}]
        result = self._build_with_cards(cards, framework=fw)
        self.assertIsNone(result["sectors"]["items"][0]["framework"])
        self.assertIsNone(result["sectors"]["framework_meta"])

    # ── 7. 标签不再含「已消化入库」 ─────────────────────────
    def test_no_digested_old_label(self):
        cards = [{"id": "gold", "name": "黄金", "quant": {"ma10_above": True, "momentum_rank": 1, "valuation_pct": 50}}]
        drafts = [{
            "task_id": "t1",
            "result_text": "黄金不错",
            "headline": "h",
            "submitted_at": NOW,
            "inbox_folder": "done",
        }]
        result = self._build_with_cards(cards, drafts=drafts)
        item = result["sectors"]["items"][0]
        self.assertEqual(item["report_state"], "digested")
        self.assertEqual(item["report_state_label"], "交卷已处理")
        self.assertNotEqual(item["report_state_label"], "已消化入库")
        for i in result["sectors"]["items"]:
            self.assertNotEqual(i.get("report_state_label"), "已消化入库")

    def test_industry_top_level_fields(self):
        cards = [{
            "id": "gold",
            "name": "黄金",
            "quant": {"ma10_above": True, "momentum_rank": 1, "valuation_pct": 50},
            "current_thesis": "顶层论点",
            "core_drivers": ["驱动A", "", "驱动B", 123],
            "marginal_change": "顶层边际",
            "invalidation_redline": "顶层红线",
            "industry": {
                "current_thesis": "子层论点",
                "core_drivers": ["子层驱动"],
                "marginal_change": "子层边际",
                "invalidation_redline": "子层红线",
            },
        }]
        result = self._build_with_cards(cards)
        ind = result["sectors"]["items"][0]["industry"]
        self.assertEqual(ind["current_thesis"], "顶层论点")
        self.assertEqual(ind["core_drivers"], ["驱动A", "驱动B"])
        self.assertEqual(ind["marginal_change"], "顶层边际")
        self.assertEqual(ind["invalidation_redline"], "顶层红线")

    def test_industry_fallback_to_sub_dict(self):
        cards = [{
            "id": "gold",
            "name": "黄金",
            "quant": {"ma10_above": True, "momentum_rank": 1, "valuation_pct": 50},
            "industry": {
                "current_thesis": "子层论点",
                "core_drivers": ["子层驱动"],
                "marginal_change": "子层边际",
                "invalidation_redline": "子层红线",
            },
        }]
        result = self._build_with_cards(cards)
        ind = result["sectors"]["items"][0]["industry"]
        self.assertEqual(ind["current_thesis"], "子层论点")
        self.assertEqual(ind["core_drivers"], ["子层驱动"])


if __name__ == "__main__":
    unittest.main()
