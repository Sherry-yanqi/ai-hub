from datetime import datetime, timezone, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from ops.scripts import update_sector_quant as uq


class UpdateSectorQuantTests(unittest.TestCase):
    def test_compute_metrics_normal_and_short_history(self):
        closes_13 = [1.0, 1.05, 1.1, 1.15, 1.2, 1.25, 1.3, 1.35, 1.4, 1.45, 1.5, 1.55, 1.6]
        m = uq.compute_metrics(closes_13)
        self.assertTrue(m["ma10_above"])
        self.assertAlmostEqual(m["momentum_12m"], 0.6)

        short = uq.compute_metrics([1.0, 1.1, 1.2])
        self.assertIsNone(short["ma10_above"])
        self.assertIsNone(short["momentum_12m"])

    def test_apply_quant_updates_ranks_and_preserves_other_fields(self):
        cards = {
            "updated_at": "2026-12-01T00:00:00+08:00",
            "sectors": [
                {"id": "gold", "quant": {"valuation_pct": None}, "core_drivers": ["央行购金"]},
                {"id": "nasdaq-100", "quant": {"valuation_pct": 72}, "core_drivers": []},
                {"id": "low-altitude", "quant": {"valuation_pct": None}, "core_drivers": []},
            ],
        }
        metrics = {
            "gold": {"ma10_above": True, "momentum_12m": 0.25},
            "nasdaq-100": {"ma10_above": False, "momentum_12m": 0.40},
            "low-altitude": {"ma10_above": True, "momentum_12m": None},
        }
        now = datetime(2026, 12, 1, 20, 30, tzinfo=timezone(timedelta(hours=8)))
        count = uq.apply_quant_updates(cards, metrics, now)

        self.assertEqual(count, 3)
        by_id = {s["id"]: s for s in cards["sectors"]}
        self.assertEqual(by_id["nasdaq-100"]["quant"]["momentum_rank"], 1)
        self.assertEqual(by_id["nasdaq-100"]["quant"]["valuation_pct"], 72)
        self.assertEqual(by_id["gold"]["quant"]["momentum_rank"], 2)
        self.assertEqual(by_id["gold"]["core_drivers"], ["央行购金"])
        self.assertIsNone(by_id["low-altitude"]["quant"]["momentum_rank"])

    def test_all_failed_fetch_fails_closed(self):
        with TemporaryDirectory() as tmp:
            data_path = Path(tmp) / "sector_cards.json"
            with patch.object(uq, "fetch_monthly_closes", side_effect=OSError("network down")):
                code = uq.main(["--data-path", str(data_path)])
            self.assertEqual(code, 1)
            self.assertFalse(data_path.exists())


if __name__ == "__main__":
    unittest.main()
