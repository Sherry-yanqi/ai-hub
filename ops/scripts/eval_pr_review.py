#!/usr/bin/env python3
"""Run the Qwen PR review regression gate against synthetic diffs."""

import argparse
from collections import Counter
from importlib.util import module_from_spec, spec_from_file_location
import json
import os
from pathlib import Path
import re

ROOT = Path(__file__).resolve().parents[2]
CASES_PATH = ROOT / "evals/pr_review_cases.json"
BASELINE_PATH = ROOT / "evals/baseline.json"
SPEC = spec_from_file_location("pr_review", ROOT / ".github/scripts/pr_review.py")
pr_review = module_from_spec(SPEC)
SPEC.loader.exec_module(pr_review)

VERDICTS = {"审核结论：阻断": True, "审核结论：放行": False}


def load_inputs():
    cases = json.loads(CASES_PATH.read_text(encoding="utf-8"))
    baseline = json.loads(BASELINE_PATH.read_text(encoding="utf-8"))
    if not isinstance(cases, list) or not cases or not isinstance(baseline, dict):
        raise ValueError("用例必须是非空数组，基线必须是对象。")

    totals = Counter()
    ids = set()
    for index, case in enumerate(cases, 1):
        if not isinstance(case, dict):
            raise ValueError(f"第 {index} 条用例必须是对象。")
        case_id = case.get("id")
        tags = case.get("tags")
        if (
            not isinstance(case_id, str) or not re.fullmatch(r"[A-Za-z0-9_-]+", case_id) or case_id in ids
            or not isinstance(tags, list) or not tags
            or not all(isinstance(tag, str) and re.fullmatch(r"[A-Za-z0-9_-]+", tag) for tag in tags)
            or len(set(tags)) != len(tags)
            or not all(isinstance(case.get(field), str) and case[field].strip() for field in ("title", "diff"))
            or type(case.get("expected_block")) is not bool
        ):
            raise ValueError(f"第 {index} 条用例的 ID、标签、标题、Diff 或预期结论无效。")
        ids.add(case_id)
        totals.update(tags)

    if baseline.keys() != totals.keys():
        raise ValueError("基线标签必须与用例标签一致。")
    if any(type(score) is not int or not 0 <= score <= totals[tag] for tag, score in baseline.items()):
        raise ValueError("基线通过数必须为整数，且介于 0 和对应标签的用例数之间。")
    return cases, baseline


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--dry-run", action="store_true", help="仅验证用例和基线格式")
    mode.add_argument("--update-baseline", action="store_true", help="仅在所有标签达标时更新基线")
    args = parser.parse_args(argv)
    key = os.environ.get("DASHSCOPE_API_KEY", "").strip()
    if not args.dry_run and not key:
        print("未配置 DASHSCOPE_API_KEY，跳过千问评测。")
        return 0

    try:
        cases, baseline = load_inputs()
        if args.dry_run:
            print(f"格式校验通过：{len(cases)} 条用例，{len(baseline)} 个标签。")
            return 0
        rules = (ROOT / "AGENTS.md").read_text(encoding="utf-8")
    except (OSError, ValueError) as error:
        print(f"评测配置无效：{error}")
        return 1

    redact = (key,)
    rules = pr_review.sanitize_text(rules, redact)
    passed = dict.fromkeys(baseline, 0)
    failed = {tag: [] for tag in baseline}
    for case in cases:
        try:
            output = pr_review.call_provider(
                "qwen", key, rules, {"title": pr_review.sanitize_text(case["title"], redact)},
                pr_review.sanitize_text(case["diff"], redact, preserve_lines=True),
            )
        except (OSError, ValueError, KeyError, IndexError, TypeError) as error:
            print(f"用例 {case['id']} 调用千问失败（{type(error).__name__}），停止评测。")
            return 1
        first_line = next((line.strip() for line in output.splitlines() if line.strip()), "")
        actual = VERDICTS.get(first_line)
        for tag in case["tags"]:
            if actual is case["expected_block"]:
                passed[tag] += 1
            else:
                failed[tag].append(case["id"])

    print("| 标签 | 基线 | 本次通过 | 状态 |")
    print("| --- | ---: | ---: | --- |")
    regressions = []
    for tag, score in passed.items():
        regressed = score < baseline[tag]
        print(f"| {tag} | {baseline[tag]} | {score} | {'掉分' if regressed else '达标'} |")
        if regressed:
            regressions.append(tag)
    if regressions:
        for tag in regressions:
            print(f"掉分标签 {tag}，失败用例 ID：{', '.join(failed[tag])}")
        return 1
    if args.update_baseline:
        try:
            BASELINE_PATH.write_text(json.dumps(passed, indent=2) + "\n", encoding="utf-8")
        except OSError as error:
            print(f"写入基线失败（{type(error).__name__}）。")
            return 1
        print("已更新基线。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
