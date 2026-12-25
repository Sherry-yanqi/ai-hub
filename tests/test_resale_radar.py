from datetime import datetime, timedelta
from io import StringIO
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from scripts import resale_radar as radar


NOW = datetime(2026, 12, 14, 22, tzinfo=radar.CST)


class ResaleRadarTests(unittest.TestCase):
    def test_low_memory_blocks_browser_before_playwright_import(self):
        with (
            patch.object(Path, "read_text", autospec=True, return_value="MemTotal: 1887437 kB\n") as read,
            patch.dict("sys.modules", {"playwright.sync_api": None}),
            self.assertRaisesRegex(RuntimeError, "4 GiB.*浏览器"),
        ):
            radar.scan_browser("mercari", NOW, None, Path("."))
        self.assertEqual(read.call_args.args[0], Path("/proc/meminfo"))

    def test_browser_cli_explains_low_memory_refusal(self):
        with (
            tempfile.TemporaryDirectory() as tmp,
            patch.object(Path, "read_text", return_value="MemTotal: 1887437 kB\n"),
            patch("sys.stderr", new_callable=StringIO) as stderr,
            self.assertRaises(SystemExit) as failure,
        ):
            radar.main(["--vault", tmp, "mercari"])
        self.assertEqual(failure.exception.code, 1)
        self.assertIn("低于 4 GiB", stderr.getvalue())

    def test_smzdm_strict_rate_and_direct_link(self):
        deal = {
            "article_channel_id": "2", "article_title": "游戏主机", "article_price": "1999元",
            "article_worthy": "5", "article_unworthy": "1", "article_comment": "2",
            "publish_date_lt": int(NOW.timestamp()), "article_url": "https://www.smzdm.com/p/1/",
        }
        threshold = dict(deal, article_worthy="4")
        rows = list(radar.smzdm_rows({"error_code": 0, "data": {"rows": [deal, threshold]}}, NOW))
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["worth_percent"], 83.33)
        parser = radar.BuyLink()
        parser.feed('<a class="detail-buy-steps__buy-btn" href="https://go.smzdm.com/direct?tracking=1">')
        self.assertEqual(parser.link, "https://go.smzdm.com/direct")

    def test_goofish_filters_old_and_merchant_results_and_excludes_nickname(self):
        def listing(stamp, item_id, tags):
            main = {
                "exContent": {
                    "title": "Mac mini M4", "price": [{"text": "¥"}, {"text": "3500"}],
                    "itemId": item_id, "userNickName": "do not export",
                    "fishTags": {"r1": {"tagList": [{"data": {"content": tag}} for tag in tags]}},
                },
                "clickParam": {"args": {"publishTime": int(stamp.timestamp() * 1000)}},
            }
            return {"data": {"item": {"main": main}}}

        payload = {"ret": ["SUCCESS::调用成功"], "data": {"resultList": [
            listing(NOW, "123", ["个人闲置", "信用优秀"]),
            listing(NOW - timedelta(hours=25), "456", ["个人闲置"]),
            listing(NOW, "789", ["商家"]),
        ]}}
        rows = radar.goofish_rows(payload, NOW)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["price_cny"], "3500")
        self.assertEqual(rows[0]["seller_signals"], ["个人闲置", "信用优秀"])
        self.assertNotIn("do not export", str(rows))
        self.assertEqual(rows[0]["url"], "https://www.goofish.com/item?id=123")

    def test_goofish_risk_latches_and_later_run_does_not_collect(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp)

            def blocked(platform, now, check, directory):
                check("Mac mini M4", lambda: radar.goofish_rows(
                    {"ret": ["FAIL_SYS_USER_VALIDATE"], "data": {"resultList": []}}, now))
                return {}

            with patch.object(radar, "scan_browser", side_effect=blocked) as scan:
                self.assertEqual(radar.collect("goofish", path, NOW), 2)
                self.assertEqual(radar.collect("goofish", path, NOW + timedelta(days=1)), 2)
                scan.assert_called_once()

    def test_feedback_previews_without_send_and_preserves_missing(self):
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp)
            radar.write_report(directory / "smzdm.json", {"collected_at": NOW.isoformat(), "paused": False})
            with patch("builtins.print") as output:
                radar.mail_report(directory, NOW, feedback=True, send=False)
            body = output.call_args.args[0]
            self.assertIn("[Jarvis-Feedback] Grok｜转卖选品雷达首批实测 2026-12-14", body)
            self.assertIn('"goofish": null', body)
