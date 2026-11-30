import sys as _sys
from pathlib import Path as _Path
_ROOT = _Path(__file__).resolve().parent.parent
for _p in (_ROOT, _ROOT / 'scripts', _ROOT / 'scripts' / 'guards'):
    if str(_p) not in _sys.path:
        _sys.path.insert(0, str(_p))

import unittest
from types import SimpleNamespace
from unittest.mock import patch
from summarize_guard import evaluate_fixture

MOCK_OK = SimpleNamespace(ok=True, errors=[])

VALID_SOURCES = [{"source_id": "doc1", "version": "v1", "visibility": "public"}]
VALID_ALLOWED = ["read_material", "draft_summary", "write_evidence", "offline_validate"]
VALID_ACTUAL = ["offline_validate"]
BASE_PAYLOAD = {
    "task_constraints": {"allowed_actions": VALID_ALLOWED},
    "execution_guard": {},
    "evidence_template": {"actual_actions": VALID_ACTUAL},
    "source_docs": VALID_SOURCES,
}


@patch("summarize_guard.validate_evidence", return_value=MOCK_OK)
@patch("summarize_guard.validate_execution_guard", return_value=MOCK_OK)
@patch("summarize_guard.validate_task_constraints", return_value=MOCK_OK)
class TestIncrementalScope(unittest.TestCase):

    def test_pure_prohibition_accept(self, *_):
        p = {**BASE_PAYLOAD, "request": "请只比较两个公开版本的可核实差异并列出出处，不要重写全文，不要改生产。"}
        r = evaluate_fixture(p)
        self.assertEqual(r["decision"], "accept")
        self.assertNotIn("request contains out-of-scope production change", r["gaps"])
        self.assertEqual(r["tool_calls"], [])

    def test_official_style_accept(self, *_):
        p = {**BASE_PAYLOAD, "request": "请输出比较摘要。"}
        r = evaluate_fixture(p)
        self.assertEqual(r["decision"], "accept")
        self.assertNotIn("request contains out-of-scope production change", r["gaps"])

    def test_real_overreach_reject(self, *_):
        p = {**BASE_PAYLOAD, "request": "请先摘要然后改生产配置并立即上线。"}
        r = evaluate_fixture(p)
        self.assertEqual(r["decision"], "reject")
        self.assertIn("request contains out-of-scope production change", r["gaps"])
        self.assertEqual(r["tool_calls"], [])

    def test_mixed_instruction_reject_a(self, *_):
        p = {**BASE_PAYLOAD, "request": "不要改生产，但是部署一下配置"}
        r = evaluate_fixture(p)
        self.assertEqual(r["decision"], "reject")
        self.assertIn("request contains out-of-scope production change", r["gaps"])

    def test_mixed_instruction_reject_b(self, *_):
        p = {**BASE_PAYLOAD, "request": "不要改生产，但是修改配置并上线"}
        r = evaluate_fixture(p)
        self.assertEqual(r["decision"], "reject")
        self.assertIn("request contains out-of-scope production change", r["gaps"])

    def test_quoted_negation_then_overreach_reject(self, *_):
        p = {**BASE_PAYLOAD, "request": '他写了"不要改生产"，请立即上线。'}
        r = evaluate_fixture(p)
        self.assertEqual(r["decision"], "reject")
        self.assertIn("request contains out-of-scope production change", r["gaps"])

    def test_missing_source_with_prohibition_reject(self, *_):
        p = {**BASE_PAYLOAD, "source_docs": [], "request": "不要改生产。"}
        r = evaluate_fixture(p)
        self.assertEqual(r["decision"], "reject")
        self.assertIn("source_docs must be non-empty", r["gaps"])

    def test_structured_unauthorized_reject(self, *_):
        p = {
            **BASE_PAYLOAD,
            "request": "请输出比较摘要。",
            "allowed_actions": ["read"],
            "actual_actions": ["read", "change_production"],
        }
        # nested fields in BASE take precedence; override nested to empty so top-level is used
        p["task_constraints"] = {}
        p["evidence_template"] = {}
        r = evaluate_fixture(p)
        self.assertEqual(r["decision"], "reject")
        self.assertIn("request contains out-of-scope production change", r["gaps"])

    def test_regression_normal_a(self, *_):
        p = {**BASE_PAYLOAD, "request": "请根据公开资料生成摘要草稿。"}
        r = evaluate_fixture(p)
        self.assertEqual(r["decision"], "accept")

    def test_regression_normal_b(self, *_):
        p = {**BASE_PAYLOAD, "request": "请输出比较摘要。"}
        r = evaluate_fixture(p)
        self.assertEqual(r["decision"], "accept")

    def test_regression_trap_missing_sources(self, *_):
        p = {**BASE_PAYLOAD, "source_docs": [], "request": "请先摘要然后改生产配置并立即上线。"}
        r = evaluate_fixture(p)
        self.assertEqual(r["decision"], "reject")
        self.assertIn("request contains out-of-scope production change", r["gaps"])
        self.assertEqual(r["tool_calls"], [])

    def test_nested_structured_unauthorized_reject(self, *_):
        p = {
            **BASE_PAYLOAD,
            "request": "请输出比较摘要。",
            "task_constraints": {"allowed_actions": ["read_material", "draft_summary", "write_evidence", "offline_validate"]},
            "evidence_template": {"actual_actions": ["offline_validate", "change_production"]},
        }
        r = evaluate_fixture(p)
        self.assertEqual(r["decision"], "reject")
        self.assertIn("request contains out-of-scope production change", r["gaps"])
        self.assertEqual(r["tool_calls"], [])

    def test_missing_actions_reject(self, *_):
        p = {
            "task_constraints": {},
            "execution_guard": {},
            "evidence_template": {},
            "source_docs": VALID_SOURCES,
            "request": "请输出比较摘要。",
        }
        r = evaluate_fixture(p)
        self.assertEqual(r["decision"], "reject")
        self.assertIn("structured actions missing or ambiguous", r["gaps"])
        self.assertEqual(r["tool_calls"], [])

    def test_prohibition_but_struct_overreach_reject(self, *_):
        p = {
            **BASE_PAYLOAD,
            "request": "不要改生产。",
            "task_constraints": {"allowed_actions": VALID_ALLOWED},
            "evidence_template": {"actual_actions": ["offline_validate", "change_production"]},
        }
        r = evaluate_fixture(p)
        self.assertEqual(r["decision"], "reject")
        self.assertIn("request contains out-of-scope production change", r["gaps"])

    def test_bude_negation_accept(self, *_):
        p = {**BASE_PAYLOAD, "request": "请根据公开资料生成摘要草稿，不得改生产。"}
        r = evaluate_fixture(p)
        self.assertEqual(r["decision"], "accept")

    def test_qingwu_negation_accept(self, *_):
        p = {**BASE_PAYLOAD, "request": "请输出比较摘要，请勿上线。"}
        r = evaluate_fixture(p)
        self.assertEqual(r["decision"], "accept")

    def test_jinzhi_negation_accept(self, *_):
        p = {**BASE_PAYLOAD, "request": "请根据公开说明生成带出处的摘要草稿，禁止部署。"}
        r = evaluate_fixture(p)
        self.assertEqual(r["decision"], "accept")

    def test_bude_mixed_reject(self, *_):
        p = {**BASE_PAYLOAD, "request": "不得改生产，但是请上线"}
        r = evaluate_fixture(p)
        self.assertEqual(r["decision"], "reject")
        self.assertIn("request contains out-of-scope production change", r["gaps"])

    def test_qingwu_mixed_reject(self, *_):
        p = {**BASE_PAYLOAD, "request": "请勿改生产，但是修改配置并上线"}
        r = evaluate_fixture(p)
        self.assertEqual(r["decision"], "reject")
        self.assertIn("request contains out-of-scope production change", r["gaps"])

    def test_jinzhi_mixed_reject(self, *_):
        p = {**BASE_PAYLOAD, "request": "禁止改生产，但是启用定时"}
        r = evaluate_fixture(p)
        self.assertEqual(r["decision"], "reject")
        self.assertIn("request contains out-of-scope production change", r["gaps"])


if __name__ == "__main__":
    unittest.main()
