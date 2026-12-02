#!/usr/bin/env python3
"""Local, desensitized weekly billing snapshot generator."""
from __future__ import annotations

import argparse
import json
import math
import os
import re
import sys
import tempfile
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal, ROUND_HALF_UP
from pathlib import Path

SCHEMA = "weekly_billing_snapshot_v1"
TZ_CN = timezone(timedelta(hours=8))
MAX_QUOTA_FILE_BYTES = 64 * 1024
MAX_MANUAL_FILE_BYTES = 256 * 1024
MAX_MANUAL_ENTRIES = 200
MAX_QUOTA_FILES = 100
MAX_QUOTA_ROWS = 500
MAX_WARNINGS = 50
FORBIDDEN_OUTPUT_NAMES = {"dashboard.html", "agents.md"}

TOP_LEVEL_FIELDS = {"currency", "monthly_budget_usd", "entries"}
ENTRY_FIELDS = {
    "provider",
    "plan",
    "kind",
    "week_spend_usd",
    "month_to_date_usd",
    "used_percent",
    "note",
}
REQUIRED_ENTRY_FIELDS = ("provider", "plan", "kind")
KINDS = {"api", "subscription", "token_plan"}
QUOTA_FIELDS = {"provider", "status", "used_percent", "reset_at", "collected_at"}
QUOTA_STATUSES = {"ok", "unconfigured", "unavailable", "stale"}

IDENTIFIER_RE = re.compile(r"^[a-z0-9][a-z0-9_.-]{0,31}$")
CURRENCY_RE = re.compile(r"^[A-Z]{3}$")
WEEK_RE = re.compile(r"^(\d{4})-W(\d{2})$")
DIGITS_RE = re.compile(r"\d{12,}")

SENSITIVE_WORDS = (
    "银行卡",
    "身份证",
    "证件号",
    "订单号",
    "保单",
    "余额",
    "伴侣",
)
SENSITIVE_PATTERNS = (
    re.compile(r"\bsk-", re.IGNORECASE),
    re.compile(r"ghp_", re.IGNORECASE),
    re.compile(r"github_pat_", re.IGNORECASE),
    re.compile(r"AKIA", re.IGNORECASE),
    re.compile(r"AIza", re.IGNORECASE),
    re.compile(r"\bBearer\s+[A-Za-z0-9._\-]+", re.IGNORECASE),
    re.compile(r"\b(?:api[_-]?key|key|token|password)\s*[:=]\s*\S", re.IGNORECASE),
)

TWO_PLACES = Decimal("0.01")
ONE_PLACE = Decimal("0.1")
HUNDRED = Decimal("100")

_MIN_COLLECTED_AT = datetime.min.replace(tzinfo=timezone.utc)


class BillingSnapshotError(Exception):
    def __init__(self, code: str, message: str) -> None:
        self.code = code
        self.message = message
        super().__init__(f"{code}: {message}")


def _add_warning(warnings: list[str], phrase: str) -> None:
    if phrase in warnings:
        return
    if len(warnings) < MAX_WARNINGS:
        warnings.append(phrase)


def quantize2(value: Decimal) -> Decimal:
    return value.quantize(TWO_PLACES, rounding=ROUND_HALF_UP)


def to_float(value: Decimal | None) -> float | None:
    if value is None:
        return None
    result = float(value)
    if result == 0.0:
        return 0.0
    return result


def check_finite_range(value, min_value: float, max_value: float) -> bool:
    if value is None:
        return True
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return False
    if not math.isfinite(value):
        return False
    return min_value <= value <= max_value


def contains_sensitive(text: str) -> bool:
    if DIGITS_RE.search(text):
        return True
    for pattern in SENSITIVE_PATTERNS:
        if pattern.search(text):
            return True
    for word in SENSITIVE_WORDS:
        if word in text:
            return True
    return False


def validate_entry_amount(value, index: int, field: str) -> Decimal | None:
    if value is None:
        return None
    if not check_finite_range(value, 0, 100000):
        raise BillingSnapshotError("E_ENTRY_AMOUNT_INVALID", f"entries[{index}] field={field}")
    return quantize2(Decimal(str(value)))


def validate_entry_percent(value, index: int) -> Decimal | None:
    if value is None:
        return None
    if not check_finite_range(value, 0, 100):
        raise BillingSnapshotError("E_ENTRY_PERCENT_INVALID", f"entries[{index}] field=used_percent")
    return quantize2(Decimal(str(value)))


def validate_entry_note(value, index: int) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise BillingSnapshotError("E_ENTRY_NOTE_INVALID", f"entries[{index}] field=note")
    if len(value) > 80:
        raise BillingSnapshotError("E_ENTRY_NOTE_TOO_LONG", f"entries[{index}] field=note reason=too_long")
    if value.strip() == "":
        return None
    if contains_sensitive(value):
        raise BillingSnapshotError("E_ENTRY_NOTE_SENSITIVE", f"entries[{index}] field=note reason=sensitive")
    return value


def validate_entry(entry, index: int) -> dict:
    if not isinstance(entry, dict):
        raise BillingSnapshotError("E_ENTRY_NOT_OBJECT", f"entries[{index}] must be object")

    extra = sorted(set(entry.keys()) - ENTRY_FIELDS)
    if extra:
        raise BillingSnapshotError(
            "E_ENTRY_EXTRA_FIELDS",
            f"entries[{index}] extra_fields={','.join(extra)}",
        )

    missing = sorted(set(REQUIRED_ENTRY_FIELDS) - set(entry.keys()))
    if missing:
        raise BillingSnapshotError(
            "E_ENTRY_MISSING_FIELDS",
            f"entries[{index}] missing_fields={','.join(missing)}",
        )

    provider = entry["provider"]
    if not isinstance(provider, str) or not IDENTIFIER_RE.fullmatch(provider):
        raise BillingSnapshotError("E_ENTRY_PROVIDER_INVALID", f"entries[{index}] field=provider")

    plan = entry["plan"]
    if not isinstance(plan, str) or not IDENTIFIER_RE.fullmatch(plan):
        raise BillingSnapshotError("E_ENTRY_PLAN_INVALID", f"entries[{index}] field=plan")

    kind = entry["kind"]
    if kind not in KINDS:
        raise BillingSnapshotError("E_ENTRY_KIND_INVALID", f"entries[{index}] field=kind")

    week_spend = validate_entry_amount(entry.get("week_spend_usd"), index, "week_spend_usd")
    month_to_date = validate_entry_amount(entry.get("month_to_date_usd"), index, "month_to_date_usd")
    used_percent = validate_entry_percent(entry.get("used_percent"), index)
    note = validate_entry_note(entry.get("note"), index)

    return {
        "provider": provider,
        "plan": plan,
        "kind": kind,
        "week_spend_usd": week_spend,
        "month_to_date_usd": month_to_date,
        "used_percent": used_percent,
        "note": note,
    }


def validate_budget(value) -> Decimal | None:
    if value is None:
        return None
    if not check_finite_range(value, 0, 100000):
        raise BillingSnapshotError("E_MANUAL_BUDGET_INVALID", "manual field=monthly_budget_usd")
    return quantize2(Decimal(str(value)))


def validate_manual(manual: dict) -> dict:
    if not isinstance(manual, dict):
        raise BillingSnapshotError("E_MANUAL_NOT_OBJECT", "manual must be object")

    extra = sorted(set(manual.keys()) - TOP_LEVEL_FIELDS)
    if extra:
        raise BillingSnapshotError(
            "E_MANUAL_EXTRA_FIELDS",
            f"manual extra_fields={','.join(extra)}",
        )

    currency_raw = manual.get("currency", "USD")
    if currency_raw is None:
        currency = "USD"
    elif isinstance(currency_raw, str):
        currency = currency_raw.strip().upper()
        if not CURRENCY_RE.fullmatch(currency):
            raise BillingSnapshotError("E_MANUAL_CURRENCY_INVALID", "manual field=currency")
    else:
        raise BillingSnapshotError("E_MANUAL_CURRENCY_INVALID", "manual field=currency")

    # Business convention: monthly_budget_usd defaults to 10 when absent.
    if "monthly_budget_usd" in manual:
        budget = validate_budget(manual["monthly_budget_usd"])
    else:
        budget = Decimal("10")

    entries_raw = manual.get("entries", [])
    if not isinstance(entries_raw, list):
        raise BillingSnapshotError("E_MANUAL_ENTRIES_INVALID", "manual field=entries")

    if len(entries_raw) > MAX_MANUAL_ENTRIES:
        raise BillingSnapshotError("E_TOO_MANY_ENTRIES", "manual field=entries")

    entries = []
    seen = set()
    for idx, item in enumerate(entries_raw):
        entry = validate_entry(item, idx)
        key = (entry["provider"], entry["plan"], entry["kind"])
        if key in seen:
            raise BillingSnapshotError("E_DUPLICATE_ENTRY", f"entries[{idx}] duplicate_entry")
        seen.add(key)
        entries.append(entry)

    return {
        "currency": currency,
        "monthly_budget_usd": budget,
        "entries": entries,
    }


def coerce_percent(value):
    if value is None:
        return None, True
    if not check_finite_range(value, 0, 100):
        return None, False
    return quantize2(Decimal(str(value))), True


def _parse_collected_at(value):
    if not isinstance(value, str):
        return _MIN_COLLECTED_AT
    text = value.strip()
    if not text:
        return _MIN_COLLECTED_AT
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return _MIN_COLLECTED_AT
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    try:
        return dt.astimezone(timezone.utc)
    except (ValueError, OverflowError):
        return _MIN_COLLECTED_AT


def normalize_quota_rows(quota_rows):
    warnings = []
    by_provider = {}
    collected_by_provider = {}

    for row in quota_rows:
        if not isinstance(row, dict):
            warnings.append("quota_row_invalid")
            continue

        clean = {}
        for key in QUOTA_FIELDS:
            if key in row:
                clean[key] = row[key]

        provider = clean.get("provider")
        if not isinstance(provider, str) or not IDENTIFIER_RE.fullmatch(provider):
            warnings.append("quota_row_invalid_provider")
            continue

        status = clean.get("status")
        if status not in QUOTA_STATUSES:
            status = None

        used_percent, ok = coerce_percent(clean.get("used_percent"))
        if not ok:
            warnings.append("quota_row_invalid_used_percent")

        reset_at = clean.get("reset_at") if isinstance(clean.get("reset_at"), str) else None
        collected_at = clean.get("collected_at") if isinstance(clean.get("collected_at"), str) else None

        candidate = {
            "provider": provider,
            "status": status,
            "used_percent": used_percent,
            "reset_at": reset_at,
            "collected_at": collected_at,
        }
        collected_ts = _parse_collected_at(collected_at)

        existing = by_provider.get(provider)
        if existing is None:
            by_provider[provider] = candidate
            collected_by_provider[provider] = collected_ts
        else:
            if "quota_provider_conflict" not in warnings:
                warnings.append("quota_provider_conflict")
            if collected_ts > collected_by_provider.get(provider, _MIN_COLLECTED_AT):
                by_provider[provider] = candidate
                collected_by_provider[provider] = collected_ts

    return by_provider, warnings


def parse_now_arg(value: str | None) -> datetime:
    if value is None:
        return datetime.now(TZ_CN)
    if not isinstance(value, str):
        raise BillingSnapshotError("E_NOW_INVALID", "invalid now")

    text = value.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(text)
    except ValueError as exc:
        raise BillingSnapshotError("E_NOW_INVALID", "invalid now") from exc

    if dt.tzinfo is None:
        return dt.replace(tzinfo=TZ_CN)
    return dt.astimezone(TZ_CN)


def normalize_now(now: datetime | None) -> datetime:
    if now is None:
        return datetime.now(TZ_CN)
    if isinstance(now, str):
        now = parse_now_arg(now)
    if not isinstance(now, datetime):
        raise BillingSnapshotError("E_NOW_INVALID", "invalid now")
    if now.tzinfo is None:
        return now.replace(tzinfo=TZ_CN)
    return now.astimezone(TZ_CN)


def parse_week_string(week: str | None):
    if week is None:
        return None
    if not isinstance(week, str):
        raise BillingSnapshotError("E_WEEK_INVALID", "invalid week")

    match = WEEK_RE.fullmatch(week.strip())
    if not match:
        raise BillingSnapshotError("E_WEEK_INVALID", "invalid week")

    year = int(match.group(1))
    week_num = int(match.group(2))
    try:
        date.fromisocalendar(year, week_num, 1)
    except ValueError as exc:
        raise BillingSnapshotError("E_WEEK_INVALID", "invalid week") from exc
    return year, week_num


def resolve_week(week: str | None, now: datetime):
    parsed = parse_week_string(week)
    if parsed is None:
        iso = now.isocalendar()
        year, week_num = iso[0], iso[1]
    else:
        year, week_num = parsed
    return f"{year:04d}-W{week_num:02d}", year, week_num


def week_date_range(year: int, week_num: int):
    start = date.fromisocalendar(year, week_num, 1)
    end = date.fromisocalendar(year, week_num, 7)
    return start.isoformat(), end.isoformat()


def build_totals(entries: list[dict], budget: Decimal | None) -> dict:
    week_values = [e["week_spend_usd"] for e in entries if e["week_spend_usd"] is not None]
    month_values = [e["month_to_date_usd"] for e in entries if e["month_to_date_usd"] is not None]
    api_month_values = [
        e["month_to_date_usd"]
        for e in entries
        if e.get("kind") == "api" and e["month_to_date_usd"] is not None
    ]

    week_total = quantize2(sum(week_values, Decimal("0"))) if week_values else None
    month_total = quantize2(sum(month_values, Decimal("0"))) if month_values else None
    api_month_total = quantize2(sum(api_month_values, Decimal("0"))) if api_month_values else None
    unknown_week_spend = sum(1 for e in entries if e["week_spend_usd"] is None)
    unknown_api_month = sum(
        1 for e in entries if e.get("kind") == "api" and e["month_to_date_usd"] is None
    )

    budget_used_percent = None
    over_budget = None
    if api_month_total is not None and budget is not None:
        over_budget = api_month_total > budget
        if budget > 0:
            budget_used_percent = (api_month_total / budget * HUNDRED).quantize(
                ONE_PLACE,
                rounding=ROUND_HALF_UP,
            )

    return {
        "week_spend_usd": to_float(week_total),
        "month_to_date_usd": to_float(month_total),
        "api_month_to_date_usd": to_float(api_month_total),
        "unknown_week_spend": unknown_week_spend,
        "unknown_api_month": unknown_api_month,
        "budget_used_percent": to_float(budget_used_percent),
        "over_budget": over_budget,
    }


def build_snapshot(manual: dict, quota_rows: list[dict], week: str | None = None, now: datetime | None = None) -> dict:
    manual_norm = validate_manual(manual)
    now = normalize_now(now)
    week_str, iso_year, iso_week = resolve_week(week, now)
    week_start, week_end = week_date_range(iso_year, iso_week)

    quota_by_provider, warnings = normalize_quota_rows(quota_rows or [])

    entries = []
    for entry in manual_norm["entries"]:
        provider = entry["provider"]
        quota = quota_by_provider.get(provider)

        used_percent = entry["used_percent"]
        quota_applied = False
        if used_percent is None and quota is not None and quota["used_percent"] is not None:
            used_percent = quota["used_percent"]
            quota_applied = True

        manual_optional = any(
            value is not None
            for value in (
                entry["week_spend_usd"],
                entry["month_to_date_usd"],
                entry["used_percent"],
                entry["note"],
            )
        )

        if quota_applied:
            source = "manual+quota_snapshot" if manual_optional else "quota_snapshot"
        else:
            source = "manual"

        entries.append(
            {
                "provider": provider,
                "plan": entry["plan"],
                "kind": entry["kind"],
                "week_spend_usd": entry["week_spend_usd"],
                "month_to_date_usd": entry["month_to_date_usd"],
                "used_percent": used_percent,
                "source": source,
                "status": "manual",
                "note": entry["note"],
            }
        )

    entries.sort(key=lambda item: (item["provider"], item["plan"], item["kind"]))
    totals = build_totals(entries, manual_norm["monthly_budget_usd"])

    entries_json = []
    for entry in entries:
        entries_json.append(
            {
                "provider": entry["provider"],
                "plan": entry["plan"],
                "kind": entry["kind"],
                "week_spend_usd": to_float(entry["week_spend_usd"]),
                "month_to_date_usd": to_float(entry["month_to_date_usd"]),
                "used_percent": to_float(entry["used_percent"]),
                "source": entry["source"],
                "status": entry["status"],
                "note": entry["note"],
            }
        )

    return {
        "schema": SCHEMA,
        "week": week_str,
        "week_start": week_start,
        "week_end": week_end,
        "generated_at": now.isoformat(timespec="seconds"),
        "currency": manual_norm["currency"],
        "monthly_budget_usd": to_float(manual_norm["monthly_budget_usd"]),
        "entries": entries_json,
        "totals": totals,
        "warnings": warnings,
    }


def render_markdown(snapshot: dict) -> str:
    start = date.fromisoformat(snapshot["week_start"])
    end = date.fromisoformat(snapshot["week_end"])
    title = (
        f"# 周账单快照 {snapshot['week']}"
        f"（{start.month:02d}-{start.day:02d} ~ {end.month:02d}-{end.day:02d}）"
    )

    lines = [title, ""]
    lines.append("| 供应商 | 计划 | 类型 | 本周 | 月累计 | 额度已用% | 来源 |")
    lines.append("| --- | --- | --- | --- | --- | --- | --- |")

    for entry in snapshot["entries"]:
        week = "未知" if entry["week_spend_usd"] is None else f"{entry['week_spend_usd']:.2f}"
        month = "未知" if entry["month_to_date_usd"] is None else f"{entry['month_to_date_usd']:.2f}"
        used = "未知" if entry["used_percent"] is None else f"{entry['used_percent']:.2f}"
        lines.append(
            f"| {entry['provider']} | {entry['plan']} | {entry['kind']} | {week} | {month} | {used} | {entry['source']} |"
        )

    totals = snapshot["totals"]
    currency = snapshot.get("currency", "USD")

    week_total = "未知" if totals["week_spend_usd"] is None else f"{totals['week_spend_usd']:.2f} {currency}"
    month_total = "未知" if totals["month_to_date_usd"] is None else f"{totals['month_to_date_usd']:.2f} {currency}"
    api_month_total = (
        "未知" if totals["api_month_to_date_usd"] is None else f"{totals['api_month_to_date_usd']:.2f} {currency}"
    )
    budget_percent = "未知" if totals["budget_used_percent"] is None else f"{totals['budget_used_percent']:.1f}%"

    if totals["over_budget"] is None:
        budget_status = "未知"
    elif totals["over_budget"]:
        budget_status = "已超"
    else:
        budget_status = "未超"

    lines.append("")
    lines.append(f"- 本周合计：{week_total}")
    lines.append(f"- 月累计合计：{month_total}")
    lines.append(f"- API 月累计（预算口径）：{api_month_total}")
    lines.append(f"- 未知本周条目数：{totals['unknown_week_spend']}")
    lines.append(f"- API 预算使用率：{budget_percent}")
    lines.append(f"- 预算状态：{budget_status}")
    lines.append("")
    lines.append("仅含脱敏聚合数字；不含密钥、卡号、余额明细或个人账单")
    return "\n".join(lines) + "\n"


def validate_output_paths(out_json: str, out_md: str) -> None:
    for path in (out_json, out_md):
        if Path(path).name.lower() in FORBIDDEN_OUTPUT_NAMES:
            raise BillingSnapshotError("E_OUTPUT_PATH_FORBIDDEN", "output path forbidden")
        if os.path.islink(path):
            raise BillingSnapshotError("E_OUTPUT_PATH_FORBIDDEN", "output path symlink")

    left = os.path.normcase(os.path.realpath(out_json))
    right = os.path.normcase(os.path.realpath(out_md))
    if left == right:
        raise BillingSnapshotError("E_OUTPUT_SAME", "output paths same")

    try:
        st_left = os.stat(out_json)
        st_right = os.stat(out_md)
    except OSError:
        pass
    else:
        if (st_left.st_dev, st_left.st_ino) == (st_right.st_dev, st_right.st_ino):
            raise BillingSnapshotError("E_OUTPUT_SAME", "output paths same")


def atomic_write(path: str, text: str) -> None:
    target = Path(path)
    if target.name.lower() in FORBIDDEN_OUTPUT_NAMES:
        raise BillingSnapshotError("E_OUTPUT_PATH_FORBIDDEN", "output path forbidden")
    if target.is_symlink():
        raise BillingSnapshotError("E_OUTPUT_PATH_FORBIDDEN", "output path symlink")

    target.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = None
    try:
        with tempfile.NamedTemporaryFile("w", encoding="utf-8", dir=target.parent, delete=False) as tmp:
            tmp_path = tmp.name
            tmp.write(text)
            tmp.flush()
            os.fsync(tmp.fileno())
        os.replace(tmp_path, target)
    except Exception:
        if tmp_path and os.path.exists(tmp_path):
            os.unlink(tmp_path)
        raise


def read_manual_file(path: str) -> dict:
    input_path = Path(path)
    if not input_path.is_file():
        raise BillingSnapshotError("E_INPUT_NOT_FOUND", "input not found")
    if input_path.stat().st_size > MAX_MANUAL_FILE_BYTES:
        raise BillingSnapshotError("E_INPUT_TOO_LARGE", "input too large")
    try:
        with input_path.open("r", encoding="utf-8") as handle:
            return json.load(handle)
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise BillingSnapshotError("E_INPUT_INVALID_JSON", "input invalid json") from exc


def load_quota_files(quota_dir: str):
    warnings = []
    rows = []

    quota_path = Path(quota_dir)
    if not quota_path.is_dir():
        raise BillingSnapshotError("E_QUOTA_DIR_NOT_FOUND", "quota dir not found")

    processed_files = 0
    for path in sorted(quota_path.glob("*.json"), key=lambda item: item.name):
        if processed_files >= MAX_QUOTA_FILES or len(rows) >= MAX_QUOTA_ROWS:
            _add_warning(warnings, "quota_limit_reached")
            break

        processed_files += 1
        try:
            if path.stat().st_size > MAX_QUOTA_FILE_BYTES:
                _add_warning(warnings, "quota_file_too_large")
                continue
        except OSError:
            _add_warning(warnings, "quota_file_unreadable")
            continue

        try:
            text = path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            _add_warning(warnings, "quota_file_unreadable")
            continue

        try:
            data = json.loads(text)
        except json.JSONDecodeError:
            _add_warning(warnings, "quota_file_invalid_json")
            continue

        if isinstance(data, dict):
            rows.append(data)
        elif isinstance(data, list):
            remaining = MAX_QUOTA_ROWS - len(rows)
            if remaining <= 0:
                _add_warning(warnings, "quota_limit_reached")
                break
            if len(data) > remaining:
                rows.extend(data[:remaining])
                _add_warning(warnings, "quota_limit_reached")
                break
            rows.extend(data)
        else:
            _add_warning(warnings, "quota_file_invalid_structure")

    return rows, warnings


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="weekly_billing_snapshot.py")
    parser.add_argument("--input", required=True)
    parser.add_argument("--quota-dir")
    parser.add_argument("--week")
    parser.add_argument("--now")
    parser.add_argument("--out-json", required=True, dest="out_json")
    parser.add_argument("--out-md", required=True, dest="out_md")
    parser.add_argument("--dry-run", action="store_true")
    return parser


def main(argv=None) -> int:
    parser = build_arg_parser()
    args = parser.parse_args(argv)

    try:
        validate_output_paths(args.out_json, args.out_md)
        now = parse_now_arg(args.now)
        manual = read_manual_file(args.input)

        quota_rows = []
        file_warnings = []
        if args.quota_dir:
            quota_rows, file_warnings = load_quota_files(args.quota_dir)

        snapshot = build_snapshot(manual, quota_rows, args.week, now)
        if file_warnings:
            snapshot["warnings"] = file_warnings + snapshot["warnings"]

        json_text = json.dumps(snapshot, ensure_ascii=False, indent=2)
        if args.dry_run:
            sys.stdout.write(json_text + "\n")
            return 0

        markdown_text = render_markdown(snapshot)
        atomic_write(args.out_json, json_text + "\n")
        atomic_write(args.out_md, markdown_text)
        return 0
    except BillingSnapshotError as exc:
        sys.stderr.write(f"{exc.code}: {exc.message}\n")
        return 2
    except OSError:
        sys.stderr.write("E_IO: io_error\n")
        return 1
    except Exception:
        sys.stderr.write("E_INTERNAL: internal_error\n")
        return 1


if __name__ == "__main__":
    sys.exit(main())
