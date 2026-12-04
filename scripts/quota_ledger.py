#!/usr/bin/env python3
"""订阅余量统一账本。"""

import argparse
import json
import math
import os
import re
import sys
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

_MODULE_DIR = Path(__file__).resolve().parent
_REPO_ROOT = _MODULE_DIR.parent
for _p in (str(_REPO_ROOT), str(_MODULE_DIR)):
    if _p not in sys.path:
        sys.path.insert(0, _p)


def _load_quota_observer():
    try:
        import scripts.quota_observer as quota_observer
        return quota_observer
    except Exception:
        pass
    try:
        from . import quota_observer as quota_observer
        return quota_observer
    except Exception:
        pass
    try:
        import quota_observer as quota_observer
        return quota_observer
    except Exception:
        class _MissingQuotaObserver:
            @staticmethod
            def default_deepseek_query(api_key):
                raise RuntimeError("unavailable")
        return _MissingQuotaObserver()


quota_observer = _load_quota_observer()

SCHEMA = "quota_ledger_v1"
LEDGER_FILENAME = "quota_ledger.json"
STALE_AFTER = timedelta(days=7)
LOW_REMAINING_PERCENT = 20
MAX_FILE_BYTES = 64 * 1024

PROVIDERS = (
    ("muse", "Muse"),
    ("antigravity", "反重力 Antigravity"),
    ("gemini_web", "Gemini 网页（免费版）"),
    ("gemini_subscription", "Gemini 订阅"),
    ("deepseek", "DeepSeek"),
    ("qwen_token_plan", "千问 Token Plan"),
    ("chatgpt", "ChatGPT 订阅"),
)
PROVIDER_IDS = tuple(provider_id for provider_id, _ in PROVIDERS)
PROVIDER_NAMES = dict(PROVIDERS)

SOURCES = ("official_api", "web_snapshot", "manual")
SOURCE_LABELS = {
    "official_api": "官方接口",
    "web_snapshot": "网页快照",
    "manual": "人工",
}

_TEXT_RE = re.compile(r"^[\w .,%¥$€£+-]{1,32}$")
_SECRET_RE = re.compile(r"sk-|bearer|cookie|api[_\- ]?key|traceback", re.IGNORECASE)


def _utc_now():
    return datetime.now(timezone.utc)


def _to_aware(value, *, allow_naive=False):
    if isinstance(value, datetime):
        dt = value
    elif isinstance(value, str):
        text = value.strip()
        if not text:
            return None
        if text.endswith(("Z", "z")):
            text = text[:-1] + "+00:00"
        try:
            dt = datetime.fromisoformat(text)
        except ValueError:
            return None
    else:
        return None

    if dt.tzinfo is None:
        if allow_naive:
            return dt.replace(tzinfo=timezone.utc)
        return None
    return dt


def _clean_text(value):
    if not isinstance(value, str):
        return None
    text = value.strip()
    if not text or len(text) > 32:
        return None
    if not _TEXT_RE.match(text):
        return None
    if "/" in text or "\\" in text:
        return None
    if _SECRET_RE.search(text):
        return None
    return text


def _clean_number(value, *, maximum=None):
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        if not math.isfinite(value):
            return None
        if value < 0:
            return None
        if maximum is not None and value > maximum:
            return None
        return float(value)
    return None


def _validate_text(value, field):
    if value is None:
        return None
    cleaned = _clean_text(value)
    if cleaned is None:
        raise ValueError(f"{field} 无效")
    return cleaned


def _validate_number(value, field, *, maximum=None):
    if value is None:
        return None
    cleaned = _clean_number(value, maximum=maximum)
    if cleaned is None:
        raise ValueError(f"{field} 无效")
    return cleaned


def _validate_datetime(value, field, *, required=False):
    if value is None:
        if required:
            raise ValueError(f"{field} 无效")
        return None
    parsed = _to_aware(value)
    if parsed is None:
        raise ValueError(f"{field} 无效")
    return parsed


def _empty_entry(provider):
    return {
        "provider": provider,
        "name": PROVIDER_NAMES[provider],
        "plan": None,
        "used_percent": None,
        "balance": None,
        "unit": None,
        "reset_at": None,
        "source": None,
        "observed_at": None,
    }


def _empty_ledger():
    return {"schema": SCHEMA, "entries": [_empty_entry(provider) for provider in PROVIDER_IDS]}


def load_ledger(directory):
    try:
        path = Path(directory) / LEDGER_FILENAME
        if not path.exists():
            return _empty_ledger()
        if path.is_symlink():
            return _empty_ledger()
        if path.stat().st_size > MAX_FILE_BYTES:
            return _empty_ledger()
        raw = json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return _empty_ledger()

    if not isinstance(raw, dict) or raw.get("schema") != SCHEMA:
        return _empty_ledger()
    entries_raw = raw.get("entries")
    if not isinstance(entries_raw, list):
        return _empty_ledger()

    raw_by_provider = {}
    for item in entries_raw:
        if not isinstance(item, dict):
            continue
        provider = item.get("provider")
        if provider in PROVIDER_IDS:
            raw_by_provider[provider] = item

    entries = []
    for provider, name in PROVIDERS:
        entry = _empty_entry(provider)
        raw_entry = raw_by_provider.get(provider)
        if isinstance(raw_entry, dict):
            entry["plan"] = _clean_text(raw_entry.get("plan"))
            entry["used_percent"] = _clean_number(raw_entry.get("used_percent"), maximum=100)
            entry["balance"] = _clean_number(raw_entry.get("balance"))
            entry["unit"] = _clean_text(raw_entry.get("unit"))

            reset_dt = _to_aware(raw_entry.get("reset_at"))
            entry["reset_at"] = reset_dt.isoformat() if reset_dt else None

            observed_dt = _to_aware(raw_entry.get("observed_at"))
            entry["observed_at"] = observed_dt.isoformat() if observed_dt else None

            source = raw_entry.get("source")
            entry["source"] = source if source in SOURCES else None
        entries.append(entry)

    return {"schema": SCHEMA, "entries": entries}


def _save_ledger(directory, entries):
    directory = Path(directory)
    directory.mkdir(parents=True, exist_ok=True)
    payload = {"schema": SCHEMA, "entries": entries}

    fd, tmp_path = tempfile.mkstemp(
        prefix="." + LEDGER_FILENAME + ".",
        suffix=".tmp",
        dir=directory,
    )
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(payload, handle, ensure_ascii=False, indent=2)
            handle.write("\n")
        os.chmod(tmp_path, 0o600)
        os.replace(tmp_path, directory / LEDGER_FILENAME)
    except Exception:
        try:
            os.unlink(tmp_path)
        except OSError:
            pass
        raise


def record_observation(
    directory,
    provider,
    *,
    plan=None,
    used_percent=None,
    balance=None,
    unit=None,
    reset_at=None,
    source,
    observed_at,
    now=None,
):
    if provider not in PROVIDER_IDS:
        raise ValueError("未知提供方")
    if source not in SOURCES:
        raise ValueError("未知采集方式")

    plan = _validate_text(plan, "plan")
    unit = _validate_text(unit, "unit")
    used_percent = _validate_number(used_percent, "used_percent", maximum=100)
    balance = _validate_number(balance, "balance")
    if used_percent is None and balance is None:
        raise ValueError("必须提供 used_percent 或 balance")

    reset_dt = _validate_datetime(reset_at, "reset_at")
    observed_dt = _validate_datetime(observed_at, "observed_at", required=True)

    now_dt = _to_aware(now, allow_naive=True) if now is not None else _utc_now()
    if now_dt is None:
        raise ValueError("now 无效")
    if observed_dt > now_dt + timedelta(minutes=5):
        raise ValueError("observed_at 过晚")

    entry = {
        "provider": provider,
        "name": PROVIDER_NAMES[provider],
        "plan": plan,
        "used_percent": used_percent,
        "balance": balance,
        "unit": unit,
        "reset_at": reset_dt.isoformat() if reset_dt else None,
        "source": source,
        "observed_at": observed_dt.isoformat(),
    }

    ledger = load_ledger(directory)
    for index, existing in enumerate(ledger["entries"]):
        if existing["provider"] == provider:
            ledger["entries"][index] = entry
            break
    else:
        ledger["entries"] = [
            entry if provider_id == provider else _empty_entry(provider_id)
            for provider_id in PROVIDER_IDS
        ]

    _save_ledger(directory, ledger["entries"])
    return entry


def _project_deepseek_balance(payload):
    if not isinstance(payload, dict):
        raise ValueError("invalid payload")
    infos = payload.get("balance_infos")
    if not isinstance(infos, list):
        raise ValueError("invalid payload")

    for currency in ("CNY", "USD"):
        for item in infos:
            if not isinstance(item, dict):
                continue
            raw_currency = item.get("currency") or item.get("unit") or item.get("currency_code")
            if not isinstance(raw_currency, str):
                continue
            if raw_currency.upper() != currency:
                continue
            raw_value = item.get("total_balance")
            if isinstance(raw_value, str):
                text = raw_value.strip()
                if not re.fullmatch(r"\d+(?:\.\d{1,8})?", text):
                    continue
                raw_value = float(text)
            value = _clean_number(raw_value)
            if value is not None:
                return value, currency
    raise ValueError("unavailable")


def record_deepseek(directory, api_key, *, query=None, now=None):
    if query is None:
        query = getattr(quota_observer, "default_deepseek_query", None)
        if query is None:
            raise RuntimeError("unavailable")

    try:
        payload = query(api_key)
    except Exception:
        raise RuntimeError("unavailable") from None

    try:
        balance, unit = _project_deepseek_balance(payload)
    except Exception:
        raise RuntimeError("unavailable") from None

    observed_dt = _to_aware(now, allow_naive=True) if now is not None else _utc_now()
    if observed_dt is None:
        observed_dt = _utc_now()

    return record_observation(
        directory,
        "deepseek",
        plan="API 余额",
        balance=balance,
        unit=unit,
        source="official_api",
        observed_at=observed_dt,
        now=observed_dt,
    )


def project_ledger(directory, now=None):
    now_dt = _to_aware(now, allow_naive=True) if now is not None else _utc_now()
    if now_dt is None:
        now_dt = _utc_now()

    ledger = load_ledger(directory)
    projected_entries = []

    for entry in ledger["entries"]:
        projected = dict(entry)
        used_percent = entry.get("used_percent")
        balance = entry.get("balance")
        observed_dt = _to_aware(entry.get("observed_at")) if entry.get("observed_at") else None
        reset_dt = _to_aware(entry.get("reset_at")) if entry.get("reset_at") else None

        if observed_dt is None:
            freshness = "missing"
        else:
            stale = (now_dt - observed_dt) > STALE_AFTER
            if reset_dt is not None and reset_dt < now_dt:
                stale = True
            freshness = "stale" if stale else "fresh"

        if used_percent is None and balance is None:
            level = "unknown"
        elif used_percent is not None:
            if used_percent >= 100:
                level = "critical"
            elif (100 - used_percent) < LOW_REMAINING_PERCENT:
                level = "warn"
            else:
                level = "ok"
        else:
            level = "critical" if balance == 0 else "ok"

        remaining_percent = None
        if used_percent is not None:
            remaining_percent = round(100 - float(used_percent), 2)
            if remaining_percent == 0:
                remaining_percent = 0.0

        if level == "critical":
            status_label = "已用完"
        elif level == "warn":
            status_label = "余量低于20%"
        elif freshness == "stale":
            status_label = "过期"
        elif freshness == "missing":
            status_label = "缺测"
        else:
            status_label = "正常"

        projected.update(
            {
                "freshness": freshness,
                "level": level,
                "remaining_percent": remaining_percent,
                "source_label": SOURCE_LABELS.get(entry.get("source")),
                "status_label": status_label,
            }
        )
        projected_entries.append(projected)

    return {
        "schema": SCHEMA,
        "generated_at": now_dt.isoformat(),
        "entries": projected_entries,
    }


def _cli_number(value, field):
    try:
        parsed = float(value)
    except (TypeError, ValueError):
        raise ValueError(f"{field} 无效")
    if not math.isfinite(parsed):
        raise ValueError(f"{field} 无效")
    return parsed


def main(argv=None):
    parser = argparse.ArgumentParser(prog="quota_ledger", description="订阅余量统一账本")
    subparsers = parser.add_subparsers(dest="command", required=True)

    record_parser = subparsers.add_parser("record", help="人工/网页快照录入")
    record_parser.add_argument("--dir", required=True)
    record_parser.add_argument("--provider", required=True)
    record_parser.add_argument("--plan")
    record_parser.add_argument("--used-percent", dest="used_percent")
    record_parser.add_argument("--balance")
    record_parser.add_argument("--unit")
    record_parser.add_argument("--reset-at", dest="reset_at")
    record_parser.add_argument("--source", required=True)
    record_parser.add_argument("--observed-at", dest="observed_at", required=True)

    deepseek_parser = subparsers.add_parser("record-deepseek", help="DeepSeek 官方接口录入")
    deepseek_parser.add_argument("--dir", required=True)

    show_parser = subparsers.add_parser("show", help="打印投影结果")
    show_parser.add_argument("--dir", required=True)

    try:
        args = parser.parse_args(argv)
    except SystemExit as exc:
        return exc.code if isinstance(exc.code, int) else 2

    try:
        if args.command == "record":
            used_percent = None
            balance = None
            if args.used_percent is not None:
                used_percent = _cli_number(args.used_percent, "used_percent")
            if args.balance is not None:
                balance = _cli_number(args.balance, "balance")

            record_observation(
                Path(args.dir),
                args.provider,
                plan=args.plan,
                used_percent=used_percent,
                balance=balance,
                unit=args.unit,
                reset_at=args.reset_at,
                source=args.source,
                observed_at=args.observed_at,
            )
            return 0

        if args.command == "record-deepseek":
            api_key = os.environ.get("DEEPSEEK_API_KEY", "").strip()
            if not api_key:
                print("缺少 DEEPSEEK_API_KEY", file=sys.stderr)
                return 1
            record_deepseek(Path(args.dir), api_key)
            return 0

        if args.command == "show":
            print(json.dumps(project_ledger(Path(args.dir)), ensure_ascii=False, indent=2))
            return 0

        print("未知命令", file=sys.stderr)
        return 2
    except ValueError as exc:
        print(str(exc), file=sys.stderr)
        return 2
    except RuntimeError:
        print("查询失败", file=sys.stderr)
        return 1
    except OSError:
        print("文件读写失败", file=sys.stderr)
        return 1
    except Exception:
        print("操作失败", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
