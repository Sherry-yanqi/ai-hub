"""CLI: import an official (or unverified generic) bill file into a local ledger."""
from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

from .official_import import OfficialSourceNotVerified, import_official_file
from .reconcile import append_official_rows, assert_not_inside_repo

# Documented host path; CLI still requires --ledger or BOOKKEEPING_LEDGER.
DOCUMENTED_VAULT_LEDGER = "/home/" + "<user>" + "/vault/ledger/personal_official.jsonl"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="导入官方账单并写入本地账本（无截图/OCR）")
    parser.add_argument("--source", required=True, help="wechat 或 unverified_generic；alipay 会被拒绝")
    parser.add_argument("--input", required=True, type=Path, help="官方导出文件（csv/xlsx/zip，不支持 xls）")
    parser.add_argument(
        "--ledger",
        type=Path,
        default=None,
        help=f"本地账本 JSONL，必须在仓库外。也可设环境变量 BOOKKEEPING_LEDGER。约定路径：{DOCUMENTED_VAULT_LEDGER}",
    )
    parser.add_argument("--window-minutes", type=int, required=True, help="去重时间窗，必须显式填写")
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args(argv)

    ledger = args.ledger or Path(os.environ.get("BOOKKEEPING_LEDGER", ""))
    if not str(ledger):
        print("error: ledger_required (pass --ledger or set BOOKKEEPING_LEDGER)", file=sys.stderr)
        return 2
    if not args.input.is_file():
        print("error: input_not_found", file=sys.stderr)
        return 2
    try:
        assert_not_inside_repo(ledger)
        rows = import_official_file(args.input, args.source)
        if args.dry_run:
            print(f"parsed={len(rows)} dry_run=1")
            return 0
        result = append_official_rows(ledger, rows, window_minutes=args.window_minutes)
    except OfficialSourceNotVerified as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    except ValueError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    print(
        "added={added} skipped_duplicates={skipped_duplicates} total_incoming={total_incoming}".format(
            **result
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
