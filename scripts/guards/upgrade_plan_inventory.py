#!/usr/bin/env python3
"""升级计划权威清单一致性检查。

禁止把「实施路线与优先级」中的 P0–P3 待实施概览，与「已纳入更新计划」明细
重复登记为独立任务。驾驶舱解析器会去重，本检查则在文档回潮时阻断 CI。

    python3 scripts/guards/upgrade_plan_inventory.py [--doc docs/system-upgrade-plan.md]

退出码：0 通过；1 存在重复或不一致；2 用法或文件错误。
不检查「已完成」证据（那是 doc_completion_guard.py 的职责），两者扫描口径一致：
只把带「状态：」的工作条目当任务，路线索引不得再写状态行。
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

import cockpit_v2  # noqa: E402

DEFAULT_DOC = ROOT / "docs" / "system-upgrade-plan.md"


def run(argv: list[str] | None = None, out=None, err=None) -> int:
    out = sys.stdout if out is None else out
    err = sys.stderr if err is None else err
    parser = argparse.ArgumentParser(description="升级计划权威清单一致性检查：禁止概览与明细重复计数。")
    parser.add_argument("--doc", default=str(DEFAULT_DOC), help="要检查的文档路径（默认 docs/system-upgrade-plan.md）")
    args = parser.parse_args(argv)
    path = Path(args.doc)
    if not path.is_file():
        print(f"升级计划清单检查：找不到文档 {path}", file=err)
        return 2
    text = path.read_text(encoding="utf-8")
    issues = cockpit_v2.upgrade_plan_inventory_issues(text)
    items = cockpit_v2._parse_upgrade_plan(text)
    if issues:
        print(f"升级计划清单检查：阻断。{path.name} 存在重复或不一致：", file=err)
        for issue in issues:
            print(f"  - {issue}", file=err)
        return 1
    print(f"升级计划清单检查：通过。权威条目 {len(items)} 条，无重复计数。", file=out)
    return 0


def main() -> int:
    return run(sys.argv[1:])


if __name__ == "__main__":
    sys.exit(main())
