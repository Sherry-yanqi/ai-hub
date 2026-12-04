"""Parse officially documented personal bill exports into sanitized ledger rows.

WeChat personal export is documented by official WeChat Pay pages:
download bill -> 用于个人对账. Alipay personal official help is not verified
in the 2026-12-04 research report; this module refuses --source alipay.
No screenshot, OCR, or image pipeline is provided.
"""
from __future__ import annotations

import argparse
import csv
import io
import json
import sys
import zipfile
from datetime import datetime
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any, Iterable
from zoneinfo import ZoneInfo
from xml.etree import ElementTree

from .sanitize import assert_safe_for_external_model, drop_sensitive_fields

SHANGHAI = ZoneInfo("Asia/Shanghai")
SUPPORTED_OFFICIAL_SOURCES = frozenset({"wechat"})
UNVERIFIED_GENERIC = "unverified_generic"
SKIP_STATUSES = frozenset({"交易关闭", "已关闭", "失败", "未付款"})
WECHAT_HEADER_ALIASES = {
    "交易时间": "time",
    "交易类型": "kind_raw",
    "交易对方": "merchant",
    "商品": "memo",
    "收/支": "direction",
    "金额(元)": "amount",
    "金额": "amount",
    "支付方式": "method",
    "当前状态": "status_raw",
    "备注": "note",
}


class OfficialSourceNotVerified(ValueError):
    """Raised when a source is requested as official but is not verified."""


def _decode_bytes(raw: bytes) -> str:
    for enc in ("utf-8-sig", "utf-8", "gb18030"):
        try:
            return raw.decode(enc)
        except UnicodeDecodeError:
            continue
    return raw.decode("utf-8", errors="replace")


NEUTRAL_DIRECTIONS = frozenset({"/", "不计收支"})


def _parse_amount(text: str, direction: str) -> tuple[Decimal, str] | None:
    cleaned = (text or "").strip().replace("¥", "").replace("￥", "").replace(",", "").replace(" ", "")
    if not cleaned:
        return None
    try:
        amount = Decimal(cleaned)
    except InvalidOperation:
        return None
    direction = (direction or "").strip()
    if direction in NEUTRAL_DIRECTIONS:
        return amount, "neutral"
    if direction in {"支出", "出账"}:
        return -abs(amount), "expense"
    if direction in {"收入", "入账"}:
        return abs(amount), "income"
    # Unknown direction: keep sign as given, mark unknown (still counted by sign).
    if amount < 0:
        return amount, "expense"
    return amount, "income"


def _parse_time(text: str) -> str:
    text = (text or "").strip()
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y-%m-%d"):
        try:
            dt = datetime.strptime(text, fmt).replace(tzinfo=SHANGHAI)
            return dt.isoformat()
        except ValueError:
            continue
    raise ValueError("invalid_time")


def _csv_rows(text: str) -> list[dict[str, str]]:
    # Official WeChat files start with title/metadata lines before the header.
    lines = text.splitlines()
    header_idx = None
    for i, line in enumerate(lines):
        if "交易时间" in line and ("金额" in line or "收/支" in line):
            header_idx = i
            break
    if header_idx is None:
        # Generic already-sanitized CSV: require time,amount,merchant
        reader = csv.DictReader(io.StringIO(text))
        return [dict(r) for r in reader]
    block = "\n".join(lines[header_idx:])
    reader = csv.DictReader(io.StringIO(block))
    return [dict(r) for r in reader]



def _column_index(cell_ref: str | None) -> int | None:
    if not cell_ref:
        return None
    letters = "".join(ch for ch in cell_ref if ch.isalpha())
    if not letters:
        return None
    n = 0
    for ch in letters:
        n = n * 26 + (ord(ch.upper()) - 64)
    return n - 1


def _cell_text(cell, shared: list[str], ns: dict[str, str]) -> str:
    kind = cell.get("t")
    if kind == "inlineStr":
        texts = [t.text or "" for t in cell.findall(".//m:t", ns)]
        return "".join(texts)
    raw_v = cell.find("m:v", ns)
    text = "" if raw_v is None or raw_v.text is None else raw_v.text
    if kind == "s":
        try:
            return shared[int(text)]
        except (IndexError, ValueError):
            return ""
    return text


def _xlsx_sheet_rows(raw: bytes) -> list[list[str]]:
    with zipfile.ZipFile(io.BytesIO(raw)) as zf:
        shared: list[str] = []
        if "xl/sharedStrings.xml" in zf.namelist():
            root = ElementTree.fromstring(zf.read("xl/sharedStrings.xml"))
            ns = {"m": "http://schemas.openxmlformats.org/spreadsheetml/2006/main"}
            for si in root.findall("m:si", ns):
                texts = [t.text or "" for t in si.findall(".//m:t", ns)]
                shared.append("".join(texts))
        sheet_name = next((n for n in zf.namelist() if n.startswith("xl/worksheets/sheet")), None)
        if not sheet_name:
            return []
        root = ElementTree.fromstring(zf.read(sheet_name))
        ns = {"m": "http://schemas.openxmlformats.org/spreadsheetml/2006/main"}
        rows: list[list[str]] = []
        for row in root.findall("m:sheetData/m:row", ns):
            placed: dict[int, str] = {}
            seq = 0
            for cell in row.findall("m:c", ns):
                col = _column_index(cell.get("r"))
                if col is None:
                    col = seq
                seq = col + 1
                placed[col] = _cell_text(cell, shared, ns)
            width = (max(placed) + 1) if placed else 0
            rows.append([placed.get(i, "") for i in range(width)])
        return rows


def _xlsx_to_csv_text(raw: bytes) -> str:
    rows = _xlsx_sheet_rows(raw)
    buf = io.StringIO()
    writer = csv.writer(buf)
    for row in rows:
        writer.writerow(row)
    return buf.getvalue()


def read_tabular(path: Path) -> str:
    raw = path.read_bytes()
    suffix = path.suffix.lower()
    if suffix == ".xls":
        raise ValueError("xls_not_supported")
    if suffix == ".zip":
        with zipfile.ZipFile(io.BytesIO(raw)) as zf:
            names = [n for n in zf.namelist() if not n.endswith("/") and "__MACOSX" not in n]
            # Prefer csv/xlsx; never silently decode legacy .xls binaries.
            if any(n.lower().endswith(".xls") and not n.lower().endswith(".xlsx") for n in names) and not any(
                n.lower().endswith((".csv", ".xlsx")) for n in names
            ):
                raise ValueError("xls_not_supported")
            pick = next((n for n in names if n.lower().endswith((".csv", ".xlsx"))), None)
            if pick is None:
                raise ValueError("zip_has_no_table")
            inner = zf.read(pick)
            if pick.lower().endswith(".xlsx"):
                return _xlsx_to_csv_text(inner)
            return _decode_bytes(inner)
    if suffix == ".xlsx":
        return _xlsx_to_csv_text(raw)
    if suffix not in {".csv", ".txt", ""}:
        # Unknown binary-looking suffixes are rejected; .csv/.txt go to decode.
        if suffix:
            raise ValueError(f"unsupported_suffix:{suffix}")
    return _decode_bytes(raw)


def normalize_wechat_row(raw_row: dict[str, str]) -> dict[str, Any] | None:
    mapped = {}
    for key, value in raw_row.items():
        key = (key or "").strip()
        if not key:
            continue
        mapped[WECHAT_HEADER_ALIASES.get(key, key)] = (value or "").strip()
    mapped = drop_sensitive_fields(mapped)
    status = mapped.get("status_raw", "")
    if status in SKIP_STATUSES:
        return None
    if not mapped.get("time") or not mapped.get("amount"):
        return None
    parsed = _parse_amount(str(mapped.get("amount", "")), str(mapped.get("direction", "")))
    if parsed is None:
        return None
    amount, flow_type = parsed
    try:
        when = _parse_time(str(mapped["time"]))
    except ValueError:
        return None
    merchant = mapped.get("merchant") or mapped.get("memo") or "未知商户"
    row = {
        "source": "wechat",
        "time": when,
        "amount": str(amount),
        "merchant": merchant,
        "memo": mapped.get("memo", ""),
        "direction": mapped.get("direction", ""),
        "method": mapped.get("method", ""),
        "status_raw": status,
        "kind": "official",
        "flow_type": flow_type,
    }
    assert_safe_for_external_model(row)
    return row


def normalize_generic_row(raw_row: dict[str, str]) -> dict[str, Any] | None:
    raw_row = drop_sensitive_fields({(k or "").strip(): (v or "").strip() for k, v in raw_row.items()})
    # Accept time/amount/merchant in English or Chinese.
    aliases = {
        "time": ["time", "交易时间", "datetime", "date"],
        "amount": ["amount", "金额", "金额(元)"],
        "merchant": ["merchant", "交易对方", "payee", "商户"],
        "direction": ["direction", "收/支"],
        "memo": ["memo", "商品", "备注", "note"],
    }
    picked: dict[str, str] = {}
    for dest, keys in aliases.items():
        for key in keys:
            if raw_row.get(key):
                picked[dest] = str(raw_row[key])
                break
    if not picked.get("time") or not picked.get("amount"):
        return None
    parsed = _parse_amount(picked["amount"], picked.get("direction", ""))
    if parsed is None:
        return None
    amount, flow_type = parsed
    try:
        when = _parse_time(picked["time"])
    except ValueError:
        return None
    row = {
        "source": UNVERIFIED_GENERIC,
        "time": when,
        "amount": str(amount),
        "merchant": picked.get("merchant") or "未知商户",
        "memo": picked.get("memo", ""),
        "direction": picked.get("direction", ""),
        "kind": "unverified",
        "flow_type": flow_type,
    }
    assert_safe_for_external_model(row)
    return row


def parse_official_text(text: str, source: str) -> list[dict[str, Any]]:
    source = source.strip().lower()
    if source == "alipay":
        raise OfficialSourceNotVerified(
            "支付宝个人导出官方帮助页尚未核实，不能作为 official 来源。"
            "如需临时导入已脱敏的通用 CSV，请使用 --source unverified_generic。"
        )
    if source not in SUPPORTED_OFFICIAL_SOURCES and source != UNVERIFIED_GENERIC:
        raise OfficialSourceNotVerified(f"unsupported_source:{source}")
    raw_rows = _csv_rows(text)
    out: list[dict[str, Any]] = []
    normalizer = normalize_wechat_row if source == "wechat" else normalize_generic_row
    for raw in raw_rows:
        row = normalizer(raw)
        if row:
            out.append(row)
    return out


def import_official_file(path: Path, source: str) -> list[dict[str, Any]]:
    text = read_tabular(path)
    return parse_official_text(text, source)
