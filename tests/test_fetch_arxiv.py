from contextlib import redirect_stdout
import importlib.util
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
from urllib.error import URLError
from urllib.parse import parse_qs, urlsplit

ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location("fetch_arxiv", ROOT / "ops/scripts/fetch_arxiv.py")
arxiv = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(arxiv)


def atom(*versions):
    entries = "".join(f"""
      <entry>
        <id>http://arxiv.org/abs/{identifier}</id>
        <published>2026-11-26T10:02:03Z</published>
        <updated>2026-11-28T11:00:00Z</updated>
        <title>  A   paper
          about markets  </title>
        <summary>   An abstract
          with multiple   spaces.  </summary>
        <author><name>First Author</name></author>
        <author><name>Second Author</name></author>
        <category term="q-fin.ST"/>
        <category term="cs.AI"/>
      </entry>""" for identifier in versions)
    return f'<?xml version="1.0" encoding="utf-8"?><feed xmlns="http://www.w3.org/2005/Atom">{entries}</feed>'.encode()


class FetchArxivTests(unittest.TestCase):
    def setUp(self):
        directory = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.path = directory / "outputs/arxiv_latest.json"
        self.enterContext(patch.object(arxiv, "OUTPUT_PATH", self.path))
        self.network = self.enterContext(patch.object(arxiv, "urlopen"))

    def invoke(self, *args):
        output = io.StringIO()
        with redirect_stdout(output):
            status = arxiv.main(list(args))
        return status, output.getvalue()

    def test_atom_parser_normalizes_text_and_preserves_first_submission_timestamp(self):
        items, count = arxiv.parse_atom(atom("2611.00001v2", "hep-th/9901001v1"), 30)
        self.assertEqual(count, 2)
        self.assertEqual(items[0], {
            "id": "2611.00001",
            "title": "A paper about markets",
            "authors": ["First Author", "Second Author"],
            "categories": ["q-fin.ST", "cs.AI"],
            "published": "2026-11-26T10:02:03Z",
            "updated": "2026-11-28T11:00:00Z",
            "summary": "An abstract with multiple spaces.",
            "url": "https://arxiv.org/abs/2611.00001v2",
            "pdf_url": "https://arxiv.org/pdf/2611.00001v2",
        })
        self.assertEqual(items[1]["id"], "hep-th/9901001")

    def test_versions_deduplicate_and_maximum_applies_to_unique_ids(self):
        raw = atom("2611.00001v2", "2611.00001v1", "2611.00002v1", "2611.00003v1")
        items, count = arxiv.parse_atom(raw, 2)
        self.assertEqual(count, 4)
        self.assertEqual([item["id"] for item in items], ["2611.00001", "2611.00002"])
        self.assertTrue(items[0]["pdf_url"].endswith("v2"))

    def test_dry_run_prints_default_query_and_never_creates_output_directory(self):
        status, output = self.invoke("--dry-run")
        self.assertEqual(status, 0)
        result = json.loads(output)
        self.assertEqual(result["endpoint"], arxiv.API_URL)
        self.assertEqual(result["output"], str(self.path))
        self.assertIn("cat:q-fin.* OR cat:cs.AI", result["query"]["search_query"])
        self.assertEqual(result["query"]["max_results"], 30)
        self.assertFalse(self.path.parent.exists())
        self.network.assert_not_called()

    def test_explicit_archive_and_subcategory_use_distinct_match_modes(self):
        self.network.return_value = io.BytesIO(atom())
        status, _ = self.invoke("--categories", "q-fin", "cs.AI")
        self.assertEqual(status, 0)
        query = parse_qs(urlsplit(self.network.call_args.args[0].full_url).query)["search_query"][0]
        self.assertEqual(query.split(" AND submittedDate:", 1)[0], "(cat:q-fin.* OR cat:cs.AI)")

    def test_query_window_and_atomic_json_contract(self):
        self.network.return_value = io.BytesIO(atom("2611.00001v2", "2611.00001v1"))
        with patch.object(arxiv.os, "replace", wraps=arxiv.os.replace) as replace:
            status, _ = self.invoke("--categories", "stat.ML", "q-fin.ST", "--days", "3", "--max-results", "2")
        self.assertEqual(status, 0)
        params = parse_qs(urlsplit(self.network.call_args.args[0].full_url).query)
        self.assertEqual(params["max_results"], ["2"])
        self.assertEqual(params["sortBy"], ["submittedDate"])
        search = params["search_query"][0]
        self.assertIn("(cat:stat.ML OR cat:q-fin.ST)", search)
        start, end = search.split("[")[1].rstrip("]").split(" TO ")
        time = arxiv.datetime.strptime
        self.assertEqual(time(end, "%Y%m%d%H%M") - time(start, "%Y%m%d%H%M"), arxiv.timedelta(days=3))
        temporary, target = replace.call_args.args
        self.assertEqual((temporary.parent, target), (self.path.parent, self.path))
        payload = json.loads(self.path.read_text(encoding="utf-8"))
        self.assertEqual(payload["metrics"], {"count": 1, "fetched_count": 2})
        self.assertIn("updated_at", payload)
        self.assertEqual(len(payload["items"]), 1)
        self.assertEqual(list(self.path.parent.iterdir()), [self.path])

    def test_network_failure_preserves_previous_output_without_printing_exception(self):
        self.path.parent.mkdir()
        self.path.write_text("previous result", encoding="utf-8")
        self.network.side_effect = URLError("synthetic internal network details")
        status, output = self.invoke()
        self.assertEqual(status, 1)
        self.assertIn("无法连接 arXiv API", output)
        self.assertNotIn("synthetic internal network details", output)
        self.assertEqual(self.path.read_text(encoding="utf-8"), "previous result")

    def test_malformed_atom_preserves_previous_output(self):
        self.path.parent.mkdir()
        self.path.write_text("previous result", encoding="utf-8")
        self.network.return_value = io.BytesIO(b"<feed>")
        status, output = self.invoke()
        self.assertEqual(status, 1)
        self.assertIn("无效", output)
        self.assertEqual(self.path.read_text(encoding="utf-8"), "previous result")

    # ---- 阶段 3 新增测试 ----

    def test_dry_run_without_output_flag_uses_patched_output_path_and_creates_nothing(self):
        """未传 --output 时，--dry-run 打印的 output 等于被 patch 后的 OUTPUT_PATH，不创建目录、不访问网络。"""
        status, output = self.invoke("--dry-run")
        self.assertEqual(status, 0)
        result = json.loads(output)
        self.assertEqual(result["output"], str(self.path))
        self.assertFalse(self.path.parent.exists())
        self.network.assert_not_called()

    def test_explicit_output_flag_in_dry_run_and_real_write(self):
        """显式传入 --output 到另一路径时，--dry-run 打印该路径且不创建目录；真正写入时写到该路径。"""
        alt_dir = Path(self.enterContext(tempfile.TemporaryDirectory()))
        alt_path = alt_dir / "custom_arxiv.json"

        # dry-run 分支
        status, output = self.invoke("--dry-run", "--output", str(alt_path))
        self.assertEqual(status, 0)
        result = json.loads(output)
        self.assertEqual(result["output"], str(alt_path))
        self.assertFalse(alt_path.parent.joinpath("custom_arxiv.json").exists() and alt_path.exists())

        # 真正写入分支（mock 网络）
        self.network.return_value = io.BytesIO(atom("2611.00001v2"))
        status, _ = self.invoke("--output", str(alt_path))
        self.assertEqual(status, 0)
        self.assertTrue(alt_path.exists())
        payload = json.loads(alt_path.read_text(encoding="utf-8"))
        self.assertEqual(len(payload["items"]), 1)
        # 确认没有写到默认的 self.path
        self.assertFalse(self.path.exists())


if __name__ == "__main__":
    unittest.main()
