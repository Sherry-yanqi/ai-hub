import contextlib
from datetime import datetime, timedelta, timezone
import io
import json
from pathlib import Path
import runpy
import subprocess
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from ops.scripts import bili_clue_sync as sync


NOW = datetime(2026, 12, 13, tzinfo=timezone.utc)
PUBLISHED = (NOW - timedelta(hours=16)).timestamp()
BVS = [f"BV123456789{i}" for i in range(5)]


class ParaformerMemoryTests(unittest.TestCase):
    def test_paraformer_rejects_small_host_before_model_lookup(self):
        with (
            patch.object(Path, "read_text", autospec=True, return_value="MemTotal: 1887437 kB\n") as read,
            patch.object(Path, "is_file") as probe,
            self.assertRaisesRegex(RuntimeError, "4 GiB.*Paraformer"),
        ):
            sync.paraformer_available()
        self.assertEqual(read.call_args.args[0], Path("/proc/meminfo"))
        probe.assert_not_called()

    def test_paraformer_checks_models_at_threshold_and_without_procfs(self):
        for info in ("MemTotal: 4194304 kB\nMemAvailable: 100 kB\n", FileNotFoundError()):
            with (
                self.subTest(info=info),
                patch.object(Path, "read_text", side_effect=[info]),
                patch.object(Path, "is_file", return_value=True),
            ):
                self.assertTrue(sync.paraformer_available())


class BiliClueSyncTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.object(sync, "require_host_memory"))
        self.enterContext(patch.object(sync, "datetime", wraps=datetime)).now.return_value = NOW
        cloud_asr = patch.object(sync, "CLOUD_ASR", Path("/nonexistent-bili-asr"))
        cloud_asr.start()
        self.addCleanup(cloud_asr.stop)

    def test_window_applies_to_playlist_queue_and_detail_before_asr(self):
        cutoff = (NOW - timedelta(hours=48)).timestamp()
        entries = [{"id": bv, "timestamp": ts} for bv, ts in zip(
            BVS, [cutoff, cutoff - 1, NOW.timestamp() + 1, None, None])]
        seen = {BVS[4]: {"status": "no_subtitle", "timestamp": cutoff - 1}}
        self.assertEqual(list(sync.pending_videos(entries, seen, NOW, True)),
                         [entries[0], entries[3]])
        with TemporaryDirectory() as tmp, (
            patch.object(sync, "discover", return_value=entries[:4])
        ), patch.object(sync, "paraformer_available", return_value=True), patch.object(
            sync, "transcript_and_metadata", side_effect=[
                ("", {"timestamp": cutoff - 1}), ("", {"upload_date": "20261212"})]
        ), patch.object(sync, "transcribe_fallback") as asr:
            self.assertEqual(sync.sync_videos("1", Path(tmp)/"state", Path(tmp), "mock"), 0)
            asr.assert_not_called()
            self.assertEqual(sync.load_seen(Path(tmp) / "state"), {
                bv: {"status": "skipped_old", "timestamp": cutoff - 1} for bv in BVS[:2]
            })

    def test_old_detail_is_persisted_and_not_fetched_again(self):
        old = int((NOW - timedelta(hours=48, seconds=1)).timestamp())
        with (
            TemporaryDirectory() as tmp,
            patch.object(sync, "discover", return_value=[{"id": BVS[0]}]),
            patch.object(sync, "transcript_and_metadata", return_value=("", {"timestamp": old})) as fetch,
        ):
            state = Path(tmp) / "seen.json"
            self.assertEqual(sync.sync_videos("1", state, Path(tmp), "mock"), 0)
            fetch.assert_called_once()
            self.assertEqual(sync.load_seen(state), {BVS[0]: {"status": "skipped_old", "timestamp": old}})
            fetch.reset_mock()
            self.assertEqual(sync.sync_videos("1", state, Path(tmp), "mock"), 0)
            fetch.assert_not_called()

    def test_missing_and_future_detail_remain_retryable(self):
        with (
            TemporaryDirectory() as tmp,
            patch.object(sync, "discover", return_value=[{"id": bv} for bv in BVS[:2]]),
            patch.object(sync, "transcript_and_metadata", side_effect=[
                ("", {"timestamp": None}), ("", {"timestamp": NOW.timestamp() + 1})
            ] * 2) as fetch,
        ):
            state = Path(tmp) / "seen.json"
            for _ in range(2):
                self.assertEqual(sync.sync_videos("1", state, Path(tmp), "mock"), 0)
                self.assertFalse(state.exists())
            self.assertEqual(fetch.call_count, 4)

    def test_overlap_skips_and_failure_cleans_audio_then_releases_lock(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            state = root / "seen.json"
            audio_dir = root / "disk"
            audio_dir.mkdir()
            def fail(bv, workdir):
                (workdir / "audio.wav").touch()
                raise RuntimeError("test")
            with (
                patch.dict("os.environ", {"BILI_SEEN_FILE": str(state),
                    "BILI_CLUE_OUTPUT_DIR": tmp, "CLUE_LLM_API_KEY": "mock",
                    "BILI2TEXT_CMD": "mock", "BILI_TMP_DIR": str(audio_dir)}, clear=True),
                patch.object(sync, "discover", return_value=[{"id": BVS[0]}]) as discover,
                patch.object(sync, "transcript_and_metadata", return_value=("", {"timestamp": PUBLISHED})),
                patch.object(sync, "transcribe_fallback", side_effect=fail) as asr,
            ):
                with (root / "bili_clue_sync.lock").open("a") as lock:
                    sync.fcntl.flock(lock, sync.fcntl.LOCK_EX)
                    self.assertEqual(sync.main([]), 0)
                    discover.assert_not_called()
                self.assertEqual(sync.main([]), 1)
                self.assertEqual(asr.call_args.args[1].parent, audio_dir)
                self.assertFalse(asr.call_args.args[1].exists())
                discover.return_value = []
                self.assertEqual(sync.main([]), 0)
                self.assertEqual(discover.call_count, 2)

    def test_paid_video_is_skipped_and_free_videos_use_subtitles_or_local_asr(self):
        with TemporaryDirectory() as tmp:
            state = Path(tmp) / "seen.json"
            directory = Path(tmp) / "clues"
            cached = {"status": "no_subtitle", "title": "旧记录", "published": "2026-12-12"}
            state.write_text(json.dumps({BVS[0]: cached}))
            free = {"title": "免费视频", "timestamp": PUBLISHED}
            with (
                patch.dict("os.environ", {
                    "BILI_SEEN_FILE": str(state),
                    "BILI_CLUE_OUTPUT_DIR": str(directory),
                    "CLUE_LLM_API_KEY": "mock-key",
                    "BILI2TEXT_CMD": "local-asr",
                }, clear=True),
                patch.object(sync, "discover", return_value=[{"id": bv} for bv in BVS[:3]]),
                patch.object(sync, "transcript_and_metadata", side_effect=[
                    ("", free), sync.PaidVideo(), ("字幕稿", free),
                ]) as check,
                patch.object(sync, "transcribe_fallback", return_value="本地稿") as fallback,
                patch.object(sync, "summarize", return_value="摘要") as summarize,
                contextlib.redirect_stdout(io.StringIO()),
            ):
                self.assertEqual(sync.main([]), 0)
                self.assertEqual(sync.main([]), 0)
                self.assertEqual(check.call_count, 3)
                fallback.assert_called_once()
                self.assertEqual(fallback.call_args.args[0], BVS[0])
                self.assertEqual([call.args[1] for call in summarize.call_args_list], ["本地稿", "字幕稿"])

            self.assertEqual(sync.load_seen(state), {
                BVS[0]: {"status": "processed"}, BVS[1]: {"status": "skipped_paid"},
                BVS[2]: {"status": "processed"},
            })
            self.assertEqual(len(list(directory.glob("2026-12-12-*.md"))), 2)

    def test_extractor_upgrades_subtitle_urls_and_blocks_paid_metadata(self):
        class ExtractorError(Exception):
            def __init__(self, message, *, expected):
                super().__init__(message)
                self.expected = expected

        class BiliBiliIE:
            def __init_subclass__(cls, *, plugin_name):
                pass

            def _download_json(self, url):
                return url

            def _search_json(self, start_pattern, string, name):
                return string

        plugin = Path(sync.__file__).parent / "yt_dlp_plugins/extractor/bili_clue.py"
        with patch.dict("sys.modules", {
            "yt_dlp.extractor.bilibili": SimpleNamespace(BiliBiliIE=BiliBiliIE),
            "yt_dlp.utils": SimpleNamespace(ExtractorError=ExtractorError),
        }):
            extractor = runpy.run_path(str(plugin))["BiliClueIE"]()

        for prefix in ("//", "http://", "https://"):
            with self.subTest(prefix=prefix):
                self.assertEqual(
                    extractor._download_json(prefix + "aisubtitle.hdslb.com/sample.json"),
                    "https://aisubtitle.hdslb.com/sample.json",
                )
        free = {"videoData": {"is_upower_exclusive": False}}
        self.assertIs(extractor._search_json("", free, "initial state"), free)
        for paid in ({"is_upower_exclusive": True}, {"rights": {"ugc_pay": 1}}):
            with self.subTest(paid=paid), self.assertRaisesRegex(ExtractorError, "BILI_CLUE_PAID_VIDEO"):
                extractor._search_json("", {"videoData": paid}, "initial state")

    def test_paid_extractor_error_is_distinct_from_other_failures(self):
        for stderr, expected in [
            ("ERROR: [BiliBili+BiliClue] 123: BILI_CLUE_PAID_VIDEO\n", sync.PaidVideo),
            ("ERROR: Unable to download JSON metadata", RuntimeError),
        ]:
            with (
                self.subTest(stderr=stderr),
                patch.object(sync.subprocess, "run", side_effect=subprocess.CalledProcessError(
                    1, ["yt-dlp"], stderr=stderr,
                )),
                self.assertRaises(expected),
            ):
                sync.yt_dlp(sync.video_url(BVS[0]))

    def test_cloud_fallback_downloads_audio_and_uses_the_local_model(self):
        with TemporaryDirectory() as tmp:
            cloud = Path(tmp)
            workdir = cloud / "work"
            with (
                patch.dict("os.environ", {}, clear=True),
                patch.object(sync, "CLOUD_ASR", cloud),
                patch.object(sync, "yt_dlp") as download,
                patch.object(sync, "run_command", side_effect=["", "本地稿\n"]) as command,
            ):
                python = cloud / ".venv/bin/python"
                python.parent.mkdir(parents=True)
                python.touch()
                models = sync.paraformer_models()
                for model in models:
                    model.mkdir(parents=True)
                    (model / "config.yaml").touch()
                for model in models[:-1]:
                    (model / "model.pt").touch()

                with self.assertRaisesRegex(RuntimeError, "Paraformer 环境不可用"):
                    sync.transcribe_fallback(BVS[0], workdir)
                download.assert_not_called()
                command.assert_not_called()

                (models[-1] / "model.pt").touch()
                self.assertEqual(sync.transcribe_fallback(BVS[0], workdir), "本地稿")

            download.assert_called_once_with(
                "--no-playlist", "-f", "bestaudio", "-o", str(workdir / "audio"),
                sync.video_url(BVS[0]), timeout=900,
            )
            conversion, inference = command.call_args_list
            self.assertEqual(conversion.args[0][0], "ffmpeg")
            self.assertEqual(conversion.args[0][-1], str(workdir / "audio.wav"))
            argv = inference.args[0]
            self.assertEqual(argv[0], str(python))
            self.assertEqual(argv[3:], [*map(str, models), str(workdir / "audio.wav")])
            self.assertEqual(inference.kwargs["cwd"], workdir)

    def test_discover_passes_default_and_configured_scan_limits(self):
        entries = [{"id": f"BV{i:010d}"} for i in range(12)]
        for env, expected in (({}, "50"), ({"BILI_SCAN_LIMIT": "23"}, "23")):
            with (
                self.subTest(limit=expected),
                patch.dict("os.environ", env, clear=True),
                patch.object(sync, "yt_dlp", return_value=json.dumps({"entries": entries})) as fetch,
            ):
                self.assertEqual(sync.discover("123"), entries)
                args = fetch.call_args.args
                self.assertEqual(args[args.index("--playlist-end") + 1], expected)

    def test_invalid_scan_limit_does_not_start_download(self):
        for value in ("0", "-1", "invalid"):
            with (
                self.subTest(value=value),
                patch.dict("os.environ", {"BILI_SCAN_LIMIT": value}),
                patch.object(sync, "yt_dlp") as fetch,
            ):
                with self.assertRaises(ValueError):
                    sync.discover("123")
                fetch.assert_not_called()

    def test_pending_skips_seen_and_duplicates(self):
        entries = [{"id": bv} for bv in [BVS[0], BVS[1], BVS[1], *BVS[2:]]]
        self.assertEqual(
            [item["id"] for item in sync.pending_videos(
                entries, {BVS[0]: {"status": "processed"}}, datetime.now(timezone.utc)
            )],
            BVS[1:],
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
                    "稿件", {"title": "产业 / 跟踪", "timestamp": PUBLISHED},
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
            self.assertEqual(json.loads(state.read_text()), {BVS[0]: {"status": "processed"}})

    def test_videos_without_subtitles_are_rechecked_once(self):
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
                        json.dumps({"body": [{"content": "稿件"}]}), encoding="utf-8",
                    )
                return json.dumps({"title": f"样例 {bv}", "timestamp": PUBLISHED})

            with (
                patch.dict("os.environ", {
                    "BILI_SEEN_FILE": str(state),
                    "BILI_CLUE_OUTPUT_DIR": str(directory),
                    "CLUE_LLM_API_KEY": "mock-key",
                }, clear=True),
                patch.object(sync, "discover", return_value=[{"id": bv} for bv in BVS]) as discover,

                patch.object(sync, "yt_dlp", side_effect=download_subtitles),
                patch.object(sync, "run_command") as run_command,
                patch.object(sync, "summarize", return_value="摘要") as summarize,
                contextlib.redirect_stdout(io.StringIO()),
            ):
                clock = sync.datetime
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

                discover.return_value = [{"id": bv} for bv in BVS]
                self.assertEqual(sync.main([]), 0)
                self.assertEqual(len(checked), 6)
                self.assertEqual(summarize.call_count, 3)
                run_command.assert_not_called()

    def test_all_three_subtitled_videos_are_summarized_and_others_queued(self):
        with TemporaryDirectory() as tmp:
            state = Path(tmp) / "seen.json"
            directory = Path(tmp) / "clues"
            results = [
                ("稿件" if index < 3 else "", {
                    "title": f"样例 {bv}", "timestamp": PUBLISHED,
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
                patch.object(sync, "summarize", return_value="摘要") as summarize,
                patch.object(sync, "transcribe_fallback") as fallback,
                contextlib.redirect_stdout(io.StringIO()),
            ):
                self.assertEqual(sync.main([]), 0)
                self.assertEqual([call.args[0] for call in check.call_args_list], BVS)
                self.assertEqual(
                    [call.args[0] for call in summarize.call_args_list],
                    [f"样例 {bv}" for bv in BVS[:3]],
                )
                fallback.assert_not_called()

            seen = json.loads(state.read_text())
            self.assertEqual({bv: record["status"] for bv, record in seen.items()}, {
                BVS[0]: "processed",
                BVS[1]: "processed",
                BVS[2]: "processed",
                BVS[3]: "pending_subtitle",
                BVS[4]: "pending_subtitle",
            })
            queue = (directory / "NO_SUBTITLE_QUEUE.md").read_text(encoding="utf-8")
            for bv in BVS[3:]:
                self.assertIn(
                    f"2026-12-12 · <{sync.video_url(bv)}> · pending_subtitle · 样例 {bv}",
                    queue,
                )
            self.assertNotIn(sync.video_url(BVS[2]), queue)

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
        with patch.object(sync, "urlopen", return_value=io.StringIO(json.dumps(response))) as urlopen:
            self.assertEqual(sync.summarize("样例", transcript, "mock-key"), body)
        payload = json.loads(urlopen.call_args.args[0].data)
        self.assertEqual(payload["max_tokens"], 4096)
        prompt = payload["messages"][0]["content"]
        self.assertIn("禁止擅自修改或推测任何年份、数字、金额或量级（如万、亿、美元）", prompt)
        self.assertIn("遇到疑似同音错字或残缺数字，必须原样保留并标注「[原文存疑]」", prompt)
        self.assertNotIn("按上下文纠正", prompt)
        self.assertEqual(json.loads(payload["messages"][1]["content"])["文字稿"], transcript)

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
