"""全通道出站敏感信息扫描与硬拦截。

只使用 Python 标准库。命中高危规则时默认拒绝发送，审计记录只保留规则类别、
字段路径和字符区间，不回显命中的原文。

`scan_outbound_payload` 只检查并返回结构化结果。`guard_outbound` 在命中时
写入审计并抛出 `OutboundBlocked`。只读安全摘要走 `channel="readonly_summary"`：
结构与取值都落在白名单内才放行，否则继续按高危规则扫描。
`allow_patterns` 只用来压低基础设施类误报（公开版本号、调用方点名的安全片段），
不能放过凭据、雇主内部标识、敏感路径或个人敏感字段。
"""

from __future__ import annotations

import json
import re
from collections import deque
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import parse_qsl, urlsplit


CHANNELS = (
    "generic",
    "model_egress",
    "muse_handoff",
    "archive_export",
    "content_export",
    "webhook_public",
    "readonly_summary",
)

_CREDENTIAL = "credential"
_INFRASTRUCTURE = "infrastructure"
_PERSONAL = "personal_privacy"
_EMPLOYER = "employer_internal"

_RECENT_BLOCKS: deque = deque(maxlen=20)

_URL_RE = re.compile(r"https?://[^\s<>\"'`)\]]+")
_VERSION_RE = re.compile(
    r"(?i)(?:"
    r"(?<![A-Za-z0-9.])v(?:ersion)?[ \t]*\d+(?:\.\d+){1,3}(?:[-+][A-Za-z0-9.]+)?|"
    r"(?:==|>=|<=|~=)[ \t]*\d+(?:\.\d+){1,3}|"
    r"(?<![A-Za-z0-9.])\d+\.\d+\.\d+(?:[-+][A-Za-z0-9.]+)?"
    r")(?![A-Za-z0-9.])"
)
_DATE_RE = re.compile(
    r"(?<!\d)(?:"
    r"\d{4}-\d{2}-\d{2}(?:[T ]\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:\d{2})?)?|"
    r"\d{4}/\d{2}/\d{2}|"
    r"(?:19|20)\d{2}(?:0[1-9]|1[0-2])(?:0[1-9]|[12]\d|3[01])"
    r")(?!\d)"
)
_TICKER_RE = re.compile(
    r"(?i)(?<![A-Za-z0-9.])(?:(?:sh|sz|bj)\d{6}|\d{6}\.(?:SH|SZ|BJ)|\d{4,5}\.HK)(?![A-Za-z0-9.])"
)
_IPV4_RE = re.compile(r"(?<!\d)(?:\d{1,3}\.){3}\d{1,3}(?!\d)")
_IPV6_RE = re.compile(
    r"(?<![A-Za-z0-9:])(?:"
    r"(?:[0-9A-Fa-f]{1,4}:){7}[0-9A-Fa-f]{1,4}|"
    r"(?:[0-9A-Fa-f]{1,4}:){1,7}:|"
    r"(?:[0-9A-Fa-f]{1,4}:){1,6}:[0-9A-Fa-f]{1,4}|"
    r"(?:[0-9A-Fa-f]{1,4}:){1,5}(?::[0-9A-Fa-f]{1,4}){1,2}|"
    r"(?:[0-9A-Fa-f]{1,4}:){1,4}(?::[0-9A-Fa-f]{1,4}){1,3}|"
    r"(?:[0-9A-Fa-f]{1,4}:){1,3}(?::[0-9A-Fa-f]{1,4}){1,4}|"
    r"(?:[0-9A-Fa-f]{1,4}:){1,2}(?::[0-9A-Fa-f]{1,4}){1,5}|"
    r"[0-9A-Fa-f]{1,4}:(?::[0-9A-Fa-f]{1,4}){1,6}|"
    r":(?::[0-9A-Fa-f]{1,4}){1,7}"
    r")(?![A-Za-z0-9:])"
)
_CARD_RE = re.compile(r"(?<!\d)(?:\d[ -]?){12,18}\d(?!\d)")
_PHONE_RE = re.compile(r"(?<!\d)1[3-9]\d{9}(?!\d)")
_ID_RE = re.compile(
    r"(?<!\d)[1-9]\d{5}(?:19|20)\d{2}(?:0[1-9]|1[0-2])(?:0[1-9]|[12]\d|3[01])\d{3}[\dXx](?!\d)"
)
_MUSE_LOOSE_ID_RE = re.compile(r"(?<!\d)[1-9]\d{16}[\dXx](?!\d)")
_ASSIGNMENT_RE = re.compile(
    r"(?i)(?P<akey>api[_-]?key|secret|access[_-]?token|refresh[_-]?token|auth[_-]?token|"
    r"password|passwd|private[_-]?key|dashscope[_-]?(?:api[_-]?)?(?:key|token))"
    r"[ \t]*[:=][ \t]*['\"]?(?P<avalue>[A-Za-z0-9_\-./+=]{8,})"
)
_DOTENV_RE = re.compile(
    r"(?m)^[ \t]*(?:export[ \t]+)?"
    r"(?P<ename>(?:[A-Z][A-Z0-9_]*)?(?:API_KEY|SECRET|TOKEN|PASSWORD|PASSWD))"
    r"[ \t]*=[ \t]*['\"]?(?P<evalue>[A-Za-z0-9_\-./+=]{6,})"
)
_TOKEN_RES = (
    ("token_sk", re.compile(r"\bsk-[A-Za-z0-9][A-Za-z0-9_\-]{9,}\b")),
    ("token_github", re.compile(r"\bgh[pousr]_[A-Za-z0-9]{16,}\b")),
    ("token_github_pat", re.compile(r"\bgithub_pat_[A-Za-z0-9_]{16,}\b")),
    ("token_slack", re.compile(r"\bxox[baprs]-[A-Za-z0-9-]{10,}\b")),
    ("token_aws", re.compile(r"\bAKIA[0-9A-Z]{16}\b")),
    ("token_google", re.compile(r"\bAIza[0-9A-Za-z_\-]{16,}\b")),
    ("token_bearer", re.compile(r"(?i)\bBearer\s+([A-Za-z0-9._\-]{12,})\b")),
)
_PRIVATE_KEY_RE = re.compile(
    re.escape("-----BEGIN ")
    + r"(?:RSA |EC |OPENSSH |DSA |ENCRYPTED )?"
    + re.escape("PRIVATE KEY-----")
    + r"[\s\S]{0,4000}?"
    + r"(?:" + re.escape("-----END ") + r"(?:RSA |EC |OPENSSH |DSA |ENCRYPTED )?"
    + re.escape("PRIVATE KEY-----") + r"|\Z)"
)
_URL_USERINFO_RE = re.compile(r"https?://[^\s/@]+:[^\s/@]+@[^\s]+", re.IGNORECASE)
_CREDENTIAL_QUERY_KEYS = frozenset({
    "key", "apikey", "api_key", "api-key", "token", "access_token", "refresh_token",
    "id_token", "secret", "password", "passwd", "authorization", "auth", "sig", "signature",
})
_SENSITIVE_PATH_RE = re.compile(r"/workspace/(?:secrets|life-private)(?:/|[^\s/]|$)")
_STACK_RE = re.compile(
    r"Traceback \(most recent call last\):[\s\S]{0,1200}?File [\"']/(?:home|workspace|root)/"
)
_DEBUG_SNAPSHOT_RE = re.compile(r"(?i)\b(?:debug[ _-]?snapshot|heap[ _-]?dump|core[ _-]?dump)\b|未脱敏调试")
_SSH_COMMAND_RE = re.compile(
    r"(?i)\b(?:ssh|scp)://[^\s]+|\bssh(?:[ \t]+-[^\s]+)*[ \t]+[A-Za-z0-9._+-]+@[A-Za-z0-9._:-]+"
)
_GIT_SSH_RE = re.compile(r"(?<![\w/])git@([A-Za-z0-9.-]+):[A-Za-z0-9._~/-]+")
_USER_AT_IP_RE = re.compile(r"\b[A-Za-z0-9._+-]{1,32}@(\d{1,3}(?:\.\d{1,3}){3})\b")
_PUBLIC_GIT_HOSTS = frozenset({"github.com", "gitlab.com", "bitbucket.org", "ssh.dev.azure.com"})
_FIELD_LABEL_RE = re.compile(
    r"(?:银行卡号|银行卡尾号|卡号|证件号|身份证号|身份证号码|保单号|保单号码|私人账单|"
    r"账单号|账单金额|账户余额|订单号|card[_ -]?number|policy[_ -]?number|account[_ -]?balance)"
    r"\s*[:=：]\s*[^\s]{0,24}\d{4,}"
)
_PARTNER_FIELD_RE = re.compile(r"伴侣档案\s*[:=：]\s*\S{2,}")
_EMPLOYER_RES = (
    ("employer_picc_internal", re.compile(r"人保寿险\s*(?:内部|内网|人事|干部|组织)")),
    ("employer_org", re.compile(r"内部组织|组织人事")),
    ("employer_cadre", re.compile(r"干部档案|干部任免")),
    ("employer_intranet", re.compile(r"内网资料|内网系统|公司内网|人事档案")),
)
_MUSE_KEYWORD_RES = (
    ("muse_bank_card", re.compile(r"银行卡")),
    ("muse_id_card", re.compile(r"身份证")),
    ("muse_id_doc", re.compile(r"证件号")),
    ("muse_order", re.compile(r"订单号")),
    ("muse_policy", re.compile(r"保单")),
    ("muse_bill", re.compile(r"私人账单")),
    ("muse_partner", re.compile(r"伴侣档案")),
    ("muse_internal", re.compile(r"公司内部")),
)
_PLACEHOLDER_RE = re.compile(
    r"(?i)^(?:\[已脱敏\]|\[REDACTED\]|REDACTED|x{4,}|[*＊]{4,}|<redacted>|"
    r"your[_-]?api[_-]?key(?:[_-]?here)?|placeholder|example|changeme|none|null|"
    r"os\.environ\b.*|\{\{.*|\$\{.*)$"
)
_ISO_RE = re.compile(
    r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:\d{2})$"
)
_READONLY_KEYS = frozenset({
    "module_code", "collected_at", "freshness", "consistency", "reason_code",
    "stale_count", "unresolved_count", "disk_used_pct", "mem_avail_mib",
    "count", "newest_at", "oldest_at",
})
_REASON_CODES = frozenset({
    "snapshot_stale", "snapshot_time_unknown", "running_version_unverified",
})
_FIELD_TOKEN_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]{0,32}")
_MAX_HITS = 32
_MAX_ALLOW_PATTERNS = 16


@dataclass(frozen=True)
class ScanHit:
    category: str
    rule_id: str
    field: str
    start: int
    end: int

    def as_dict(self) -> dict:
        return {
            "category": self.category,
            "rule_id": self.rule_id,
            "field": self.field,
            "start": self.start,
            "end": self.end,
        }


@dataclass(frozen=True)
class ScanResult:
    allowed: bool
    channel: str
    hits: tuple
    bypass: str | None = None

    @property
    def action(self) -> str:
        return "allow" if self.allowed else "block"

    def safe_message(self) -> str:
        if self.allowed:
            return f"outbound_allowed channel={self.channel}"
        shown = self.hits[:8]
        parts = [
            f"hit={hit.category}/{hit.rule_id} field={hit.field} start={hit.start} end={hit.end}"
            for hit in shown
        ]
        extra = "" if len(self.hits) <= 8 else f" more={len(self.hits) - 8}"
        return f"outbound_blocked channel={self.channel} " + "; ".join(parts) + extra

    def to_audit(self) -> dict:
        return {
            "action": self.action,
            "channel": self.channel,
            "bypass": self.bypass,
            "hit_count": len(self.hits),
            "hits": [hit.as_dict() for hit in self.hits],
        }


class OutboundBlocked(ValueError):
    """高危出站被拒绝。字符串形式只含规则类别和定位，不含命中原文。"""

    def __init__(self, result: ScanResult):
        self.result = result
        super().__init__(result.safe_message())

    @property
    def safe_message(self) -> str:
        return self.result.safe_message()


def scan_outbound_payload(payload, *, channel: str = "generic", allow_patterns=None) -> ScanResult:
    """扫描出站载荷。允许时 `allowed` 为真；命中时 `hits` 只含类别与区间。"""
    selected = channel if channel in CHANNELS else "generic"
    if selected == "readonly_summary" and _is_safe_summary(payload):
        return ScanResult(True, selected, (), bypass="readonly_summary")
    allow_spans_extra = _compile_allow_patterns(allow_patterns)
    hits: list[ScanHit] = []
    for field, text in _walk(payload):
        if len(hits) >= _MAX_HITS:
            break
        hits.extend(_scan_text(text, field, selected, allow_spans_extra, _MAX_HITS - len(hits)))
    frozen = tuple(hits[:_MAX_HITS])
    return ScanResult(not frozen, selected, frozen)


def guard_outbound(payload, *, channel: str = "generic", allow_patterns=None, audit_sink=None):
    """命中高危规则时记录脱敏审计并抛出 `OutboundBlocked`，否则原样返回载荷。"""
    result = scan_outbound_payload(payload, channel=channel, allow_patterns=allow_patterns)
    if result.allowed:
        return payload
    record = result.to_audit()
    _RECENT_BLOCKS.append(record)
    if audit_sink is not None:
        audit_sink.append(record)
    raise OutboundBlocked(result)


def recent_block_audits() -> list:
    """进程内最近的阻断审计。记录不含命中原文。"""
    return list(_RECENT_BLOCKS)


def write_audit(record: dict, stream) -> None:
    """把一条审计写成单行 JSON。调用方应只传入 `to_audit()` 的结果。"""
    stream.write(json.dumps(record, ensure_ascii=False, sort_keys=True) + "\n")


def install_scripts_path(anchor_file: str, parents_to_root: int) -> None:
    """让仓库外脚本能导入 `guards.outbound_guard`。"""
    import sys

    root = Path(anchor_file).resolve().parents[parents_to_root]
    scripts = str(root / "scripts")
    if scripts not in sys.path:
        sys.path.insert(0, scripts)


def _compile_allow_patterns(patterns) -> tuple:
    if not patterns:
        return ()
    compiled = []
    for pattern in list(patterns)[:_MAX_ALLOW_PATTERNS]:
        if isinstance(pattern, str):
            if not pattern or len(pattern) > 80:
                continue
            try:
                compiled.append(re.compile(pattern))
            except re.error:
                continue
        elif hasattr(pattern, "finditer"):
            compiled.append(pattern)
    return tuple(compiled)


def _is_safe_summary(payload) -> bool:
    if not isinstance(payload, dict) or not payload or not set(payload).issubset(_READONLY_KEYS):
        return False
    return all(_safe_summary_value(key, value) for key, value in payload.items())


def _safe_summary_value(key, value) -> bool:
    if value is None or type(value) is bool:
        return True
    if type(value) is int:
        return -1_000_000_000 <= value <= 1_000_000_000
    if type(value) is float:
        return value == value and abs(value) < 1_000_000_000
    if not isinstance(value, str) or len(value) > 40:
        return False
    if key in {"collected_at", "newest_at", "oldest_at"}:
        return _ISO_RE.fullmatch(value) is not None
    if key == "module_code":
        return value == "ai-hub"
    if key == "freshness":
        return value in {"fresh", "stale", "unknown"}
    if key == "consistency":
        return value in {"unknown", "consistent", "inconsistent"}
    if key == "reason_code":
        return value in _REASON_CODES
    return False


def _walk(value, field: str = "payload"):
    if isinstance(value, str):
        yield field, value
        return
    if isinstance(value, bytes):
        yield field, value.decode("utf-8", "replace")
        return
    if isinstance(value, bool) or value is None:
        return
    if isinstance(value, int):
        text = str(value)
        if len(text) >= 11:
            yield field, text
        return
    if isinstance(value, float):
        return
    if isinstance(value, dict):
        for index, (key, item) in enumerate(value.items()):
            if isinstance(key, str) and _FIELD_TOKEN_RE.fullmatch(key):
                token = key
            else:
                token = f"k{index}"
                if isinstance(key, str):
                    yield field + "." + token + "_name", key
            child = f"{field}.{token}" if field else token
            yield from _walk(item, child)
        return
    if isinstance(value, (list, tuple)):
        for index, item in enumerate(value):
            yield from _walk(item, f"{field}[{index}]")


def _scan_text(text: str, field: str, channel: str, extra_allows, limit: int) -> list:
    if not text or limit <= 0:
        return []
    infrastructure_spans = _infrastructure_ignore_spans(text, extra_allows)
    path_spans = _safe_public_url_path_spans(text)
    suppressible_personal_rules = {"bank_card", "cn_mobile", "cn_id", "muse_id_shape"}
    hits: list[ScanHit] = []

    def add(category: str, rule_id: str, start: int, end: int, *, suppressible: bool = False) -> None:
        if len(hits) >= limit or end <= start:
            return
        if suppressible and _covered(start, end, infrastructure_spans):
            return
        if rule_id in suppressible_personal_rules and _covered(start, end, path_spans):
            return
        hit = ScanHit(category, rule_id, field, start, end)
        if hit not in hits:
            hits.append(hit)

    for match in _PRIVATE_KEY_RE.finditer(text):
        add(_CREDENTIAL, "private_key", match.start(), match.end())
    for match in _URL_USERINFO_RE.finditer(text):
        add(_CREDENTIAL, "url_userinfo", match.start(), match.end())
    for match in _URL_RE.finditer(text):
        if _url_has_credential_query(match.group(0)):
            add(_CREDENTIAL, "url_query", match.start(), match.end())
    for rule_id, pattern in _TOKEN_RES:
        for match in pattern.finditer(text):
            value = match.group(1) if match.lastindex else match.group(0)
            if _placeholder(value):
                continue
            add(_CREDENTIAL, rule_id, match.start(), match.end())
    for match in _ASSIGNMENT_RE.finditer(text):
        if _literal_secret(match.group("avalue"), match.group("akey"), text, match.end()):
            add(_CREDENTIAL, "assigned_secret", match.start(), match.end())
    for match in _DOTENV_RE.finditer(text):
        if _literal_secret(match.group("evalue"), match.group("ename"), text, match.end()):
            add(_CREDENTIAL, "dotenv_secret", match.start(), match.end())

    for match in _SENSITIVE_PATH_RE.finditer(text):
        add(_INFRASTRUCTURE, "sensitive_path", match.start(), match.end())
    for match in _STACK_RE.finditer(text):
        add(_INFRASTRUCTURE, "raw_stack", match.start(), match.end())
    for match in _DEBUG_SNAPSHOT_RE.finditer(text):
        add(_INFRASTRUCTURE, "debug_snapshot", match.start(), match.end())
    for match in _IPV4_RE.finditer(text):
        kind = _ipv4_kind(match.group(0))
        if kind:
            add(_INFRASTRUCTURE, kind, match.start(), match.end(), suppressible=True)
    for match in _IPV6_RE.finditer(text):
        if not _ipv6_allowed(match.group(0)):
            add(_INFRASTRUCTURE, "ipv6", match.start(), match.end(), suppressible=True)
    for match in _SSH_COMMAND_RE.finditer(text):
        if not _public_git_host(_host_of(match.group(0))):
            add(_INFRASTRUCTURE, "ssh_target", match.start(), match.end())
    for match in _GIT_SSH_RE.finditer(text):
        if not _public_git_host(match.group(1)):
            add(_INFRASTRUCTURE, "ssh_target", match.start(), match.end())
    for match in _USER_AT_IP_RE.finditer(text):
        if _ipv4_kind(match.group(1)):
            add(_INFRASTRUCTURE, "ssh_target", match.start(), match.end())

    for match in _ID_RE.finditer(text):
        add(_PERSONAL, "cn_id", match.start(), match.end())
    for match in _PHONE_RE.finditer(text):
        add(_PERSONAL, "cn_mobile", match.start(), match.end())
    for match in _CARD_RE.finditer(text):
        digits = re.sub(r"[ -]", "", match.group(0))
        if 13 <= len(digits) <= 19 and _luhn(digits):
            add(_PERSONAL, "bank_card", match.start(), match.end())
    for match in _FIELD_LABEL_RE.finditer(text):
        add(_PERSONAL, "sensitive_field", match.start(), match.end())
    for match in _PARTNER_FIELD_RE.finditer(text):
        add(_PERSONAL, "partner_field", match.start(), match.end())

    for rule_id, pattern in _EMPLOYER_RES:
        for match in pattern.finditer(text):
            add(_EMPLOYER, rule_id, match.start(), match.end())

    if channel == "muse_handoff":
        for rule_id, pattern in _MUSE_KEYWORD_RES:
            for match in pattern.finditer(text):
                add(_PERSONAL if rule_id != "muse_internal" else _EMPLOYER, rule_id, match.start(), match.end())
        for match in _MUSE_LOOSE_ID_RE.finditer(text):
            add(_PERSONAL, "muse_id_shape", match.start(), match.end())
    return hits


def _infrastructure_ignore_spans(text: str, extra_allows) -> list:
    spans = [(match.start(), match.end()) for match in _VERSION_RE.finditer(text)]
    spans.extend((match.start(), match.end()) for match in _DATE_RE.finditer(text))
    spans.extend((match.start(), match.end()) for match in _TICKER_RE.finditer(text))
    for pattern in extra_allows:
        spans.extend((match.start(), match.end()) for match in pattern.finditer(text))
    for match in _URL_RE.finditer(text):
        if _safe_public_url(match.group(0)):
            spans.append((match.start(), match.end()))
    return spans


def _covered(start: int, end: int, spans: list) -> bool:
    return any(span_start <= start and end <= span_end for span_start, span_end in spans)


def _safe_public_url_path_spans(text: str) -> list:
    """Return spans covering the path portion of safe public URLs in *text*."""
    spans = []
    for match in _URL_RE.finditer(text):
        raw = match.group(0)
        trimmed = raw.rstrip(".,;")
        if not _safe_public_url(trimmed):
            continue
        parts = urlsplit(trimmed)
        path = parts.path
        if not path:
            continue
        # scheme://netloc 之后即为 path 起点；rstrip 后的长度需与原文对齐
        prefix_len = len(parts.scheme) + 3 + len(parts.netloc)
        path_start = match.start() + prefix_len
        path_end = min(path_start + len(path), match.start() + len(trimmed))
        if path_end > path_start:
            spans.append((path_start, path_end))
    return spans


def _literal_secret(value: str, key: str, text: str, end: int) -> bool:
    """True when an assignment value looks like a literal secret, not a code reference."""
    if _placeholder(value):
        return False
    if end < len(text) and text[end] == "(":
        return False
    normalized = re.sub(r"[-]", "_", key).lower()
    if value.lower() == normalized or value.lower() == key.lower():
        return False
    return True


def _placeholder(value: str) -> bool:
    token = value.strip().strip("'\"")
    if not token or set(token) <= {"*", "＊", "x", "X"}:
        return True
    if _PLACEHOLDER_RE.fullmatch(token):
        return True
    # 代码引用（os.environ、self.secret_loader）不是写死的凭据值。
    if re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*(?:\.[A-Za-z_][A-Za-z0-9_]*)+", token):
        return True
    return token.startswith(("os.environ", "os.getenv", "self.", "cls.", "None", "True", "False"))


def _safe_public_url(url: str) -> bool:
    trimmed = url.rstrip(".,;")
    parts = urlsplit(trimmed)
    if parts.scheme not in {"http", "https"} or not parts.hostname:
        return False
    if parts.username is not None or parts.password is not None or "@" in parts.netloc:
        return False
    if _ipv4_kind(parts.hostname) or ":" in parts.hostname:
        return False
    if _url_has_credential_query(trimmed):
        return False
    fragment = parts.fragment.lower()
    return not any(marker in fragment for marker in ("token=", "key=", "secret=", "password="))


def _url_has_credential_query(url: str) -> bool:
    parts = urlsplit(url.rstrip(".,;"))
    for key, _value in parse_qsl(parts.query, keep_blank_values=True):
        if key.lower() in _CREDENTIAL_QUERY_KEYS:
            return True
    return False


def _ipv4_kind(text: str) -> str | None:
    parts = text.split(".")
    if len(parts) != 4:
        return None
    numbers = []
    for part in parts:
        if not part.isdigit() or (len(part) > 1 and part.startswith("0")):
            return None
        number = int(part)
        if number > 255:
            return None
        numbers.append(number)
    first, second, _, _ = numbers
    if numbers == [0, 0, 0, 0] or numbers == [255, 255, 255, 255] or first == 127 or 224 <= first <= 239:
        return None
    if first == 10 or (first == 172 and 16 <= second <= 31) or (first == 192 and second == 168):
        return "ipv4_private"
    if first == 169 and second == 254 or (first == 100 and 64 <= second <= 127):
        return "ipv4_private"
    return "ipv4_public"


def _ipv6_allowed(text: str) -> bool:
    lowered = text.lower()
    return lowered in {"::", "::1"} or lowered.startswith("2001:db8")


def _host_of(value: str) -> str:
    if "@" not in value:
        host = value.split("://", 1)[-1]
    else:
        host = value.split("@", 1)[1]
    host = host.split("/", 1)[0].split(":", 1)[0]
    return host.strip("[]").lower()


def _public_git_host(host: str) -> bool:
    return host in _PUBLIC_GIT_HOSTS


def _luhn(digits: str) -> bool:
    total = 0
    for index, char in enumerate(reversed(digits)):
        number = ord(char) - 48
        if index % 2 == 1:
            number *= 2
            if number > 9:
                number -= 9
        total += number
    return total % 10 == 0
