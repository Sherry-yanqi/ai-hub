import contextlib
from datetime import datetime, timedelta, timezone
import io
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from ops.scripts import bili_clue_sync as sync


BVS = [f"BV123456789{i}" for i in range(8)]


class BiliClueSyncTests(unittest.TestCase):
    def test_pending_skips_seen_and_duplicates(self):
        entries = [{"id": bv} for bv in [BVS[0], BVS[1], BVS[1], *BVS[2:]]]
        self.assertEqual(
            [item["id"] for item in sync.pending_videos(
                entries, {BVS[0]: {"status": "processed"}}, datetime.now(timezone.utc)
            )],
            BVS[1:],
        )

    def test_subtitles_keep_timestamps_and_strip_tags(self):
        with TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            vtt = tmp_path / "caption.vtt"
            vtt.write_text(
                "WEBVTT\n\n00:00:00.000 --> 00:00:01.000\n<c>订单 &amp; 产能</c>\n\n"
                "00:00:01.000 --> 00:00:02.000\n订单 &amp; 产能\n\n"
                "00:00:02.000 --> 00:00:03.000\n同比 10%\n", encoding="utf-8",
            )
            self.assertEqual(
                sync.parse_subtitles(vtt),
                "[00:00:00.000] 订单 & 产能\n[00:00:01.000] 订单 & 产能\n[00:00:02.000] 同比 10%",
            )
            raw = tmp_path / "caption.json"
            raw.write_text(json.dumps({"body": [{"from": 1.25, "content": "口述数字"}]}))
            self.assertEqual(sync.parse_subtitles(raw), "[1.25] 口述数字")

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
                    "稿件", {"title": "产业 / 跟踪", "upload_date": "20261212", "description": "视频简介样例"},
                )),
                patch.object(sync, "video_comments", return_value=[]),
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
                llm.assert_called_with("产业 / 跟踪", "稿件", "mock-key",
                                       description="视频简介样例", comments=[])
            clue = directory / f"2026-12-12-{BVS[0]}-产业-跟踪.md"
            content = clue.read_text(encoding="utf-8")
            self.assertIn("性质：二手视频线索（待核实）", content)
            self.assertIn(f"原视频：<{sync.video_url(BVS[0])}>", content)
            self.assertTrue(content.endswith(body + "\n"))
            self.assertEqual(json.loads(state.read_text()), {BVS[0]: {"status": "processed"}})

    def test_no_subtitles_do_not_consume_summary_slots_and_are_rechecked_once(self):
        with TemporaryDirectory() as tmp:
            state = Path(tmp) / "seen.json"
            directory = Path(tmp) / "clues"
            queue = directory / "NO_SUBTITLE_QUEUE.md"
            state.write_text(json.dumps([BVS[4]]))
            first_seen = datetime(2026, 12, 13, tzinfo=timezone.utc)
            checked = []

            def download_subtitles(*args):
                bv = args[-1].rsplit("/", 1)[-1]
                languages = args[args.index("--sub-langs") + 1]
                checked.append((bv, languages))
                if bv in BVS[2:4] or (bv == BVS[1] and languages == "ai-zh"):
                    workdir = Path(args[args.index("-o") + 1]).parent
                    (workdir / "caption.ai-zh.json").write_text(
                        json.dumps({"body": [{"from": 0, "content": "稿件"}]}), encoding="utf-8",
                    )
                return json.dumps({"title": f"样例 {bv}", "upload_date": "20261212"})

            with (
                patch.dict("os.environ", {
                    "BILI_SEEN_FILE": str(state),
                    "BILI_CLUE_OUTPUT_DIR": str(directory),
                    "CLUE_LLM_API_KEY": "mock-key",
                }, clear=True),
                patch.object(sync, "discover", return_value=[{"id": bv} for bv in BVS[:5]]) as discover,
                patch.object(sync, "datetime", wraps=datetime) as clock,
                patch.object(sync, "yt_dlp", side_effect=download_subtitles),
                patch.object(sync, "run_command") as run_command,
                patch.object(sync, "video_comments", return_value=[]),
                patch.object(sync, "summarize", return_value="摘要") as summarize,
                contextlib.redirect_stdout(io.StringIO()),
            ):
                clock.now.return_value = first_seen
                self.assertEqual(sync.main([]), 0)
                self.assertEqual(summarize.call_count, 2)
                self.assertEqual([bv for bv, _ in checked], BVS[:4])
                pending = json.loads(state.read_text())
                for bv in BVS[:2]:
                    self.assertEqual(pending[bv]["status"], "pending_subtitle")
                    self.assertEqual(pending[bv]["first_seen"], first_seen.isoformat())
                    self.assertIn(f"2026-12-12 · <{sync.video_url(bv)}> · pending_subtitle · 样例 {bv}",
                                  queue.read_text())

                clock.now.return_value += timedelta(hours=23, minutes=59)
                self.assertEqual(sync.main([]), 0)
                self.assertEqual(len(checked), 4)

                clock.now.return_value += timedelta(minutes=1)
                discover.return_value = []
                self.assertEqual(sync.main([]), 0)
                self.assertCountEqual(checked[4:], [(bv, "ai-zh") for bv in BVS[:2]])
                self.assertEqual(summarize.call_count, 3)
                self.assertEqual(json.loads(state.read_text())[BVS[0]]["status"], "no_subtitle")
                self.assertEqual(json.loads(state.read_text())[BVS[1]]["status"], "processed")
                self.assertIn(f"<{sync.video_url(BVS[0])}> · no_subtitle", queue.read_text())
                self.assertIn(f"<{sync.video_url(BVS[1])}> · processed", queue.read_text())
                for bv in BVS[:2]:
                    self.assertEqual(queue.read_text().count(sync.video_url(bv)), 1)

                discover.return_value = [{"id": bv} for bv in BVS[:5]]
                self.assertEqual(sync.main([]), 0)
                self.assertEqual(len(checked), 6)
                self.assertEqual(summarize.call_count, 3)
                run_command.assert_not_called()

    def test_subtitle_checks_continue_after_summary_quota_is_reached(self):
        with TemporaryDirectory() as tmp:
            state = Path(tmp) / "seen.json"
            directory = Path(tmp) / "clues"
            results = [
                ("稿件" if index < 6 else "", {
                    "title": f"样例 {bv}", "upload_date": "20261212",
                })
                for index, bv in enumerate(BVS)
            ]
            with (
                patch.dict("os.environ", {
                    "BILI_SEEN_FILE": str(state),
                    "BILI_CLUE_OUTPUT_DIR": str(directory),
                    "CLUE_LLM_API_KEY": "mock-key",
                }, clear=True),
                patch.object(sync, "discover", return_value=[{"id": bv} for bv in BVS]),
                patch.object(sync, "transcript_and_metadata", side_effect=results) as check,
                patch.object(sync, "video_comments", return_value=[]),
                patch.object(sync, "summarize", return_value="摘要") as summarize,
                patch.object(sync, "transcribe_fallback") as fallback,
                contextlib.redirect_stdout(io.StringIO()),
            ):
                self.assertEqual(sync.main([]), 0)
                self.assertEqual([call.args[0] for call in check.call_args_list], BVS)
                self.assertEqual(
                    [call.args[0] for call in summarize.call_args_list],
                    [f"样例 {bv}" for bv in BVS[:5]],
                )
                fallback.assert_not_called()

            seen = json.loads(state.read_text())
            self.assertEqual({bv: record["status"] for bv, record in seen.items()}, {
                **dict.fromkeys(BVS[:5], "processed"),
                **dict.fromkeys(BVS[6:], "pending_subtitle"),
            })
            queue = (directory / "NO_SUBTITLE_QUEUE.md").read_text(encoding="utf-8")
            for bv in BVS[6:]:
                self.assertIn(
                    f"2026-12-12 · <{sync.video_url(bv)}> · pending_subtitle · 样例 {bv}",
                    queue,
                )
            self.assertNotIn(sync.video_url(BVS[5]), queue)

    def test_local_transcription_hook_accepts_custom_command_output(self):
        with (
            TemporaryDirectory() as tmp,
            patch.dict("os.environ", {"BILI2TEXT_CMD": "/mock/transcribe --local"}, clear=True),
            patch.object(sync, "run_command", return_value="  本地稿件\n") as run_command,
        ):
            workdir = Path(tmp)
            self.assertEqual(sync.transcribe_fallback(BVS[0], workdir), "本地稿件")
            self.assertEqual(run_command.call_args.args,
                             (["/mock/transcribe", "--local", sync.video_url(BVS[0])], 900))
            self.assertEqual(run_command.call_args.kwargs["cwd"], workdir)

    def test_summary_prompt_preserves_suspect_words_and_numbers(self):
        body = "\n\n".join(f"## {heading}\n- 样例" for heading in sync.HEADINGS)
        response = {"choices": [{"message": {"content": body}, "finish_reason": "stop"}]}
        transcript = "二零二…年，眼矿能源，三…亿美元"
        comments = [{"来源": "置顶评论", "正文": "评论样例"}]
        with patch.object(sync, "urlopen", return_value=io.StringIO(json.dumps(response))) as urlopen:
            self.assertEqual(sync.summarize(
                "样例", transcript, "mock-key", description="简介样例", comments=comments,
            ), body)
        payload = json.loads(urlopen.call_args.args[0].data)
        self.assertEqual(payload["max_tokens"], 4096)
        prompt = payload["messages"][0]["content"]
        self.assertIn("禁止擅自修改或推测任何年份、数字、金额或量级（如万、亿、美元）", prompt)
        self.assertIn("遇到疑似同音错字或残缺数字，必须原样保留并标注「[原文存疑]」", prompt)
        self.assertNotIn("按上下文纠正", prompt)
        for requirement in ("全量线索提取", "所有公司名、细分产品/技术、具体数字、时间节点和产业链逻辑",
                            "对应的原始时间戳", "严禁编造原文没有的数字"):
            self.assertIn(requirement, prompt)
        self.assertNotIn("1200", prompt)
        self.assertEqual(json.loads(payload["messages"][1]["content"]), {
            "标题": "样例", "文字稿": transcript, "视频简介": "简介样例", "评论": comments,
        })

    def test_comments_include_pinned_and_top_five_without_a_duplicate(self):
        replies = [{"rpid": index, "content": {"message": f"评论 {index}"}} for index in range(6)]
        responses = [
            {"code": 0, "data": {"aid": 123}},
            {"code": 0, "data": {"top": {"upper": replies[0]}, "replies": replies}},
        ]
        with patch.object(sync, "urlopen", side_effect=[
            io.StringIO(json.dumps(response)) for response in responses
        ]) as urlopen:
            comments = sync.video_comments(BVS[0])
        self.assertEqual(comments, [
            {"来源": "置顶评论", "正文": "评论 0"},
            *[{"来源": "高赞评论", "正文": f"评论 {index}"} for index in range(1, 6)],
        ])
        self.assertTrue(urlopen.call_args.args[0].full_url.endswith("oid=123&sort=2&pn=1&ps=6"))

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
