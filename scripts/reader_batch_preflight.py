"""Offline checks for a Jarvis Reader batch."""

import argparse
import json
import math
import re
from datetime import datetime
from pathlib import Path
from urllib.parse import urlsplit


SUBJECT = "[Jarvis-Reader-v2.1]"


RESEARCH_TEXT = ("id", "date", "title", "fact", "meaning", "condition", "source")
AI_FEED_BASE_FIELDS = ("id", "date", "title", "category", "summary", "source")

VERIFICATION_STATUSES = frozenset({
    "已证实",
    "部分证实",
    "待验证",
    "不可验证",
    "已证伪",
    "verified",
    "partially_verified",
    "pending_verification",
    "unverifiable",
    "falsified",
})

SOURCE_TIERS = frozenset({
    "一手公告",
    "机构研报",
    "二手转述",
    "未核实",
    "first_hand",
    "institutional",
    "second_hand",
    "unverified",
})

CHANGE_TYPES = frozenset({
    "新事实",
    "结论变更",
    "价格触发",
    "红线临近",
    "无变化",
    "new_fact",
    "conclusion_change",
    "price_trigger",
    "redline_near",
    "none",
})

FOOTNOTE_STATUSES = frozenset({
    "已被取代",
    "superseded",
    "历史脚注",
    "证据补充",
})

EARLY_SIGNAL_ACTIONS = frozenset({
    "只观察",
    "可以小仓试",
    "等证实再加",
    "observe_only",
    "small_trial",
    "wait_for_verification",
})

VERIFICATION_OPTIONAL_FIELDS = (
    "verification_status",
    "evidence_links",
    "verified_items",
    "unverified_items",
    "verification_metric",
    "verification_date",
    "falsification_line",
    "falsifies_id",
    "source_accuracy",
    "verified_at",
    "valid_until",
)

COMPOSITE_OPTIONAL_FIELDS = (
    "source_tier",
    "published_at",
    "original_date",
    "verified",
    "change_type",
    "active_conclusion",
    "conflict_resolution",
    "trigger_price",
    "invalidation_line",
    "next_check_date",
    "conclusion_history",
    "topic_key",
    "metric_key",
    "superseded_by",
    "footnotes",
)

CARD_OPTIONAL_FIELDS = frozenset(COMPOSITE_OPTIONAL_FIELDS + VERIFICATION_OPTIONAL_FIELDS)

EARLY_SIGNAL_FIELDS = frozenset({
    "source_research_type",
    "core_claim",
    "price_valuation_position",
    "independent_corroboration",
    "verification_metric",
    "verification_date",
    "falsification_condition",
    "action_tier",
    "trial_cap",
    "trial_deadline",
    "trial_falsification_line",
    "fundamental_floor",
    "source_accuracy",
})

RESEARCH_OPTIONAL_FIELDS = CARD_OPTIONAL_FIELDS | {"early_signal"}
RESEARCH_ALLOWED_FIELDS = frozenset(RESEARCH_TEXT) | {"companies"} | RESEARCH_OPTIONAL_FIELDS
AI_FEED_ALLOWED_FIELDS = frozenset(AI_FEED_BASE_FIELDS) | CARD_OPTIONAL_FIELDS

OPTIONAL_PAST_DATE_FIELDS = frozenset({"published_at", "original_date", "verified_at"})
OPTIONAL_TARGET_DATE_FIELDS = frozenset({"next_check_date", "verification_date", "valid_until"})
OPTIONAL_TEXT_FIELDS = frozenset({
    "active_conclusion",
    "conflict_resolution",
    "invalidation_line",
    "verification_metric",
    "falsification_line",
})


def utc_date(value):
    match = re.fullmatch(
        r"([0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2})"
        r"(?:[.,][0-9]+)?(?:Z|\+00:?00)", value
    )
    if not match:
        raise ValueError
    return datetime.strptime(match[1], "%Y-%m-%dT%H:%M:%S").date()


def parse_iso_day(value):
    if type(value) is not str or not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", value):
        raise ValueError
    return datetime.strptime(value, "%Y-%m-%d").date()


def is_safe_text(value):
    return (
        type(value) is str
        and bool(value.strip())
        and len(value) <= 1200
        and value.isprintable()
    )


def is_ident(value):
    return type(value) is str and bool(re.fullmatch(r"[a-zA-Z0-9_-]{1,80}", value))


def is_safe_url(value):
    if type(value) is not str or re.search(r'[\s\\<>"\x00-\x1f\x7f]', value):
        return False
    try:
        parts = urlsplit(value)
        port = parts.port
    except ValueError:
        return False
    return (
        parts.scheme in ("https", "http")
        and bool(parts.hostname)
        and parts.username is None
        and bool(re.fullmatch(r"[a-zA-Z0-9.-]+", parts.hostname))
        and port != 0
    )


def validate_evidence_links(value, field_path, errors):
    if type(value) is not list or len(value) > 20:
        errors.append(f"{field_path} 必须是长度不超过 20 的数组")
        return
    for idx, item in enumerate(value):
        item_path = f"{field_path}[{idx}]"
        if type(item) is str:
            if not is_safe_url(item):
                errors.append(f"{item_path} 必须是合法 http(s) URL")
        elif type(item) is dict:
            if item.keys() - {"url", "label"}:
                errors.append(f"{item_path} 含非法字段")
            if not is_safe_url(item.get("url")):
                errors.append(f"{item_path}.url 必须是合法 http(s) URL")
            if "label" in item and not is_safe_text(item["label"]):
                errors.append(f"{item_path}.label 必须是有效文本")
        else:
            errors.append(f"{item_path} 类型无效")


def validate_text_items(value, field_path, errors):
    if type(value) is str:
        if not is_safe_text(value):
            errors.append(f"{field_path} 必须是有效文本")
    elif type(value) is list:
        if len(value) > 20:
            errors.append(f"{field_path} 长度不能超过 20")
            return
        for idx, item in enumerate(value):
            if not is_safe_text(item):
                errors.append(f"{field_path}[{idx}] 必须是有效文本")
    else:
        errors.append(f"{field_path} 必须是文本或文本数组")


def validate_source_accuracy(value, field_path, errors):
    if type(value) is str:
        if not is_safe_text(value):
            errors.append(f"{field_path} 必须是有效文本")
    elif type(value) in (int, float):
        if not (math.isfinite(value) and 0 <= value <= 100):
            errors.append(f"{field_path} 数值必须在 0-100 之间")
    elif type(value) is dict:
        if value.keys() - {"rate", "correct", "total", "note"}:
            errors.append(f"{field_path} 含非法字段")
        if "rate" not in value:
            errors.append(f"{field_path}.rate 缺失")
        else:
            rate = value["rate"]
            if type(rate) in (int, float):
                if not (math.isfinite(rate) and 0 <= rate <= 100):
                    errors.append(f"{field_path}.rate 数值必须在 0-100 之间")
            elif not is_safe_text(rate):
                errors.append(f"{field_path}.rate 无效")
        correct = value.get("correct")
        total = value.get("total")
        correct_ok = True
        total_ok = True
        if "correct" in value:
            correct_ok = type(correct) is int and 0 <= correct <= 100000
            if not correct_ok:
                errors.append(f"{field_path}.correct 无效")
        if "total" in value:
            total_ok = type(total) is int and 0 <= total <= 100000
            if not total_ok:
                errors.append(f"{field_path}.total 无效")
        if "correct" in value and "total" in value and correct_ok and total_ok and correct > total:
            errors.append(f"{field_path}.correct 不能大于 total")
        if "note" in value and not is_safe_text(value["note"]):
            errors.append(f"{field_path}.note 必须是有效文本")
    else:
        errors.append(f"{field_path} 类型无效")


def validate_conclusion_history(value, field_path, cutoff, errors):
    if type(value) is not list or len(value) > 50:
        errors.append(f"{field_path} 必须是长度不超过 50 的数组")
        return
    for idx, item in enumerate(value):
        item_path = f"{field_path}[{idx}]"
        if type(item) is not dict:
            errors.append(f"{item_path} 必须是对象")
            continue
        if item.keys() - {"date", "conclusion", "previous", "reason", "source"}:
            errors.append(f"{item_path} 含非法字段")
        try:
            day = parse_iso_day(item.get("date"))
        except ValueError:
            errors.append(f"{item_path}.date 无效")
        else:
            if cutoff and day > cutoff:
                errors.append(f"{item_path}.date 晚于 as_of UTC 日期")
        if not is_safe_text(item.get("conclusion")):
            errors.append(f"{item_path}.conclusion 必须是有效文本")
        if "previous" in item and not is_safe_text(item["previous"]):
            errors.append(f"{item_path}.previous 必须是有效文本")
        if "reason" in item and not is_safe_text(item["reason"]):
            errors.append(f"{item_path}.reason 必须是有效文本")
        if "source" in item and not is_safe_url(item["source"]):
            errors.append(f"{item_path}.source 必须是合法 http(s) URL")


def validate_footnotes(value, field_path, cutoff, errors):
    if type(value) is not list or len(value) > 20:
        errors.append(f"{field_path} 必须是长度不超过 20 的数组")
        return
    for idx, item in enumerate(value):
        item_path = f"{field_path}[{idx}]"
        if type(item) is str:
            if not is_safe_text(item):
                errors.append(f"{item_path} 必须是有效文本")
            continue
        if type(item) is not dict:
            errors.append(f"{item_path} 必须是文本或对象")
            continue
        if item.keys() - {"note", "id", "date", "label", "source", "status"}:
            errors.append(f"{item_path} 含非法字段")
        if not is_safe_text(item.get("note")):
            errors.append(f"{item_path}.note 必须是有效文本")
        if "id" in item and not is_ident(item["id"]):
            errors.append(f"{item_path}.id 无效")
        if "date" in item:
            try:
                day = parse_iso_day(item["date"])
            except ValueError:
                errors.append(f"{item_path}.date 无效")
            else:
                if cutoff and day > cutoff:
                    errors.append(f"{item_path}.date 晚于 as_of UTC 日期")
        if "label" in item and not is_safe_text(item["label"]):
            errors.append(f"{item_path}.label 必须是有效文本")
        if "source" in item and not is_safe_url(item["source"]):
            errors.append(f"{item_path}.source 必须是合法 http(s) URL")
        if "status" in item and (type(item["status"]) is not str or item["status"] not in FOOTNOTE_STATUSES):
            errors.append(f"{item_path}.status 未在白名单中")


def validate_early_signal(value, field_path, errors):
    if type(value) is not dict:
        errors.append(f"{field_path} 必须是对象")
        return
    if value.keys() - EARLY_SIGNAL_FIELDS:
        errors.append(f"{field_path} 含非法字段")
    for key, item in value.items():
        if key not in EARLY_SIGNAL_FIELDS:
            continue
        sub_path = f"{field_path}.{key}"
        if key == "action_tier":
            if type(item) is not str or item not in EARLY_SIGNAL_ACTIONS:
                errors.append(f"{sub_path} 未在白名单中")
        elif key in ("verification_date", "trial_deadline"):
            try:
                parse_iso_day(item)
            except ValueError:
                errors.append(f"{sub_path} 无效")
        elif key == "source_accuracy":
            validate_source_accuracy(item, sub_path, errors)
        elif not is_safe_text(item):
            errors.append(f"{sub_path} 必须是有效文本")


def validate_card_optional_fields(row, path, cutoff, errors, allow_early_signal=False):
    if "published_at" in row and "original_date" in row and row["published_at"] != row["original_date"]:
        errors.append(f"{path}.published_at 与 original_date 冲突")
    if "source_tier" in row and row.get("verified") is True and row["source_tier"] in ("未核实", "unverified"):
        errors.append(f"{path}.verified 未核实来源不可标为已核")

    for key, value in row.items():
        if key not in CARD_OPTIONAL_FIELDS and not (allow_early_signal and key == "early_signal"):
            continue
        field_path = f"{path}.{key}"
        if key == "verification_status":
            if type(value) is not str or value not in VERIFICATION_STATUSES:
                errors.append(f"{field_path} 未在白名单中")
        elif key == "evidence_links":
            validate_evidence_links(value, field_path, errors)
        elif key in ("verified_items", "unverified_items"):
            validate_text_items(value, field_path, errors)
        elif key == "source_accuracy":
            validate_source_accuracy(value, field_path, errors)
        elif key == "source_tier":
            if type(value) is not str or value not in SOURCE_TIERS:
                errors.append(f"{field_path} 未在白名单中")
        elif key == "verified":
            if type(value) is not bool:
                errors.append(f"{field_path} 必须是布尔值")
        elif key == "change_type":
            if value is not None and (type(value) is not str or value not in CHANGE_TYPES):
                errors.append(f"{field_path} 未在白名单中")
        elif key == "trigger_price":
            if type(value) in (int, float):
                if not (math.isfinite(value) and abs(value) <= 10**15):
                    errors.append(f"{field_path} 数值无效")
            elif not is_safe_text(value):
                errors.append(f"{field_path} 必须是有效文本或有限数字")
        elif key == "conclusion_history":
            validate_conclusion_history(value, field_path, cutoff, errors)
        elif key == "footnotes":
            validate_footnotes(value, field_path, cutoff, errors)
        elif key in OPTIONAL_PAST_DATE_FIELDS:
            try:
                day = parse_iso_day(value)
            except ValueError:
                errors.append(f"{field_path} 无效")
            else:
                if cutoff and day > cutoff:
                    errors.append(f"{field_path} 晚于 as_of UTC 日期")
        elif key in OPTIONAL_TARGET_DATE_FIELDS:
            try:
                parse_iso_day(value)
            except ValueError:
                errors.append(f"{field_path} 无效")
        elif key in ("topic_key", "metric_key", "falsifies_id"):
            if not is_ident(value):
                errors.append(f"{field_path} 无效")
            elif key == "falsifies_id" and value == row.get("id"):
                errors.append(f"{field_path} 不能指向自身 id")
        elif key == "superseded_by":
            if not is_safe_text(value):
                errors.append(f"{field_path} 必须是有效文本")
            elif value == row.get("id"):
                errors.append(f"{field_path} 不能指向自身 id")
        elif key in OPTIONAL_TEXT_FIELDS:
            if not is_safe_text(value):
                errors.append(f"{field_path} 必须是有效文本")
        elif key == "early_signal":
            validate_early_signal(value, field_path, errors)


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
                    day = parse_iso_day(row["date"])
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
                if row.keys() - RESEARCH_ALLOWED_FIELDS:
                    errors.append(f"{path} 含非法字段")
                if not isinstance(row.get("companies"), list):
                    errors.append(f"{path}.companies 必须是数组")
                validate_card_optional_fields(row, path, cutoff, errors, allow_early_signal=True)
            elif section == "ai_feed":
                if row.keys() - AI_FEED_ALLOWED_FIELDS:
                    errors.append(f"{path} 含非法字段")
                validate_card_optional_fields(row, path, cutoff, errors, allow_early_signal=False)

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
