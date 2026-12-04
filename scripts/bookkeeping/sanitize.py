"""Strip sensitive fields before any persistence or external model use."""
from __future__ import annotations

import json
import re
from typing import Any

# After removing common separators, 15+ digits covers card/account/id-like numbers.
LONG_DIGITS = re.compile(r"\d{15,}")
ID18 = re.compile(r"\d{17}[\dXx]")
SEPARATORS = re.compile(r"[\s\-]+")
SENSITIVE_KEYS = frozenset({
    "交易单号", "商户单号", "订单号", "流水号", "交易号",
    "transaction_id", "order_id", "trade_no", "out_trade_no",
    "余额", "账户余额", "当前余额", "balance",
    "密码", "password", "支付密码",
    "证件号", "身份证", "id_number", "id_no",
    "卡号", "银行卡号", "card_no",
    "微信昵称", "账号", "alipay_account",
    "支付宝账号", "导出人",
})
FORBIDDEN_KEYS = SENSITIVE_KEYS


def _compact_digits(text: str) -> str:
    return SEPARATORS.sub("", text or "")


def contains_long_digits(text: str) -> bool:
    compact = _compact_digits(text or "")
    return bool(LONG_DIGITS.search(compact) or ID18.search(compact))


def strip_long_digits(text: str) -> str:
    # Strip from the original string after flagging compacted form.
    text = text or ""
    text = LONG_DIGITS.sub("", text)
    compact = _compact_digits(text)
    if LONG_DIGITS.search(compact) or ID18.search(compact):
        # If separators hid a long id, drop digit-and-separator runs that compact to 15+.
        text = re.sub(r"(?:\d[\s\-]*){15,}[\dXx]?", "", text)
    return text.strip()


def drop_sensitive_fields(row: dict[str, Any]) -> dict[str, Any]:
    """Return a copy with sensitive keys removed and long digit runs stripped."""
    out: dict[str, Any] = {}
    for key, value in row.items():
        if key in FORBIDDEN_KEYS:
            continue
        if isinstance(value, str):
            if contains_long_digits(value):
                value = strip_long_digits(value)
            out[key] = value.strip()
        else:
            out[key] = value
    return out


def assert_safe_for_external_model(row: dict[str, Any]) -> None:
    """Raise if a row still looks unsafe to send to an external model."""
    for key in row:
        if key in FORBIDDEN_KEYS:
            raise ValueError("sensitive_field_present")
    blob = json.dumps(row, ensure_ascii=False, default=str)
    if contains_long_digits(blob):
        raise ValueError("long_digits_present")
