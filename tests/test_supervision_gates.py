import unittest
from pathlib import Path
from unittest.mock import patch

from scripts.guards import pr_body, split_host_paths


class SplitHostTests(unittest.TestCase):
    def test_split_expressions(self):
        for source in ('Path("/home") / ("abc" + "def")', '"/home/" + "abc"',
                       '"ab" + "cd"', '"/home" + user', 'f"/home/{user}"',
                       'Path("/home") / (\n    user\n)'):
            with self.subTest(source=source):
                self.assertEqual(split_host_paths.suspicious_lines(source, '.py'), {1})
        self.assertEqual(split_host_paths.suspicious_lines('dir="/home/"$user', '.sh'), {1})
        self.assertEqual(split_host_paths.suspicious_lines('name = "ab" + "cd"', '.js'), {1})

    def test_safe_expressions(self):
        for source in ('Path(os.environ["JARVIS_VAULT_DIR"]) / "outputs"',
                       'Path("/tmp") / user', '"/home"', '# "/home" + user'):
            self.assertFalse(split_host_paths.suspicious_lines(source, '.py'))


class BodyTests(unittest.TestCase):
    def setUp(self):
        self.body = ''.join(f'## {field}\nvalue\n' for field in pr_body.FIELDS[:-1]) + '## 截图\n'

    def test_template_is_not_evidence(self):
        template = Path(__file__).resolve().parents[1] / '.github/PULL_REQUEST_TEMPLATE.md'
        text = template.read_text(encoding='utf-8')
        for field in pr_body.FIELDS:
            self.assertIn(f'## {field}\n', text)
        self.assertEqual(len(list(pr_body.errors(text, False))), 6)

    def test_screenshots(self):
        self.assertFalse(list(pr_body.errors(self.body + pr_body.NO_UI, False)))
        self.assertTrue(list(pr_body.errors(self.body + pr_body.NO_UI, True)))
        for evidence in ('- docs/example.png', 'https://example.org/attachment'):
            self.assertFalse(list(pr_body.errors(self.body + evidence, True)))

    @patch.dict('os.environ', BASE_SHA='a' * 40, HEAD_SHA='b' * 40)
    @patch('subprocess.check_output')
    def test_frontend_diff(self, diff):
        for path in (b'dashboard.html', b'tests/fixtures/visual-acceptance/sample.json'):
            diff.return_value = b'README.md\0' + path + b'\0'
            self.assertTrue(pr_body.frontend_changed())
        diff.return_value = b'scripts/guards/pr_body.py\0'
        self.assertFalse(pr_body.frontend_changed())

    def test_missing_empty_and_fenced(self):
        for replacement in ('', '## PR号\n  \n', '## PR号\n<!-- example -->\n',
                            '```\n## PR号\nvalue\n```\n'):
            body = self.body.replace('## PR号\nvalue\n', replacement)
            self.assertEqual(list(pr_body.errors(body + pr_body.NO_UI, False)), ['缺失或为空：PR号'])
