
#!/usr/bin/env python3
"""ops_journal：全程运维记录（B4）库与 CLI。

硬口径（详见 docs/ops-journal.md 与 AGENTS.md）：
- 记录只写本机、不进公开仓库。目录取环境变量 AI_HUB_OPS_JOURNAL_DIR，
  缺省 /workspace/ops-journal；目录 700，月文件 journal-YYYY-MM.jsonl 600。
- 追加为单行原子写（O_APPEND，一次 os.write 一行）并用 fcntl.flock 互斥。
- 未知用量记 null/缺测，严禁用 0 冒充；不静默切流；搜索默认 none。
- weekly-summary 与 redact-file 的输出全部先经 redact_text 脱敏。
"""

from __future__ import annotations

import argparse
import fcntl
import json
import os
import re
import sys
from collections import Counter
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

CST = timezone(timedelta(hours=8))  # 北京时间 +08:00
ENV_JOURNAL_DIR = "AI_HUB_OPS_JOURNAL_DIR"
DEFAULT_JOURNAL_DIR = "/workspace/ops-journal"

RESULT_VALUES = ("ok", "partial", "failed", "stopped")
SOURCE_VALUES = ("live", "backfill")
TEXT_FIELDS = ("msg_id", "command", "intent", "playbook", "route", "search_strategy", "notes")
LIST_TEXT_FIELDS = ("tools", "models", "corrections")
FAILURE_KEYS = ("step", "error", "handling")
BASELINE_USAGE_KEYS = ("tokens", "calls")

_STAT_KEYS = (
    "removed_lines_company",
    "removed_lines_partner",
    "removed_lines",
    "ipv4",
    "ipv6",
    "email",
    "phone",
    "long_number",
    "amount",
    "token",
    "query_token",
    "userinfo",
)

# ---------------------------------------------------------------------------
# 脱敏（redact）
# ---------------------------------------------------------------------------

_COMPANY_LINE_KEYWORDS = ("人保", "中国人民保险", "保单", "理赔内部")
_PARTNER_LINE_KEYWORDS = ("伴侣", "老婆", "女友", "男友", "对象", "媳妇", "爱人")

_BEARER_RE = re.compile(r"Bearer\s+[A-Za-z0-9._~+/=\-]+")
_TOKEN_RES = (
    re.compile(r"\bsk-[A-Za-z0-9_\-]{8,}"),
    re.compile(r"\bghp_[A-Za-z0-9]{8,}"),
    re.compile(r"\bgho_[A-Za-z0-9]{8,}"),
    re.compile(r"\bgithub_pat_[A-Za-z0-9_]{8,}"),
    re.compile(r"\bAKIA[0-9A-Z]{8,}"),
    re.compile(r"\bxox[bp]-[A-Za-z0-9\-]{8,}"),
)
_USERINFO_RE = re.compile(r"(?<=//)([A-Za-z0-9_.\-]+):([^\s@/]+)@")
_QUERY_KV_RE = re.compile(r"([?&])([A-Za-z0-9_.\-]+)=([^&\s#]+)")
_QUERY_SECRET_WORDS = {
    "token", "tokens", "key", "keys", "apikey", "secret", "secrets",
    "password", "passwd", "auth", "signature", "sig", "session", "sessionid",
    "credential", "credentials", "code", "access",
}
_QUERY_SECRET_PREFIXES = (
    "token", "secret", "passw", "auth", "apikey", "api_key",
    "credential", "signature", "session", "access_key", "accesskey",
)
_EMAIL_RE = re.compile(r"[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}")
_IPV4_RE = re.compile(r"(?<![\d.])(?:\d{1,3}\.){3}\d{1,3}(?![\d.])")
_IPV6_RE = re.compile(
    r"(?<![\w:.])(?:"
    r"(?:[0-9A-Fa-f]{1,4}:){7}[0-9A-Fa-f]{1,4}"
    r"|(?:[0-9A-Fa-f]{1,4}:){1,7}:"
    r"|(?:[0-9A-Fa-f]{1,4}:){1,6}:[0-9A-Fa-f]{1,4}"
    r"|(?:[0-9A-Fa-f]{1,4}:){1,5}(?::[0-9A-Fa-f]{1,4}){1,2}"
    r"|(?:[0-9A-Fa-f]{1,4}:){1,4}(?::[0-9A-Fa-f]{1,4}){1,3}"
    r"|(?:[0-9A-Fa-f]{1,4}:){1,3}(?::[0-9A-Fa-f]{1,4}){1,4}"
    r"|(?:[0-9A-Fa-f]{1,4}:){1,2}(?::[0-9A-Fa-f]{1,4}){1,5}"
    r"|[0-9A-Fa-f]{1,4}:(?::[0-9A-Fa-f]{1,4}){1,6}"
    r"|::(?:[Ff]{4}(?::0{1,4})?:)?(?:\d{1,3}\.){3}\d{1,3}"
    r"|(?:[0-9A-Fa-f]{1,4}:){1,4}:(?:\d{1,3}\.){3}\d{1,3}"
    r")(?![\w:.])"
)
_AMOUNT_PREFIX_RE = re.compile(r"(?:¥|￥|CNY|USD|\$)\s*\d[\d,]*(?:\.\d+)?")
_AMOUNT_SUFFIX_RE = re.compile(r"\d[\d,]*(?:\.\d+)?\s*(?:元|CNY|USD)")
_LONG_NUMBER_RE = re.compile(r"(?<!\d)\d{13,}(?!\d)")
_PHONE_RE = re.compile(r"(?<!\d)1[3-9]\d{9}(?!\d)")
# 32 位以上十六进制 / base64 串（不含连字符，避免误伤 kebab-case 文件名）
_LONG_SECRET_RE = re.compile(r"(?<![A-Za-z0-9+/=_])[A-Za-z0-9+/=_]{32,}(?![A-Za-z0-9+/=_])")


def _new_stats() -> Dict[str, int]:
    return {key: 0 for key in _STAT_KEYS}


def _merge_stats(target: Dict[str, int], extra: Dict[str, int]) -> None:
    for key, value in extra.items():
        if key in target:
            target[key] += int(value)


def _is_private_ipv4(octets: List[int]) -> bool:
    first, second = octets[0], octets[1]
    return (
        first == 127
        or first == 10
        or (first == 172 and 16 <= second <= 31)
        or (first == 192 and second == 168)
    )


def redact_text(text: str) -> Tuple[str, Dict[str, int]]:
    """脱敏任意文本，返回 (脱敏后文本, 统计)。

    ① 整行剔除：含雇主内部关键词（人保/中国人民保险/保单/理赔内部，及任意大小写
    PICC）的行、含伴侣关键词的行，整行删除并分别计数。
    ② 替换：公网 IPv4（保留 127/10/172.16-31/192.168）、IPv6、邮箱、大陆手机号、
    13 位以上卡号/长数字、金额、常见令牌、URL 可疑 query 参数、user:password@ 的
    密码部分。未知一律替换为占位符，不做猜测。
    """
    if not isinstance(text, str):
        raise ValueError("redact_text 只接受 str")
    stats = _new_stats()

    kept_lines: List[str] = []
    for line in text.splitlines():
        lowered = line.lower()
        if any(k in line for k in _COMPANY_LINE_KEYWORDS) or "picc" in lowered:
            stats["removed_lines_company"] += 1
            continue
        if any(k in line for k in _PARTNER_LINE_KEYWORDS):
            stats["removed_lines_partner"] += 1
            continue
        kept_lines.append(line)
    body = "\n".join(kept_lines)

    def _query_kv_repl(match: "re.Match[str]") -> str:
        name = match.group(2)
        parts = [p for p in re.split(r"[._\-]", name.lower()) if p]
        hit = any(p in _QUERY_SECRET_WORDS for p in parts) or any(
            p.startswith(_QUERY_SECRET_PREFIXES) for p in parts
        )
        if hit:
            stats["query_token"] += 1
            return f"{match.group(1)}{name}=<redacted>"
        return match.group(0)

    def _ipv4_repl(match: "re.Match[str]") -> str:
        ip = match.group(0)
        try:
            octets = [int(part) for part in ip.split(".")]
        except ValueError:
            return ip
        if any(o > 255 or o < 0 for o in octets):
            return ip
        if _is_private_ipv4(octets):
            return ip
        stats["ipv4"] += 1
        return "<ip>"

    body, n = _BEARER_RE.subn("Bearer <token>", body)
    stats["token"] += n
    for rx in _TOKEN_RES:
        body, n = rx.subn("<token>", body)
        stats["token"] += n
    # user:password@ → user:<password>@；用 \x00 暂挡，避免后续邮箱规则二次匹配
    body, n = _USERINFO_RE.subn(lambda m: f"{m.group(1)}:<password>\x00@", body)
    stats["userinfo"] += n
    body = _QUERY_KV_RE.sub(_query_kv_repl, body)
    body, n = _EMAIL_RE.subn("<email>", body)
    stats["email"] += n
    body = _IPV4_RE.sub(_ipv4_repl, body)
    body, n = _IPV6_RE.subn("<ipv6>", body)
    stats["ipv6"] += n
    body, n = _AMOUNT_PREFIX_RE.subn("<amount>", body)
    stats["amount"] += n
    body, n = _AMOUNT_SUFFIX_RE.subn("<amount>", body)
    stats["amount"] += n
    body, n = _LONG_NUMBER_RE.subn("<long-number>", body)
    stats["long_number"] += n
    body, n = _PHONE_RE.subn("<phone>", body)
    stats["phone"] += n
    body, n = _LONG_SECRET_RE.subn("<token>", body)
    stats["token"] += n
    body = body.replace("\x00@", "@")
    stats["removed_lines"] = stats["removed_lines_company"] + stats["removed_lines_partner"]
    return body, stats


# ---------------------------------------------------------------------------
# 记录与追加
# ---------------------------------------------------------------------------


def now_cst_iso() -> str:
    return datetime.now(CST).replace(microsecond=0).isoformat()


def _parse_ts(value: str) -> datetime:
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError as exc:
        raise ValueError(f"ts 不是合法 ISO8601 时间: {value!r}") from exc
    if parsed.tzinfo is None:
        raise ValueError(f"ts 必须带时区（建议 +08:00）: {value!r}")
    return parsed


def journal_dir() -> Path:
    raw = os.environ.get(ENV_JOURNAL_DIR, "").strip()
    return Path(raw) if raw else Path(DEFAULT_JOURNAL_DIR)


def ensure_journal_dir() -> Path:
    base = journal_dir()
    base.mkdir(parents=True, exist_ok=True)
    os.chmod(base, 0o700)
    return base


def month_file(day: date, base: Path) -> Path:
    return base / f"journal-{day.year:04d}-{day.month:02d}.jsonl"


def normalize_record(raw: Any) -> Dict[str, Any]:
    """字段白名单校验：缺字段记 null（ts 例外，追加时补记录时刻）。"""
    if not isinstance(raw, dict):
        raise ValueError("记录必须是 JSON 对象")
    rec: Dict[str, Any] = {}
    for field in TEXT_FIELDS:
        value = raw.get(field)
        if value is not None and not isinstance(value, str):
            raise ValueError(f"字段 {field} 必须是字符串或 null")
        rec[field] = value
    for field in LIST_TEXT_FIELDS:
        value = raw.get(field)
        if value is None:
            rec[field] = None
        elif isinstance(value, list) and all(isinstance(item, str) for item in value):
            rec[field] = list(value)
        else:
            raise ValueError(f"字段 {field} 必须是字符串列表或 null")
    result = raw.get("result")
    if result is not None and result not in RESULT_VALUES:
        raise ValueError("result 只能是 ok/partial/failed/stopped 或 null")
    rec["result"] = result
    failures = raw.get("failures")
    if failures is None:
        rec["failures"] = None
    elif not isinstance(failures, list):
        raise ValueError("failures 必须是列表或 null")
    else:
        normalized_failures = []
        for item in failures:
            if not isinstance(item, dict):
                raise ValueError("failures 条目必须是含 step/error/handling 的对象")
            entry = {}
            for key in FAILURE_KEYS:
                value = item.get(key)
                if value is not None and not isinstance(value, str):
                    raise ValueError(f"failures.{key} 必须是字符串或 null")
                entry[key] = value
            normalized_failures.append(entry)
        rec["failures"] = normalized_failures
    usage = raw.get("usage_estimate")
    if usage is None:
        rec["usage_estimate"] = None
    elif not isinstance(usage, dict):
        raise ValueError("usage_estimate 必须是对象或 null")
    else:
        clean_usage: Dict[str, Any] = {}
        for key, value in usage.items():
            if not isinstance(key, str):
                raise ValueError("usage_estimate 键必须是字符串")
            if value is None:
                clean_usage[key] = None
            elif isinstance(value, bool) or not isinstance(value, (int, float)):
                raise ValueError("usage_estimate 数值必须是数字或 null（未知记 null，不得用 0 冒充）")
            else:
                clean_usage[key] = value
        rec["usage_estimate"] = clean_usage
    new_problem = raw.get("new_problem")
    if new_problem is not None and not isinstance(new_problem, bool):
        raise ValueError("new_problem 必须是 bool 或 null")
    rec["new_problem"] = new_problem
    source = raw.get("source")
    if source is not None and source not in SOURCE_VALUES:
        raise ValueError("source 只能是 live/backfill 或 null")
    rec["source"] = source
    ts = raw.get("ts")
    if ts is None:
        rec["ts"] = now_cst_iso()  # 追加时补记录时刻（北京时间）
    elif isinstance(ts, str):
        # 写入前统一转 +08:00 存储，便于 grep 与人工排查
        rec["ts"] = _parse_ts(ts).astimezone(CST).replace(microsecond=0).isoformat()
    else:
        raise ValueError("ts 必须是带时区的 ISO8601 字符串")
    return rec


def append_alert_event(alert: dict) -> Path:
    """Thin wrapper: write an alert into var/alerts/inbox.json via alerts_inbox."""
    try:
        import alerts_inbox
    except ImportError as exc:  # pragma: no cover
        raise RuntimeError("alerts_inbox unavailable") from exc
    return alerts_inbox.append_alert(alert)


def append_record(raw: Any) -> Path:
    """追加一条记录：O_APPEND 单行写 + flock 互斥，写后确保 600。"""
    rec = normalize_record(raw)
    base = ensure_journal_dir()
    day = _parse_ts(rec["ts"]).astimezone(CST).date()
    path = month_file(day, base)
    line = json.dumps(rec, ensure_ascii=False, separators=(",", ":")) + "\n"
    data = line.encode("utf-8")
    # 单行 ≤4096 字节时依赖 O_APPEND 内核原子性；超过 4096 字节的行依赖
    # 文件级 flock 串行化，二者共同保证「一次 os.write 一行」不交错不丢条
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        os.write(fd, data)
    finally:
        fcntl.flock(fd, fcntl.LOCK_UN)
        os.close(fd)
    os.chmod(path, 0o600)
    return path


def default_week_start(today: Optional[date] = None) -> date:
    """默认汇总窗口起点：上一自然周的周一（+08:00）。"""
    today = today or datetime.now(CST).date()
    return today - timedelta(days=today.weekday()) - timedelta(days=7)


def _month_files_covering(start_dt: datetime, end_dt: datetime, base: Path) -> List[Path]:
    paths: List[Path] = []
    year, month = start_dt.year, start_dt.month
    while (year, month) <= (end_dt.year, end_dt.month):
        path = month_file(date(year, month, 1), base)
        if path.exists():
            paths.append(path)
        month += 1
        if month > 12:
            year, month = year + 1, 1
    return paths


# ---------------------------------------------------------------------------
# 周汇总
# ---------------------------------------------------------------------------


def _counter_table(counter: Counter) -> List[str]:
    if not counter:
        return ["- 无"]
    rows = ["| 项目 | 次数 |", "| --- | --- |"]
    for key, count in counter.most_common():
        rows.append(f"| {key} | {count} |")
    return rows


def _format_number(value: Any) -> str:
    if isinstance(value, int):
        return str(value)
    return format(value, "g")


def build_weekly_summary(week_start: date, days: int = 7) -> Tuple[str, Dict[str, Any]]:
    """生成周汇总 Markdown 文本与统计信息；所有自由文本先脱敏。"""
    if not isinstance(days, int) or days < 1:
        raise ValueError("days 必须是正整数")
    start_dt = datetime(week_start.year, week_start.month, week_start.day, tzinfo=CST)
    end_dt = start_dt + timedelta(days=days)

    records: List[Dict[str, Any]] = []
    broken = 0
    base = journal_dir()
    if base.is_dir():
        for path in _month_files_covering(start_dt, end_dt, base):
            try:
                content = path.read_text(encoding="utf-8")
            except OSError:
                broken += 1
                continue
            for line in content.splitlines():
                line = line.strip()
                if not line:
                    continue
                try:
                    rec = json.loads(line)
                except json.JSONDecodeError:
                    broken += 1
                    continue
                if not isinstance(rec, dict):
                    broken += 1
                    continue
                ts = rec.get("ts")
                if not isinstance(ts, str):
                    broken += 1
                    continue
                try:
                    dt = _parse_ts(ts)
                except ValueError:
                    broken += 1
                    continue
                if start_dt <= dt < end_dt:
                    records.append(rec)

    agg = _new_stats()

    def R(value: Any) -> str:
        """脱敏自由文本；null → (null)，脱敏后为空 → (已脱敏)。"""
        if value is None:
            return "(null)"
        redacted, sub_stats = redact_text(str(value))
        _merge_stats(agg, sub_stats)
        joined = " / ".join(part for part in redacted.splitlines() if part.strip())
        return joined.strip() or "(已脱敏)"

    result_c: Counter = Counter()
    intent_c: Counter = Counter()
    playbook_c: Counter = Counter()
    route_c: Counter = Counter()
    tools_c: Counter = Counter()
    models_c: Counter = Counter()
    failure_c: Counter = Counter()
    new_problems: List[Dict[str, Any]] = []
    corrections: List[str] = []
    usage_totals: Counter = Counter()
    usage_missing: Counter = Counter()

    for rec in records:
        result_c[R(rec.get("result"))] += 1
        intent_c[R(rec.get("intent"))] += 1
        playbook_c[R(rec.get("playbook"))] += 1
        route_c[R(rec.get("route"))] += 1
        tools = rec.get("tools")
        if isinstance(tools, list):
            for tool in tools:
                if tool is not None:
                    tools_c[R(tool)] += 1
        models = rec.get("models")
        if isinstance(models, list):
            for model in models:
                if model is not None:
                    models_c[R(model)] += 1
        failures = rec.get("failures")
        if isinstance(failures, list):
            for item in failures:
                if isinstance(item, dict):
                    failure_c[(str(item.get("step")), str(item.get("handling")))] += 1
        if rec.get("new_problem") is True:
            new_problems.append(rec)
        corr = rec.get("corrections")
        if isinstance(corr, list):
            for item in corr:
                if item is not None:
                    corrections.append(str(item))
        usage = rec.get("usage_estimate")
        if isinstance(usage, dict):
            # 只累加非 null；null / 缺项记缺测，不用 0 冒充
            for key in set(usage) | set(BASELINE_USAGE_KEYS):
                value = usage.get(key)
                if isinstance(value, bool) or not isinstance(value, (int, float)):
                    usage_missing[key] += 1
                else:
                    usage_totals[key] += value
        else:
            for key in BASELINE_USAGE_KEYS:
                usage_missing[key] += 1

    end_inclusive = week_start + timedelta(days=days - 1)
    lines: List[str] = []
    lines.append("# 运维全程记录周报")
    lines.append("")
    lines.append(f"- 周期: {week_start.isoformat()} ~ {end_inclusive.isoformat()}（{days} 天，+08:00）")
    lines.append(f"- 生成时间: {now_cst_iso()}")
    lines.append(f"- 命令总数: {len(records)}")
    lines.append(f"- 不可解析/不合格条目: {broken}")
    lines.append("")
    for title, counter in (
        ("按结果分布", result_c),
        ("按意图分布", intent_c),
        ("按 playbook 分布", playbook_c),
        ("按路由出口分布", route_c),
    ):
        lines.append(f"## {title}")
        lines.append("")
        lines.extend(_counter_table(counter))
        lines.append("")
    lines.append("## 工具调用次数")
    lines.append("")
    lines.extend(_counter_table(tools_c))
    lines.append("")
    lines.append("## 模型调用次数")
    lines.append("")
    lines.extend(_counter_table(models_c))
    lines.append("")
    lines.append("## 失败 Top（step + handling）")
    lines.append("")
    if failure_c:
        lines.append("| step | handling | 次数 |")
        lines.append("| --- | --- | --- |")
        for (step, handling), count in failure_c.most_common(10):
            lines.append(f"| {R(step)} | {R(handling)} | {count} |")
    else:
        lines.append("- 无")
    lines.append("")
    lines.append("## 新问题")
    lines.append("")
    if new_problems:
        for rec in new_problems:
            ts = rec.get("ts") or "(null)"
            lines.append(f"- {ts} | 命令: {R(rec.get('command'))} | 说明: {R(rec.get('notes'))}")
    else:
        lines.append("- 无")
    lines.append("")
    lines.append("## 宪睿纠正")
    lines.append("")
    if corrections:
        for item in corrections:
            lines.append(f"- {R(item)}")
    else:
        lines.append("- 无")
    lines.append("")
    lines.append("## 用量估计（只累加非 null）")
    lines.append("")
    lines.append("| 项目 | 累计 | 缺测条数 |")
    lines.append("| --- | --- | --- |")
    ordered_keys = list(BASELINE_USAGE_KEYS) + sorted(
        k for k in (set(usage_totals) | set(usage_missing)) if k not in BASELINE_USAGE_KEYS
    )
    for key in ordered_keys:
        lines.append(f"| {key} | {_format_number(usage_totals.get(key, 0))} | {usage_missing.get(key, 0)} |")
    lines.append("")
    lines.append("未知用量记缺测（null），不用 0 冒充；不自动付费。")
    lines.append("")
    lines.append("## 固定提问（Gemini / ChatGPT）")
    lines.append("")
    lines.append("请据此提出架构优化建议：固定化执行、减少用量、新问题兜底。")
    lines.append("")
    lines.append("（Gemini / ChatGPT 仅在宪睿点名审阅例外时使用；外发内容为本周报的脱敏文本。）")
    lines.append("")
    lines.append("## 脱敏统计")
    lines.append("")
    lines.append(
        f"- 剔除行数: {agg['removed_lines']}"
        f"（公司内部相关 {agg['removed_lines_company']} / 伴侣相关 {agg['removed_lines_partner']}）"
    )
    replaced = [
        f"{key}={agg[key]}"
        for key in ("ipv4", "ipv6", "email", "phone", "long_number", "amount", "token", "query_token", "userinfo")
        if agg[key]
    ]
    lines.append("- 替换: " + (", ".join(replaced) if replaced else "无"))
    text = "\n".join(lines) + "\n"

    info: Dict[str, Any] = {
        "window_start": week_start.isoformat(),
        "window_days": days,
        "total": len(records),
        "broken": broken,
        "result_counts": dict(result_c),
        "intent_counts": dict(intent_c),
        "playbook_counts": dict(playbook_c),
        "route_counts": dict(route_c),
        "tool_counts": dict(tools_c),
        "model_counts": dict(models_c),
        "failure_top": [(step, handling, n) for (step, handling), n in failure_c.most_common(10)],
        "new_problem_count": len(new_problems),
        "correction_count": len(corrections),
        "usage_totals": dict(usage_totals),
        "usage_missing": dict(usage_missing),
        "redact_stats": dict(agg),
    }
    return text, info


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def _parse_payloads(raw_text: str) -> List[Any]:
    text = raw_text.strip()
    if not text:
        return []
    try:
        obj = json.loads(text)
    except json.JSONDecodeError:
        payloads: List[Any] = []
        for lineno, line in enumerate(text.splitlines(), 1):
            line = line.strip()
            if not line:
                continue
            try:
                payloads.append(json.loads(line))
            except json.JSONDecodeError as exc:
                raise ValueError(f"第 {lineno} 行不是合法 JSON: {exc}") from exc
        return payloads
    if isinstance(obj, dict):
        return [obj]
    if isinstance(obj, list):
        return list(obj)
    raise ValueError("输入顶层必须是 JSON 对象、对象数组或 JSONL")


def _cmd_append(args: argparse.Namespace) -> int:
    if args.json_path == "-":
        raw_text = sys.stdin.read()
    else:
        path = Path(args.json_path)
        if not path.exists():
            print(f"ops_journal: 找不到文件 {path}", file=sys.stderr)
            return 1
        raw_text = path.read_text(encoding="utf-8")
    try:
        payloads = _parse_payloads(raw_text)
    except ValueError as exc:
        print(f"ops_journal: 输入解析失败: {exc}", file=sys.stderr)
        return 1
    if not payloads:
        print("ops_journal: 未解析到任何记录", file=sys.stderr)
        return 1
    last_path: Optional[Path] = None
    for index, obj in enumerate(payloads, 1):
        try:
            last_path = append_record(obj)
        except ValueError as exc:
            print(f"ops_journal: 第 {index} 条记录不合法: {exc}", file=sys.stderr)
            return 1
    print(f"已追加 {len(payloads)} 条记录；最后写入: {last_path}")
    return 0


def _cmd_weekly(args: argparse.Namespace) -> int:
    if args.week_start:
        try:
            week_start = date.fromisoformat(args.week_start)
        except ValueError:
            print("ops_journal: --week-start 必须是 YYYY-MM-DD", file=sys.stderr)
            return 1
    else:
        week_start = default_week_start()
    if args.days < 1:
        print("ops_journal: --days 必须是正整数", file=sys.stderr)
        return 1
    text, _info = build_weekly_summary(week_start, args.days)
    if args.out:
        out_path = Path(args.out)
        if str(out_path.parent):
            out_path.parent.mkdir(parents=True, exist_ok=True)
    else:
        out_path = ensure_journal_dir() / f"weekly-summary-{week_start.isoformat()}.md"
    out_path.write_text(text, encoding="utf-8")
    os.chmod(out_path, 0o600)
    print(out_path)
    return 0


def _cmd_redact(args: argparse.Namespace) -> int:
    in_path = Path(args.input)
    if not in_path.exists():
        print(f"ops_journal: 找不到文件 {in_path}", file=sys.stderr)
        return 1
    content = in_path.read_text(encoding="utf-8", errors="replace")
    redacted, stats = redact_text(content)
    if args.out:
        out_path = Path(args.out)
        if str(out_path.parent):
            out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(redacted, encoding="utf-8")
        os.chmod(out_path, 0o600)
        print(f"已脱敏输出: {out_path}")
    else:
        sys.stdout.write(redacted)
        if not redacted.endswith("\n"):
            sys.stdout.write("\n")
    print(json.dumps(stats, ensure_ascii=False), file=sys.stderr)
    return 0


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        prog="ops_journal",
        description="全程运维记录（只存本机）：追加 / 周汇总 / 脱敏。未知用量记 null，不用 0 冒充。",
    )
    parser.add_argument(
        "--dir",
        default=None,
        help=f"记录目录；默认读环境变量 {ENV_JOURNAL_DIR} 或 {DEFAULT_JOURNAL_DIR}",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_append = sub.add_parser("append", help="追加一条或多条记录（JSON 对象 / 对象数组 / JSONL）")
    p_append.add_argument("--json", dest="json_path", default="-", help="输入文件路径；- 或缺省表示 stdin")

    p_week = sub.add_parser("weekly-summary", help="生成周汇总 Markdown（已脱敏，输出 600）")
    p_week.add_argument("--week-start", default=None, help="周起始日期 YYYY-MM-DD；默认上一周的周一（+08:00）")
    p_week.add_argument("--days", type=int, default=7, help="窗口天数，默认 7")
    p_week.add_argument("--out", default=None, help="输出路径；缺省写入记录目录")

    p_red = sub.add_parser("redact-file", help="对任意文本文件做脱敏输出（历史回填用）")
    p_red.add_argument("input", help="输入文本文件")
    p_red.add_argument("--out", default=None, help="输出文件；缺省打印到 stdout")

    args = parser.parse_args(argv)
    if args.dir:
        os.environ[ENV_JOURNAL_DIR] = args.dir

    try:
        if args.command == "append":
            return _cmd_append(args)
        if args.command == "weekly-summary":
            return _cmd_weekly(args)
        return _cmd_redact(args)
    except ValueError as exc:
        print(f"ops_journal: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
