"""Exercise the actual HTTP call sites with offline, size-recording responses."""

from io import BytesIO
import unittest
from unittest.mock import patch
from urllib.error import HTTPError

from scripts import ai_radar, qwen_curate, repo_profile


LIMIT = 2 * 1024 * 1024
URL = "https://api.github.com/repos/example/project"


class Response(BytesIO):
    headers = {}

    def __init__(self, content):
        super().__init__(content)
        self.sizes = []

    def read(self, size=-1):
        self.sizes.append(size)
        return super().read(size)


class HttpLimitTests(unittest.TestCase):
    def test_radar_accepts_exact_limit_rejects_one_extra_byte_even_for_valid_json(self):
        for extra in (0, 1):
            response = Response(b"{}" + b" " * (LIMIT - 2 + extra))
            with self.subTest(extra=extra), patch.object(ai_radar, "urlopen", return_value=response):
                if extra:
                    with self.assertRaisesRegex(ValueError, "2 MiB"):
                        ai_radar.fetch_json(URL)
                else:
                    self.assertEqual(ai_radar.fetch_json(URL), {})
                self.assertEqual(response.sizes, [LIMIT + 1])

    def test_model_response_rejected_before_decode(self):
        response = Response(b"\xff" * (LIMIT + 100))
        with (
            patch.object(qwen_curate, "urlopen", return_value=response),
            patch("model_gate_adapter.assert_gate_or_raise"),
            self.assertRaisesRegex(ValueError, "2 MiB"),
        ):
            qwen_curate.call_llm_json([], "mock", "https://example.invalid", "test")
        self.assertEqual(response.sizes, [LIMIT + 1])

    def test_readme_truncated_before_cleaning(self):
        response = Response(b"x" * LIMIT + b"excluded")
        with (
            patch.object(qwen_curate, "urlopen", return_value=response),
            patch.object(qwen_curate, "clean_readme", return_value="preview") as clean,
        ):
            result = qwen_curate.fetch_project_context({"url": "https://github.com/example/project"})
        self.assertEqual(result, "preview")
        self.assertEqual(response.sizes, [LIMIT + 1])
        self.assertEqual(clean.call_args.args[0], "x" * LIMIT)

    def test_github_success_and_error_bodies_share_the_limit(self):
        for status in (200, 403):
            response = Response(b"x" * (LIMIT + 100))
            with self.subTest(status=status), patch.object(repo_profile, "build_opener") as build:
                opener = build.return_value
                if status == 200:
                    opener.open.return_value = response
                else:
                    opener.open.side_effect = HTTPError(URL, status, "failed", {}, response)
                with self.assertRaisesRegex(ValueError, "2 MiB"):
                    repo_profile.public_github_json(URL)
                self.assertEqual(response.sizes, [LIMIT + 1])
                self.assertTrue(response.closed)
