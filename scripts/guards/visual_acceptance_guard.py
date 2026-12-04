#!/usr/bin/env python3
"""可视化验收门禁：前端或夹具改动后，必须有对应当前文件哈希的机器检查通过记录。

不在 GitHub Actions 里启动浏览器。改了页面后须在本地或 box 跑
`python3 ops/scripts/visual_accept.py`，把当次真实截图和记录一并提交。

机器检查通过不等于已验收：记录里把展示改动标成已验收时，必须同时有完整的
人工抽检结论（抽检人、时间、结论）。

退出码：0 通过；1 被阻断；2 用法或文件错误。
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

import visual_acceptance  # noqa: E402

DEFAULT_RECORD = ROOT / "docs" / "visual-acceptance" / "latest" / "record.json"


def frontend_inputs_changed(record: dict, root: Path = ROOT) -> list[str]:
    """当前被监视文件与记录哈希不一致的路径。"""
    current = visual_acceptance.list_watched_hashes(root)
    recorded = record.get("html_files") or {}
    stale = []
    for rel, meta in current.items():
        other = recorded.get(rel)
        if not other or other.get("sha256") != meta["sha256"]:
            stale.append(rel)
    return stale


def run(argv: list[str] | None = None, out=None, err=None) -> int:
    out = sys.stdout if out is None else out
    err = sys.stderr if err is None else err
    parser = argparse.ArgumentParser(description="可视化验收门禁：前端改动必须有匹配的真实截图记录")
    parser.add_argument("--record", default=str(DEFAULT_RECORD), help="要核对的 record.json")
    parser.add_argument(
        "--require-human-review",
        action="store_true",
        help="要求人工抽检已通过（仅在声称展示改动已验收时默认也会检查）",
    )
    args = parser.parse_args(argv)
    record_path = Path(args.record)
    if not record_path.is_file():
        print(
            "可视化验收门禁：阻断。找不到验收记录 "
            f"{record_path}。改了 dashboard.html / dashboard-legacy.html 或 "
            "tests/fixtures/visual-acceptance 后，须先运行 "
            "`python3 ops/scripts/visual_accept.py` 并提交当次截图与记录。",
            file=err,
        )
        return 1
    try:
        record = json.loads(record_path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        print(f"可视化验收门禁：记录不是合法 JSON：{exc}", file=err)
        return 2

    issues = visual_acceptance.validate_record(
        record,
        root=ROOT,
        record_dir=record_path.parent,
        require_current_hashes=True,
    )
    if args.require_human_review or record.get("display_change_accepted"):
        if not visual_acceptance.display_change_accepted(record):
            issues.append(
                "尚未完成人工抽检：没有人看过的截图不能单独当作已验收。"
                "请在记录的 human_review 中填写抽检人、时间和结论，并把 status 设为 pass。"
            )

    if issues:
        print(f"可视化验收门禁：阻断。{record_path} 未通过：", file=err)
        for issue in issues:
            print(f"  - {issue}", file=err)
        print(
            "修复方向：在本地或 box 重跑 `python3 ops/scripts/visual_accept.py`，"
            "确认机器检查通过后再提交记录与截图；若要声明已验收，还须补上人工抽检结论。",
            file=err,
        )
        return 1

    human = (record.get("human_review") or {}).get("status") or "pending"
    print(
        f"可视化验收门禁：通过。机器检查通过，记录与当前页面/夹具哈希一致；"
        f"人工抽检状态为 {human}（抽检未完成前不得把展示改动记成已验收）。",
        file=out,
    )
    return 0


def main() -> int:
    return run(sys.argv[1:])


if __name__ == "__main__":
    sys.exit(main())
