import io
import json
import tempfile
import unittest
from contextlib import redirect_stdout
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import patch
from urllib.error import HTTPError

from scripts import demand_radar as radar


NOW = datetime(2026, 12, 22, 12, tzinfo=radar.CN)
ATOM = """<feed xmlns="http://www.w3.org/2005/Atom"><entry>
<title>Need Excel automation</title><content>&lt;p&gt;Budget $500&lt;/p&gt;</content>
<author><name>buyer</name></author><published>{}</published>
<link href="https://EXAMPLE.org/task/?utm_source=r#test"/></entry></feed>"""
RSS = """<rss><channel><item><title>寻找外包</title>
<description>需要数据清洗 联系人：小王</description>
<link>https://example.org/job</link><author>甲方</author></item></channel></rss>"""
HTML = """<ul><li><a href="/notice">报表系统公开招标公告</a>
<p>预算金额：35万元 联系电话：12345</p><span>采购人：示例单位 | 地区</span></li></ul>"""


class RadarTests(unittest.TestCase):
    def setUp(self):
        guard = patch.object(radar, "urlopen", side_effect=AssertionError("offline"))
        guard.start()
        self.addCleanup(guard.stop)

    def test_atom_and_hn(self):
        row = next(radar.feed(ATOM.format(NOW.isoformat())))
        card = radar.score(0, row, NOW)
        self.assertEqual(card[1], "https://example.org/task")
        self.assertIn("$500", card[4])
        body = json.dumps({"hits": [{"objectID": "42", "created_at_i": int(NOW.timestamp()),
                                     "title": "Ask HN: How can I automate reports?"}]})
        hn = next(radar.parse("HN/report", body, ""))
        self.assertTrue(radar.score(0, hn, NOW)[1].endswith("id=42"))

    def test_window_and_noise(self):
        def candidate(title, hours=1):
            return radar.score(0, (title, "", "https://example.org", "user",
                                   (NOW - timedelta(hours=hours)).isoformat()), NOW)
        self.assertTrue(candidate("Need workflow help", 72))
        for age in (72.01, -1):
            self.assertIsNone(candidate("Need workflow help", age))
        for title in ("Need a bicycle", "Automation trends", "[For Hire] Excel $50",
                      "Try our AI workflow for $50", "Looking for work in automation"):
            self.assertIsNone(candidate(title), title)

    def test_domestic(self):
        row = next(radar.feed(RSS))
        self.assertIn("小王", radar.score(1, row, NOW)[4])
        self.assertIsNone(radar.score(1, (*row[:3], "", None), NOW))
        self.assertIsNone(radar.score(1, ("报表", "", *row[2:]), NOW))
        self.assertIsNone(radar.score(1, ("需要设计", "", *row[2:]), NOW))
        notice = next(radar.parse("CCGP/报表", HTML, "https://search.ccgp.gov.cn/"))
        card = radar.score(1, notice, NOW)
        self.assertEqual(card[3], "示例单位")
        self.assertIn("35万元", card[4])
        self.assertIn("12345", card[4])

    def test_source_failures(self):
        sources = [("r/a", 0, "a"), ("HN/b", 0, "b"), ("V2EX/jobs", 1, "c")]
        with patch.object(radar, "sources", return_value=sources), patch.object(
                radar, "fetch", side_effect=[TimeoutError(), HTTPError("b", 503, "", {}, None), RSS]):
            groups, errors = radar.collect(NOW)
        self.assertEqual(errors, ["r/a TimeoutError", "HN/b HTTPError"])
        self.assertIn("https://example.org/job", groups[1])

    def test_dry_run_persistence_and_limit(self):
        body = ATOM.format((datetime.now(radar.CN) - timedelta(minutes=1)).isoformat())
        jobs = "".join(f"<item><title>需要定制{i}</title><author>甲</author>"
                       f"<link>https://example.org/{i}</link>"
                       f"<description>{'预算：500元' if i == 0 else ''}</description></item>"
                       for i in range(6))
        with tempfile.TemporaryDirectory(dir=".") as tmp, patch.object(
                radar.os, "environ", {"DEMAND_RADAR_DIR": tmp}), patch.object(
                radar, "sources", return_value=[("r/a", 0, "a"), ("V2EX/jobs", 1, "b")]), patch.object(
                radar, "fetch", side_effect=[body, f"<rss>{jobs}</rss>",
                                             body.replace("/?utm_source=r#test", ""), RSS]), patch.object(
                radar, "send") as send:
            with redirect_stdout(io.StringIO()) as first:
                radar.main(["--dry-run"])
            result = first.getvalue()
            self.assertEqual(next(Path(tmp).glob("*.md")).read_text(), result)
            self.assertIn("Need Excel", result)
            self.assertEqual(result.count("### 需要定制"), 5)
            self.assertLess(result.index("定制0"), result.index("定制5"))
            with redirect_stdout(io.StringIO()) as second:
                radar.main(["--dry-run"])
            self.assertNotIn("Need Excel", second.getvalue())
            self.assertIn("寻找外包", second.getvalue())
            send.assert_not_called()

    def test_bounded_body_even_without_length(self):
        from email.message import Message
        with patch.object(radar, "urlopen") as op:
            response = op.return_value.__enter__.return_value
            response.headers = Message()
            response.read.return_value = b"ok"
            self.assertEqual(radar.fetch("https://example.org"), "ok")
            response.read.assert_called_once_with(radar.MAX_RESPONSE + 1)
            response.read.return_value = b"x" * (radar.MAX_RESPONSE + 1)
            with self.assertRaises(ValueError):
                radar.fetch("https://example.org")
            response.headers["Content-Length"] = str(radar.MAX_RESPONSE + 1)
            response.read.reset_mock()
            with self.assertRaises(ValueError):
                radar.fetch("https://example.org")
            response.read.assert_not_called()

    def test_probe_has_no_mail_or_database(self):
        with patch.object(radar, "fetch", side_effect=['{"hits":[{"objectID":"1","title":"post"}]}', RSS,
                                                       TimeoutError(), RSS]) as fetch, patch.object(
                radar, "send") as send, patch.object(radar.sqlite3, "connect") as db, redirect_stdout(io.StringIO()):
            self.assertEqual(radar.main(["--probe"]), 0)
            self.assertIn("hitsPerPage=3", fetch.call_args_list[0][0][0])
            self.assertEqual(radar.main(["--probe"]), 1)
            self.assertEqual(fetch.call_count, 4)
            send.assert_not_called()
            db.assert_not_called()

    def test_preview_never_consumes_mail_delivery(self):
        with tempfile.TemporaryDirectory(dir=".") as tmp, patch.dict(
                radar.os.environ, {"DEMAND_RADAR_DIR": tmp}), patch.object(
                radar, "sources", return_value=[("V2EX/jobs", 1, "b")]), patch.object(
                radar, "fetch", return_value=RSS), patch.object(radar, "send") as send, redirect_stdout(io.StringIO()):
            radar.main(["--dry-run"])
            self.assertFalse((Path(tmp)/"seen.sqlite3").exists())
            radar.main(["--send-email"])
            self.assertIn("寻找外包", send.call_args[0][1])
