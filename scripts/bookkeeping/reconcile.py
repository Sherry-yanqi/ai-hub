"""Append official rows into a local JSONL ledger and de-duplicate them."""
from __future__ import annotations

import fcntl
import json
from datetime import datetime
from decimal import Decimal
from pathlib import Path
from typing import Any, Iterable
from zoneinfo import ZoneInfo

from .sanitize import assert_safe_for_external_model

SHANGHAI = ZoneInfo("Asia/Shanghai")
REPO_ROOT = Path(__file__).resolve().parents[2]


def assert_not_inside_repo(path: Path, repo_root: Path | None = None) -> None:
    root = (repo_root or REPO_ROOT).resolve()
    try:
        path.resolve().relative_to(root)
    except ValueError:
        return
    raise ValueError("refuse_to_write_ledger_inside_repo")


def _dt(value: str) -> datetime:
    dt = datetime.fromisoformat(value)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=SHANGHAI)
    return dt


def read_ledger(path: Path) -> list[dict[str, Any]]:
    if not path.exists():
        return []
    rows: list[dict[str, Any]] = []
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            item = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(item, dict):
            rows.append(item)
    return rows


def _is_duplicate(candidate: dict[str, Any], existing: Iterable[dict[str, Any]], window_minutes: int) -> bool:
    amount = Decimal(str(candidate["amount"]))
    when = _dt(candidate["time"])
    merchant = str(candidate.get("merchant", "")).casefold()
    source = candidate.get("source")
    for old in existing:
        if old.get("status") not in {None, "success"}:
            continue
        if old.get("source") != source:
            continue
        if str(old.get("merchant", "")).casefold() != merchant:
            continue
        try:
            if abs(Decimal(str(old["amount"])) - amount) > Decimal("0.01"):
                continue
            delta = abs((_dt(old["time"]) - when).total_seconds())
        except (KeyError, ValueError):
            continue
        if delta <= window_minutes * 60:
            return True
    return False


def append_official_rows(
    ledger_path: Path,
    rows: list[dict[str, Any]],
    *,
    window_minutes: int,
) -> dict[str, Any]:
    if window_minutes <= 0:
        raise ValueError("window_minutes_required")
    assert_not_inside_repo(ledger_path)
    ledger_path.parent.mkdir(parents=True, exist_ok=True)
    for row in rows:
        assert_safe_for_external_model(row)
    with ledger_path.open("a+", encoding="utf-8") as handle:
        fcntl.flock(handle, fcntl.LOCK_EX)
        handle.seek(0)
        existing_text = handle.read()
        existing: list[dict[str, Any]] = []
        for line in existing_text.splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                item = json.loads(line)
            except json.JSONDecodeError:
                continue
            if isinstance(item, dict):
                existing.append(item)
        added = 0
        skipped = 0
        written: list[dict[str, Any]] = []
        for row in rows:
            payload = {**row, "status": "success"}
            if _is_duplicate(payload, existing + written, window_minutes):
                skipped += 1
                continue
            handle.write(json.dumps(payload, ensure_ascii=False) + "\n")
            written.append(payload)
            added += 1
        handle.flush()
    return {"added": added, "skipped_duplicates": skipped, "total_incoming": len(rows)}


def monthly_totals(ledger: Iterable[dict[str, Any]], month: str) -> dict[str, str]:
    """Sum official success rows for YYYY-MM. Amounts returned as strings."""
    expense = Decimal("0")
    income = Decimal("0")
    for row in ledger:
        if row.get("status") != "success":
            continue
        if row.get("flow_type") == "neutral":
            continue
        if not str(row.get("time", "")).startswith(month):
            continue
        amount = Decimal(str(row["amount"]))
        if amount < 0:
            expense += amount
        else:
            income += amount
    return {"month": month, "expense": str(expense), "income": str(income), "net": str(income + expense)}
