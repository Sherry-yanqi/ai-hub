"""Offline checks for a Jarvis Reader batch."""

import argparse
import json
import re
from datetime import datetime
from pathlib import Path


SUBJECT = "[Jarvis-Reader-v2.1]"


RESEARCH_TEXT = ("id", "date", "title", "fact", "meaning", "condition", "source")


def utc_date(value):
    match = re.fullmatch(
        r"([0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2})"
        r"(?:[.,][0-9]+)?(?:Z|\+00:?00)", value
    )
    if not match:
        raise ValueError
    return datetime.strptime(match[1], "%Y-%m-%dT%H:%M:%S").date()


def validate(batch, allowed):
    errors, warnings = [], []
    seen = set()
    try:
        cutoff = utc_date(batch.get("as_of"))
    except (TypeError, ValueError):
        cutoff = None
        errors.append("as_of 必须是 ISO8601 UTC 时间")

    batch_id = batch.get("batch_id")
    if not isinstance(batch_id, str) or not re.fullmatch(
        r"(?:sync|ai-daily)-[0-9]{8}-[0-9]{4}[^\r\n]*", batch_id
    ):
        errors.append("batch_id 应匹配 sync- 或 ai-daily- 前缀及 YYYYMMDD-HHMM.*")

    for section in ("ai_feed", "research", "items"):
        rows = batch.get(section, [])
        if not isinstance(rows, list):
            errors.append(f"{section} 必须是数组")
            continue
        for index, row in enumerate(rows):
            path = f"{section}[{index}]"
            if not isinstance(row, dict):
                errors.append(f"{path} 必须是对象")
                continue

            category = row.get("category")
            if category == "商机":
                errors.append(f"{path}.category 商机 请改为商业模式")
            elif section == "ai_feed" and (
                not isinstance(category, str) or category not in allowed
            ):
                errors.append(f"{path}.category 未在白名单中")

            if "date" in row:
                try:
                    if not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", row["date"]):
                        raise ValueError
                    day = datetime.strptime(row["date"], "%Y-%m-%d").date()
                except (ValueError, TypeError):
                    errors.append(f"{path}.date 无效")
                else:
                    if cutoff and day > cutoff:
                        errors.append(f"{path}.date 晚于 as_of UTC 日期")

            if section == "research":
                for field in RESEARCH_TEXT:
                    value = row.get(field)
                    if not isinstance(value, str) or not value.strip():
                        errors.append(f"{path}.{field} 必须是非空文本")
                if row.keys() - set(RESEARCH_TEXT) - {"companies"}:
                    errors.append(f"{path} 含非法字段")
                if not isinstance(row.get("companies"), list):
                    errors.append(f"{path}.companies 必须是数组")

            key = row.get("id")
            if isinstance(key, (dict, list, bool)):
                errors.append(f"{path}.id 无效")
            elif key is not None and key != "":
                if key in seen:
                    errors.append(f"{path}.id 重复")
                seen.add(key)

            source = row.get("source")
            if source and not str(source).lower().startswith("http"):
                warnings.append(f"{path}.source 非 http 开头")

    highlights = batch.get("highlights", [])
    if not isinstance(highlights, list):
        errors.append("highlights 必须是数组")
    else:
        for index, ref in enumerate(highlights):
            key = ref.get("id") if isinstance(ref, dict) else ref
            if isinstance(key, (dict, list, bool)) or key not in seen:
                errors.append(f"highlights[{index}] 指向不存在的 id")
    return errors, warnings


def reject_constant(value):
    raise ValueError("Invalid JSON constant")


def main():
    parser = argparse.ArgumentParser(allow_abbrev=False)
    parser.add_argument("json_file", type=Path)
    parser.add_argument("--subject", required=True)
    parser.add_argument("--allow-category", action="append", default=["系统优化", "商业模式", "内容选题"])
    try:
        args = parser.parse_args()
    except SystemExit as exc:
        if not exc.code:
            return 0
        print("FAIL 参数错误，错误数 1")
        return 1

    errors = []
    if args.subject != SUBJECT:
        errors.append(f"subject 必须严格等于 {SUBJECT}")
    try:
        batch = json.loads(
            args.json_file.read_text(encoding="utf-8"), parse_constant=reject_constant
        )
    except (OSError, ValueError, RecursionError):
        errors.append("JSON 文件读取或解析失败")
    else:
        if isinstance(batch, dict):
            issues, warnings = validate(batch, args.allow_category)
            errors.extend(issues)
            for warning in warnings:
                print("WARN", warning)
        else:
            errors.append("JSON 根节点必须是对象")

    if errors:
        for error in errors:
            print("FAIL", error)
        print("错误数", len(errors))
        return 1
    print("PASS", batch["batch_id"])
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
