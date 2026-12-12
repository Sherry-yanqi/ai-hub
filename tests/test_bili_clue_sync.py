import contextlib
import io
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from ops.scripts import bili_clue_sync as sync


BVS = [f"BV123456789{i}" for i in range(5)]


class BiliClueSyncTests(unittest.TestCase):
    def test_pending_skips_seen_and_duplicates_and_caps_at_two(self):
        entries = [{"id": bv} for bv in [BVS[0], BVS[1], BVS[1], *BVS[2:]]]
        self.assertEqual(
            [item["id"] for item in sync.pending_videos(entries, {BVS[0]})],
            BVS[1:3],
        )

    def test_subtitles_strip_timing_tags_and_adjacent_duplicates(self):
        with TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            vtt = tmp_path / "caption.vtt"
            vtt.write_text(
                "WEBVTT\n\n00:00:00.000 --> 00:00:01.000\n<c>订单 &amp; 产能</c>\n\n"
                "00:00:01.000 --> 00:00:02.000\n订单 &amp; 产能\n\n"
                "00:00:02.000 --> 00:00:03.000\n同比 10%\n", encoding="utf-8",
            )
            self.assertEqual(sync.parse_subtitles(vtt), "订单 & 产能\n同比 10%")
            raw = tmp_path / "caption.json"
            raw.write_text(json.dumps({"body": [{"content": "口述数字"}]}))
            self.assertEqual(sync.parse_subtitles(raw), "口述数字")

    def test_sync_writes_clue_and_records_state_only_after_success(self):
        with TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            state = tmp_path / "data" / "bili_seen.json"
            directory = tmp_path / "clues"
            body = "\n\n".join(f"## {heading}\n- 样例" for heading in sync.HEADINGS)
            with (
                patch.dict("os.environ", {
                    "BILI_SEEN_FILE": str(state),
                    "BILI_CLUE_OUTPUT_DIR": str(directory),
                    "CLUE_LLM_API_KEY": "mock-key",
                }, clear=True),
                patch.object(sync, "discover", return_value=[{"id": BVS[0]}]),
                patch.object(sync, "transcript_and_metadata", return_value=(
                    "稿件", {"title": "产业 / 跟踪", "upload_date": "20261212"},
                )),
                patch.object(sync, "summarize", side_effect=[ValueError(), body]) as llm,
                contextlib.redirect_stdout(io.StringIO()),
                contextlib.redirect_stderr(io.StringIO()),
            ):
                self.assertEqual(sync.main([]), 1)
                self.assertFalse(state.exists())
                self.assertFalse(directory.exists())
                self.assertEqual(sync.main([]), 0)
                self.assertEqual(sync.main([]), 0)
                self.assertEqual(llm.call_count, 2)
            clue = directory / f"2026-12-12-{BVS[0]}-产业-跟踪.md"
            content = clue.read_text(encoding="utf-8")
            self.assertIn("性质：二手视频线索（待核实）", content)
            self.assertIn(f"原视频：<{sync.video_url(BVS[0])}>", content)
            self.assertTrue(content.endswith(body + "\n"))
            self.assertEqual(json.loads(state.read_text()), [BVS[0]])

    def test_dry_run_never_calls_external_tools_or_writes(self):
        with TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            with (
                patch.dict("os.environ", {
                    "BILI_SEEN_FILE": str(tmp_path / "seen.json"),
                    "BILI_CLUE_OUTPUT_DIR": str(tmp_path / "clues"),
                }, clear=True),
                patch.object(sync.subprocess, "run") as subprocess_run,
                patch.object(sync, "urlopen") as urlopen,
                contextlib.redirect_stdout(io.StringIO()) as stdout,
            ):
                self.assertEqual(sync.main(["--dry-run"]), 0)
            subprocess_run.assert_not_called()
            urlopen.assert_not_called()
            self.assertEqual(list(tmp_path.iterdir()), [])
            self.assertIn(sync.DEFAULT_UID, stdout.getvalue())
