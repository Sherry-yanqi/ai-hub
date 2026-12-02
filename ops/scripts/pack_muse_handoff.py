#!/usr/bin/env python3
"""把 Muse 的 Markdown/文本研报与来源列表打包为 muse_inbox_v1 JSON。

脚本只使用 Python 标准库做本地校验和原子写入。它不发网络请求，不读取模型 Key，
也不调用外部模型。校验失败时整件拒绝，不截断。
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import tempfile
from pathlib import Path
from urllib.parse import parse_qsl, urlsplit


SCHEMA = "muse_inbox_v1"
MAX_BYTES = 64 * 1024
TASK_ID_RE = re.compile(r"^[A-Za-z0-9._-]{1,64}$")
VERSION_RE = re.compile(r"^[A-Za-z0-9._-]{1,16}$")
TITLE_MAX = 120
URL_MAX = 2048
FORBIDDEN_OUTPUT_NAMES = frozenset({
    "sector_cards.json",
    "dashboard.html",
    "AGENTS.md",
})
CREDENTIAL_QUERY_KEYS = frozenset({
    "key",
    "apikey",
    "api_key",
    "api-key",
    "token",
    "access_token",
    "refresh_token",
    "id_token",
    "secret",
    "password",
    "passwd",
    "authorization",
    "auth",
    "sig",
    "signature",
})
SECRET_PATTERNS = (
    re.compile(
        r"(?i)(?:api[_-]?key|secret|access[_-]?token|refresh[_-]?token|"
        r"auth[_-]?token|password|passwd|private[_-]?key)"
        r"\s*[:=]\s*['\"]?[A-Za-z0-9_\-./+=]{8,}"
    ),
    re.compile(
        r"\b(?:sk-[A-Za-z0-9]{10,}|sk-ant-[A-Za-z0-9_\-]{10,}|"
        r"ghp_[A-Za-z0-9]{16,}|github_pat_[A-Za-z0-9_]{16,}|"
        r"xox[baprs]-[A-Za-z0-9-]{10,}|AKIA[0-9A-Z]{8,}|"
        r"AIza[0-9A-Za-z_\-]{16,})"
    ),
    re.compile(r"(?i)\bbearer\s+[A-Za-z0-9._\-]{12,}"),
)
SENSITIVE_PATTERNS = (
    re.compile(r"银行卡"),
    re.compile(r"身份证"),
    re.compile(r"证件号"),
    re.compile(r"订单号"),
    re.compile(r"保单"),
    re.compile(r"私人账单"),
    re.compile(r"伴侣档案"),
    re.compile(r"公司内部"),
    re.compile(r"\b[1-9]\d{16}[\dXx]\b"),
)
HTML_PATTERN = re.compile(
    r"(?i)<\s*/?\s*(script|iframe|object|embed|html|meta|link)\b|<!doctype\b|javascript:"
)


class HandoffError(ValueError):
    """打包门禁拒绝。code 是稳定原因码，消息不包含被拒绝的原文。"""

    def __init__(self, code: str, message: str):
        self.code = code
        super().__init__(message)


def pack_muse_handoff(task_id, result_text, sources=None, version="1"):
    """校验并返回 (payload, utf-8 字节)。超限时抛出 HandoffError，不截断。"""
    payload = {
        "schema": SCHEMA,
        "task_id": _normalize_task_id(task_id),
        "version": _normalize_version(version),
        "result_text": _normalize_result(result_text),
        "sources": _normalize_sources(sources),
    }
    try:
        raw = (json.dumps(payload, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
    except UnicodeEncodeError as exc:
        raise HandoffError("bad_encoding", "研报无法编码为 UTF-8。") from exc
    if len(raw) > MAX_BYTES:
        raise HandoffError(
            "oversized",
            f"交接文件为 {len(raw)} 字节，超过 64 KiB 上限，已拒绝且不截断。",
        )
    return payload, raw


def write_handoff(path, raw: bytes) -> None:
    """原子写入调用方指定的路径。拒绝生产看板、outputs 和 AGENTS.md。"""
    destination = _reject_output(path)
    destination.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=".handoff-", suffix=".tmp", dir=destination.parent)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(raw)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_name, destination)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="把 Muse 的 Markdown/文本研报与来源列表打包为 muse_inbox_v1 JSON。")
    parser.add_argument("--task-id", required=True, help="交接任务号，仅字母、数字、点、下划线和连字符")
    parser.add_argument("--report", required=True, type=Path, help="Markdown 或纯文本研报")
    parser.add_argument("--sources", type=Path, help="来源 JSON 数组，元素仅含 title 与 url")
    parser.add_argument("--version", default="1", help="契约版本，默认 1")
    parser.add_argument("--output", required=True, type=Path, help="交接仓 handoff/ 下的 JSON 输出路径")
    args = parser.parse_args(argv)
    try:
        result_text = _read_text(args.report)
        sources = _load_sources(args.sources) if args.sources else []
        _payload, raw = pack_muse_handoff(args.task_id, result_text, sources, args.version)
        write_handoff(args.output, raw)
    except HandoffError as exc:
        print(f"{exc.code}: {exc}", file=sys.stderr)
        return 1
    except OSError:
        print("io_error: 无法读写交接文件。", file=sys.stderr)
        return 1
    print(f"wrote {len(raw)} bytes {args.output}")
    return 0


def _normalize_task_id(task_id) -> str:
    if not isinstance(task_id, str) or TASK_ID_RE.fullmatch(task_id) is None:
        raise HandoffError("bad_task_id", "task_id 必须是 1–64 位字母、数字、点、下划线或连字符。")
    return task_id


def _normalize_version(version) -> str:
    if type(version) is int and 0 <= version <= 9999:
        return str(version)
    if isinstance(version, str) and VERSION_RE.fullmatch(version):
        return version
    raise HandoffError("bad_version", "version 必须是 0–9999 的整数或 1–16 位短字符串。")


def _normalize_result(result_text) -> str:
    if not isinstance(result_text, str) or not result_text.strip():
        raise HandoffError("empty_result", "研报必须是非空文本。")
    _reject_controls(result_text)
    if HTML_PATTERN.search(result_text):
        raise HandoffError("bad_html", "研报不得包含 HTML 或脚本。")
    _scan(result_text, "研报")
    return result_text


def _normalize_sources(sources) -> list:
    if sources is None:
        return []
    if not isinstance(sources, list):
        raise HandoffError("bad_source", "sources 必须是数组。")
    cleaned = []
    for index, item in enumerate(sources, 1):
        if not isinstance(item, dict) or set(item) != {"title", "url"}:
            raise HandoffError("bad_source", f"第 {index} 条来源只能包含 title 与 url。")
        title = item["title"]
        url = item["url"]
        if not isinstance(title, str) or not title.strip() or len(title.strip()) > TITLE_MAX:
            raise HandoffError("bad_source", f"第 {index} 条来源标题无效。")
        _reject_controls(title)
        _scan(title, "来源标题")
        _validate_url(url)
        _scan(url, "来源链接")
        cleaned.append({"title": title.strip(), "url": url})
    return cleaned


def _validate_url(url) -> None:
    if not isinstance(url, str) or not url or len(url) > URL_MAX or any(char in url for char in " \t\r\n\\"):
        raise HandoffError("bad_source", "来源链接必须是不含空白的 https:// 地址。")
    if not url.startswith("https://"):
        raise HandoffError("bad_source", "来源链接必须使用 https://。")
    parts = urlsplit(url)
    if parts.scheme != "https" or not parts.hostname:
        raise HandoffError("bad_source", "来源链接必须是有效的 https:// 地址。")
    if parts.username is not None or parts.password is not None or "@" in parts.netloc:
        raise HandoffError("credential_in_url", "来源链接不得包含用户名或密码。")
    for key, _value in parse_qsl(parts.query, keep_blank_values=True):
        if key.lower() in CREDENTIAL_QUERY_KEYS:
            raise HandoffError("credential_in_url", "来源链接不得携带凭据参数。")
    fragment = parts.fragment.lower()
    if any(marker in fragment for marker in ("token=", "key=", "secret=", "password=")):
        raise HandoffError("credential_in_url", "来源链接不得携带凭据参数。")


def _scan(text: str, where: str) -> None:
    if any(pattern.search(text) for pattern in SECRET_PATTERNS) or _has_private_key_marker(text):
        raise HandoffError("suspected_secret", f"{where}含疑似密钥，已拒绝。原文不会写入交接文件。")
    if any(pattern.search(text) for pattern in SENSITIVE_PATTERNS):
        raise HandoffError("sensitive_content", f"{where}含个人或内部敏感信息，已拒绝。")


def _has_private_key_marker(text: str) -> bool:
    begin = "-----BEGIN "
    marker = "PRIVATE KEY-----"
    return begin in text and marker in text


def _reject_controls(text: str) -> None:
    if "\x00" in text or any(ord(char) < 32 and char not in "\n\r\t" for char in text):
        raise HandoffError("bad_text", "文本含不可见控制字符。")


def _reject_output(path) -> Path:
    destination = Path(path)
    if destination.name in FORBIDDEN_OUTPUT_NAMES or "outputs" in destination.parts:
        raise HandoffError("forbidden_output", "不得写入生产看板、outputs 或 AGENTS.md。")
    resolved = destination.resolve()
    if resolved.name in FORBIDDEN_OUTPUT_NAMES or "outputs" in resolved.parts:
        raise HandoffError("forbidden_output", "不得写入生产看板、outputs 或 AGENTS.md。")
    return destination


def _read_bounded(path: Path) -> bytes:
    with path.open("rb") as handle:
        data = handle.read(MAX_BYTES + 1)
    if len(data) > MAX_BYTES:
        raise HandoffError("oversized", "输入超过 64 KiB 上限，已拒绝且不截断。")
    return data


def _read_text(path: Path) -> str:
    try:
        data = _read_bounded(path)
        return data.decode("utf-8-sig")
    except HandoffError:
        raise
    except UnicodeDecodeError as exc:
        raise HandoffError("bad_encoding", "研报必须是 UTF-8 文本。") from exc
    except OSError as exc:
        raise HandoffError("io_error", "无法读取研报文件。") from exc


def _load_sources(path: Path):
    try:
        data = _read_bounded(path)
    except HandoffError:
        raise
    except OSError as exc:
        raise HandoffError("io_error", "无法读取来源列表。") from exc
    try:
        return json.loads(data.decode("utf-8-sig"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise HandoffError("bad_source", "来源列表必须是 UTF-8 JSON 数组。") from exc


if __name__ == "__main__":
    sys.exit(main())
