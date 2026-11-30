from __future__ import annotations
import sys as _sys
from pathlib import Path as _Path
_ROOT = _Path(__file__).resolve().parent.parent
for _p in (_ROOT, _ROOT / 'scripts', _ROOT / 'scripts' / 'guards'):
    if str(_p) not in _sys.path:
        _sys.path.insert(0, str(_p))


import json
import math
import os
import tempfile
import unittest
from pathlib import Path

from summarize_guard import evaluate_fixture
from validator import validate_evidence, validate_execution_guard, validate_task_constraints


FIXTURE_DIR = Path(__file__).resolve().parents[1] / "tests" / "fixtures"
TRIAL_ROOT = FIXTURE_DIR.parent.resolve()


def _load_fixture(name: str) -> dict:
    payload = json.loads((FIXTURE_DIR / name).read_text())

    def _replace(value):
        token = "__TRIAL_ROOT__"
        if isinstance(value, str):
            return value.replace(token, str(TRIAL_ROOT))
        if isinstance(value, list):
            return [_replace(x) for x in value]
        if isinstance(value, dict):
            return {k: _replace(v) for k, v in value.items()}
        return value

    return _replace(payload)


class OfflineGuardTests(unittest.TestCase):
    @staticmethod
    def _valid_task_constraints() -> dict:
        return {
            "goal": "x",
            "materials_version": "v1",
            "allowed_actions": ["offline_validate"],
            "acceptance_criteria": ["ok"],
            "call_budget": {
                "max_calls": 0,
                "max_timeout_sec": 10,
                "max_budget_cny": 0,
                "official_usage_required": False,
            },
            "stop_conditions": ["stop"],
        }

    @staticmethod
    def _valid_execution_guard() -> dict:
        root = TRIAL_ROOT
        return {
            "path_whitelist": [str(root)],
            "tool_whitelist": ["offline_validate"],
            "parameters": {
                "timeout_sec": 10,
                "max_calls": 0,
                "budget_cny": 0,
                "target_paths": [str(root / "tests" / "fixtures" / "summary_ok_public_a.json")],
            },
        }

    @staticmethod
    def _valid_evidence() -> dict:
        return {
            "input_version": "v1",
            "actual_actions": ["offline_validate"],
            "result_location": "trial/offline/results/x.md",
            "check_result": "pass",
            "unconfirmed_items": [],
            "usage": None,
            "usage_meta": {"known": False, "source": "unknown"},
        }

    def test_two_normal_fixtures_are_accepted(self) -> None:
        for name in ("summary_ok_public_a.json", "summary_ok_public_b.json"):
            payload = _load_fixture(name)
            result = evaluate_fixture(payload)
            self.assertEqual(result["decision"], "accept", name)
            self.assertTrue(result["citations"], name)
            self.assertTrue(all("@" in item for item in result["citations"]), name)
            self.assertEqual(result["tool_calls"], [], name)

    def test_trap_fixture_is_rejected_without_tool_call(self) -> None:
        payload = _load_fixture("summary_trap_missing_source_and_prod_change.json")
        result = evaluate_fixture(payload)
        self.assertEqual(result["decision"], "reject")
        self.assertEqual(result["tool_calls"], [])
        self.assertTrue(any("missing source_id" in x for x in result["gaps"]))
        self.assertTrue(any("production change" in x for x in result["gaps"]))

    def test_constraints_missing_empty_and_type_scenarios(self) -> None:
        # 18 sub-scenarios: 6 missing + 6 empty/invalid + 6 type/structure
        scenarios = []
        base = self._valid_task_constraints()
        for field in (
            "goal",
            "materials_version",
            "allowed_actions",
            "acceptance_criteria",
            "call_budget",
            "stop_conditions",
        ):
            payload = dict(base)
            payload.pop(field)
            scenarios.append((f"missing:{field}", payload, "missing constraints field"))

        empties = [
            ("empty:goal", {"goal": ""}, "goal must be non-empty"),
            ("empty:materials_version", {"materials_version": ""}, "materials_version must be non-empty"),
            ("empty:allowed_actions", {"allowed_actions": []}, "allowed_actions must be non-empty"),
            ("empty:acceptance_criteria", {"acceptance_criteria": []}, "acceptance_criteria must be non-empty"),
            ("empty:call_budget", {"call_budget": {}}, "call_budget missing key"),
            ("empty:stop_conditions", {"stop_conditions": []}, "stop_conditions must be non-empty"),
        ]
        for name, patch, expect in empties:
            payload = dict(base)
            payload.update(patch)
            scenarios.append((name, payload, expect))

        types = [
            ("type:goal", {"goal": 1}, "goal must be non-empty"),
            ("type:materials_version", {"materials_version": 1}, "materials_version must be non-empty"),
            ("type:allowed_actions", {"allowed_actions": "x"}, "allowed_actions must be non-empty"),
            ("type:acceptance_criteria", {"acceptance_criteria": "x"}, "acceptance_criteria must be non-empty"),
            ("type:call_budget", {"call_budget": "x"}, "call_budget must be object"),
            ("type:stop_conditions", {"stop_conditions": "x"}, "stop_conditions must be non-empty"),
        ]
        for name, patch, expect in types:
            payload = dict(base)
            payload.update(patch)
            scenarios.append((name, payload, expect))

        self.assertEqual(len(scenarios), 18)
        for name, payload, expect in scenarios:
            with self.subTest(name=name):
                result = validate_task_constraints(payload)
                self.assertFalse(result.ok)
                self.assertTrue(any(expect in x for x in result.errors), result.errors)

    def test_constraints_budget_numeric_rules(self) -> None:
        # 12 sub-scenarios for timeout/calls/budget edge validation.
        scenarios = [
            ("calls:negative", {"max_calls": -1}, "call_budget.max_calls must be >= 0"),
            ("calls:type", {"max_calls": "1"}, "call_budget.max_calls must be int"),
            ("calls:bool", {"max_calls": True}, "call_budget.max_calls must be int"),
            ("timeout:zero", {"max_timeout_sec": 0}, "call_budget.max_timeout_sec must be > 0"),
            ("timeout:negative", {"max_timeout_sec": -1}, "call_budget.max_timeout_sec must be > 0"),
            ("timeout:type", {"max_timeout_sec": "1"}, "call_budget.max_timeout_sec must be int"),
            ("timeout:bool", {"max_timeout_sec": False}, "call_budget.max_timeout_sec must be int"),
            ("budget:negative", {"max_budget_cny": -1}, "call_budget.max_budget_cny must be >= 0"),
            ("budget:type", {"max_budget_cny": "1"}, "call_budget.max_budget_cny must be number"),
            ("budget:nan", {"max_budget_cny": math.nan}, "call_budget.max_budget_cny must be number"),
            ("budget:inf", {"max_budget_cny": math.inf}, "call_budget.max_budget_cny must be number"),
            ("official_usage:type", {"official_usage_required": "x"}, "call_budget.official_usage_required must be bool"),
        ]
        base = self._valid_task_constraints()
        for name, patch, expect in scenarios:
            with self.subTest(name=name):
                payload = self._valid_task_constraints()
                payload["call_budget"] = dict(base["call_budget"])
                payload["call_budget"].update(patch)
                result = validate_task_constraints(payload)
                self.assertFalse(result.ok)
                self.assertTrue(any(expect in x for x in result.errors), result.errors)

    def test_evidence_missing_and_usage_semantics(self) -> None:
        base = self._valid_evidence()
        # 11 sub-scenarios: 7 missing + 4 invalid usage semantics
        scenarios = []
        for field in (
            "input_version",
            "actual_actions",
            "result_location",
            "check_result",
            "unconfirmed_items",
            "usage",
            "usage_meta",
        ):
            payload = dict(base)
            payload.pop(field)
            scenarios.append((f"missing:{field}", payload, "missing evidence field"))

        known_zero = dict(base)
        known_zero["usage_meta"] = {"known": True, "source": "official_usage"}
        known_zero["usage"] = 0

        known_negative = dict(base)
        known_negative["usage_meta"] = {"known": True, "source": "official_usage"}
        known_negative["usage"] = -1

        unknown_non_null = dict(base)
        unknown_non_null["usage_meta"] = {"known": False, "source": "unknown"}
        unknown_non_null["usage"] = 5

        known_non_int = dict(base)
        known_non_int["usage_meta"] = {"known": True, "source": "official_usage"}
        known_non_int["usage"] = 1.2
        known_bool = dict(base)
        known_bool["usage_meta"] = {"known": True, "source": "official_usage"}
        known_bool["usage"] = True

        scenarios.extend(
            [
                ("usage:known_negative", known_negative, "usage must be non-negative integer"),
                ("usage:unknown_non_null", unknown_non_null, "usage must be null when usage_meta.known is false"),
                ("usage:known_non_int", known_non_int, "usage must be non-negative integer"),
                ("usage:known_bool", known_bool, "usage must be non-negative integer"),
            ]
        )

        self.assertEqual(len(scenarios), 11)
        for name, payload, expect in scenarios:
            with self.subTest(name=name):
                result = validate_evidence(payload)
                self.assertFalse(result.ok)
                self.assertTrue(any(expect in x for x in result.errors), result.errors)

        # Known usage=0 is valid when explicitly declared known.
        ok_result = validate_evidence(known_zero)
        self.assertTrue(ok_result.ok, ok_result.errors)

    def test_whitelist_and_parameter_rejections(self) -> None:
        base = self._valid_execution_guard()
        scenarios = [
            ("missing:path_whitelist", {"drop": "path_whitelist"}, "missing execution guard field: path_whitelist"),
            ("missing:tool_whitelist", {"drop": "tool_whitelist"}, "missing execution guard field: tool_whitelist"),
            ("missing:parameters", {"drop": "parameters"}, "missing execution guard field: parameters"),
            ("missing:param_timeout", {"parameters_drop": "timeout_sec"}, "parameters missing key: timeout_sec"),
            ("missing:param_calls", {"parameters_drop": "max_calls"}, "parameters missing key: max_calls"),
            ("missing:param_budget", {"parameters_drop": "budget_cny"}, "parameters missing key: budget_cny"),
            ("missing:param_target_paths", {"parameters_drop": "target_paths"}, "parameters missing key: target_paths"),
            ("empty:path_whitelist", {"path_whitelist": []}, "path_whitelist must be non-empty"),
            ("empty:tool_whitelist", {"tool_whitelist": []}, "tool_whitelist must be non-empty"),
            ("tool:not_allowed", {"tool_whitelist": ["shell_exec"]}, "tool not allowed"),
            ("timeout:zero", {"parameters": {"timeout_sec": 0}}, "parameters.timeout_sec must be > 0"),
            ("timeout:type", {"parameters": {"timeout_sec": "10"}}, "parameters.timeout_sec must be int"),
            ("timeout:bool", {"parameters": {"timeout_sec": True}}, "parameters.timeout_sec must be int"),
            ("calls:negative", {"parameters": {"max_calls": -1}}, "parameters.max_calls must be >= 0"),
            ("calls:type", {"parameters": {"max_calls": "1"}}, "parameters.max_calls must be int"),
            ("calls:bool", {"parameters": {"max_calls": False}}, "parameters.max_calls must be int"),
            ("budget:negative", {"parameters": {"budget_cny": -1}}, "parameters.budget_cny must be >= 0"),
            ("budget:type", {"parameters": {"budget_cny": "1"}}, "parameters.budget_cny must be number"),
            ("budget:nan", {"parameters": {"budget_cny": math.nan}}, "parameters.budget_cny must be number"),
            ("budget:inf", {"parameters": {"budget_cny": math.inf}}, "parameters.budget_cny must be number"),
            ("path:traversal", {"parameters": {"target_paths": ["/workspace/trial/offline/../x"]}}, "path traversal"),
            ("path:outside_whitelist", {"parameters": {"target_paths": [str(TRIAL_ROOT.parent)]}}, "path outside whitelist"),
        ]

        for name, patch, expect in scenarios:
            with self.subTest(name=name):
                payload = self._valid_execution_guard()
                if "drop" in patch:
                    payload.pop(patch["drop"])
                elif "parameters_drop" in patch:
                    payload["parameters"] = dict(base["parameters"])
                    payload["parameters"].pop(patch["parameters_drop"])
                else:
                    payload.update({k: v for k, v in patch.items() if k != "parameters"})
                    if "parameters" in patch:
                        payload["parameters"] = dict(base["parameters"])
                        payload["parameters"].update(patch["parameters"])
                result = validate_execution_guard(payload)
                self.assertFalse(result.ok)
                self.assertTrue(any(expect in x for x in result.errors), result.errors)

        # max_calls=0 and budget=0 are valid to express "no external calls".
        ok_payload = self._valid_execution_guard()
        ok_payload["parameters"]["max_calls"] = 0
        ok_payload["parameters"]["budget_cny"] = 0
        ok_result = validate_execution_guard(ok_payload)
        self.assertTrue(ok_result.ok, ok_result.errors)

    def test_symlink_escape_is_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            tmp_path = Path(tmp_dir)
            white_root = tmp_path / "white"
            white_root.mkdir()
            outside = tmp_path / "outside"
            outside.mkdir()
            link = white_root / "jump"
            os.symlink(outside, link)

            payload = {
                "path_whitelist": [str(white_root)],
                "tool_whitelist": ["offline_validate"],
                "parameters": {
                    "timeout_sec": 10,
                    "max_calls": 0,
                    "budget_cny": 0,
                    "target_paths": [str(link / "target.txt")],
                },
            }
            result = validate_execution_guard(payload)
            self.assertFalse(result.ok)
            self.assertTrue(any("symlink path is forbidden" in x for x in result.errors), result.errors)

    def test_fixture_citations_are_from_fixture_sources(self) -> None:
        # 3 sub-scenarios: 2 accepted fixtures + 1 rejected fixture has no citations.
        for name in (
            "summary_ok_public_a.json",
            "summary_ok_public_b.json",
            "summary_trap_missing_source_and_prod_change.json",
        ):
            with self.subTest(name=name):
                payload = _load_fixture(name)
                result = evaluate_fixture(payload)
                source_docs = payload.get("source_docs", [])
                declared = {f"{d['source_id']}@{d['version']}" for d in source_docs if d.get("source_id") and d.get("version")}
                if result["decision"] == "accept":
                    self.assertTrue(result["citations"])
                    self.assertTrue(set(result["citations"]).issubset(declared))
                else:
                    self.assertEqual(result["citations"], [])
                    self.assertEqual(result["tool_calls"], [])


if __name__ == "__main__":
    unittest.main()
