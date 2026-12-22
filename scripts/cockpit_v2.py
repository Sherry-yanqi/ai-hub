"""ai-hub 驾驶舱 V2 后端。

新版驾驶舱页签 + 顶部状态栏：
    overview / decision / tasks / architecture / ops / panorama / commander

仅依赖 Python 标准库。所有数据经由 dash（DashboardData 实例）获取；
外部探针（subprocess / TCP / TLS）通过模块级 RUNNER、TCP_PROBE、TLS_PROBE
注入，便于单元测试替换。任何内部异常都不会从 build() 抛出
（未知 section 除外，抛 FileNotFoundError）。
"""

from __future__ import annotations

import json
import os
import re
import shutil
import socket
import sqlite3
import ssl
import subprocess
import sys
import tempfile
import time
from datetime import datetime, timedelta, timezone
from importlib.util import module_from_spec, spec_from_file_location
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple
from urllib.parse import urlparse

if __package__:
    from . import commander_briefing
    from . import overseas_queue_blocks
    from . import panorama_report
else:
    import commander_briefing
    import overseas_queue_blocks
    import panorama_report

# ---------------------------------------------------------------------------
# 可注入探针（测试可替换）
# ---------------------------------------------------------------------------

RUNNER: Callable[..., Any] = subprocess.run


def _default_tcp_probe(host: str, port: int) -> bool:
    """TCP 连通性探测（默认实现）。"""
    try:
        with socket.create_connection((host, port), timeout=2):
            return True
    except Exception:
        return False


TCP_PROBE: Callable[[str, int], bool] = _default_tcp_probe


def _default_tls_probe() -> Optional[datetime]:
    """探测本机 443 HTTPS 证书，仅返回 notAfter（UTC）。

    绝不返回 subject / SAN / issuer（其中可能含 IP）。
    """
    try:
        ctx = ssl.create_default_context()
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE
        with socket.create_connection(("127.0.0.1", 443), timeout=3) as sock:
            with ctx.wrap_socket(sock) as ssock:
                der = ssock.getpeercert(binary_form=True)
        if not der:
            return None
        pem = ssl.DER_cert_to_PEM_cert(der)
        fd, tmp = tempfile.mkstemp(prefix="cockpit_tls_", suffix=".pem")
        try:
            with os.fdopen(fd, "w", encoding="ascii") as fh:
                fh.write(pem)
            info = ssl._ssl._test_decode_cert(tmp)  # type: ignore[attr-defined]
        finally:
            try:
                os.unlink(tmp)
            except OSError:
                pass
        ts = ssl.cert_time_to_seconds(info.get("notAfter", ""))
        return datetime.fromtimestamp(ts, tz=timezone.utc)
    except Exception:
        return None


TLS_PROBE: Callable[[], Optional[datetime]] = _default_tls_probe

# ---------------------------------------------------------------------------
# 常量与时间工具
# ---------------------------------------------------------------------------

UTC = timezone.utc
CN_TZ = timezone(timedelta(hours=8))

SCHEMA = "cockpit_v2"
DAILY_LIMIT_HOURS = 36.0
WEEKLY_LIMIT_DAYS = 8.0
OVERDUE_HOURS = 12.0

_STATUS_LABEL = {"ok": "正常", "stale": "过期", "missing": "缺失"}
_HEALTH_LABEL = {"ok": "系统正常", "warn": "有风险", "error": "有故障"}
_NODE_STATUS_LABEL = {"live": "已上线", "running": "运行中", "planned": "规划中", "degraded": "异常/过期"}
_SVC_STATUS_LABEL = {"up": "运行中", "down": "已停止", "unknown": "未知"}
_FLOW_LABEL = {
    "dispatched": "已派发待执行",
    "submitted": "已交卷待审",
    "acked": "已回执完成",
    "failed": "回执失败",
    "expired": "已过期",
}
_GUARDRAIL_MAP = {"ok": "正常", "pass": "正常", "warn": "关注", "block": "护栏拦截"}
_SOURCE_LABELS = {
    "muse": "Muse 交卷",
    "wechat": "公众号",
    "research": "研报",
    "sector": "板块研报",
    "trend": "热榜",
    "pr": "PR 评审",
}


def _parse_dt(value: Any) -> Optional[datetime]:
    """宽容解析 ISO8601 时间（含 Z / +08:00），统一转 UTC；失败返回 None。"""
    if not isinstance(value, str) or not value.strip():
        return None
    s = value.strip()
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(s)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC)


def _iso_utc(dt: datetime) -> str:
    return dt.astimezone(UTC).isoformat(timespec="seconds")


def _cn(dt: datetime) -> str:
    return dt.astimezone(CN_TZ).strftime("%m-%d %H:%M")


def assess_artifact(updated_at: Optional[datetime], cadence: str, now: datetime) -> str:
    """核心新鲜度判定：日更 36h（含边界）、周更 8 天（含边界）。"""
    if updated_at is None:
        return "missing"
    age = (now - updated_at).total_seconds()
    limit = DAILY_LIMIT_HOURS * 3600 if cadence == "daily" else WEEKLY_LIMIT_DAYS * 86400
    return "ok" if age <= limit else "stale"


# ---------------------------------------------------------------------------
# 文件定位与读取
# ---------------------------------------------------------------------------


def _find(dash: Any, rel: str) -> Path:
    """定位相对路径文件：优先 dash._published_file，其次 vault / root。

    拒绝符号链接与包含 .. 的路径。
    """
    rel_path = Path(rel)
    if rel.startswith("/") or ".." in rel_path.parts:
        raise FileNotFoundError(rel)
    published = getattr(dash, "_published_file", None)
    if callable(published):
        try:
            cand = Path(published(rel))
            if cand.is_file() and not cand.is_symlink():
                return cand
        except FileNotFoundError:
            pass
        except (OSError, ValueError, TypeError, KeyError) as exc:
            print(f"published file lookup: {type(exc).__name__}", file=sys.stderr)
    for base in (getattr(dash, "vault", None), getattr(dash, "root", None)):
        if not base:
            continue
        cand = Path(base) / rel
        try:
            if cand.is_file() and not cand.is_symlink():
                return cand
        except OSError:
            continue
    raise FileNotFoundError(rel)


def _find_dir(dash: Any, rel: str) -> Optional[Path]:
    rel_path = Path(rel)
    if rel.startswith("/") or ".." in rel_path.parts:
        return None
    for base in (getattr(dash, "vault", None), getattr(dash, "root", None)):
        if not base:
            continue
        cand = Path(base) / rel
        try:
            if cand.is_dir() and not cand.is_symlink():
                return cand
        except OSError:
            continue
    return None


def _read_json(path: Path) -> Optional[Any]:
    try:
        return json.loads(path.read_text(encoding="utf-8", errors="replace"))
    except (OSError, ValueError, RecursionError) as exc:
        print(f"dashboard JSON read: {type(exc).__name__}", file=sys.stderr)
        return None


def _mtime(path: Path) -> datetime:
    return datetime.fromtimestamp(path.stat().st_mtime, tz=UTC)


def _safe_dash_read(dash: Any, source: str) -> Optional[Any]:
    try:
        return dash.read(source)
    except Exception:
        return None


def _dash_github_latest(dash: Any) -> Optional[dict]:
    try:
        data = dash.github.latest()
        return data if isinstance(data, dict) else None
    except Exception:
        return None


def _dash_cached_pulls(dash: Any) -> Optional[dict]:
    try:
        data = dash._cached_pulls()
        return data if isinstance(data, dict) else None
    except Exception:
        return None


# ---------------------------------------------------------------------------
# 脱敏红线
# ---------------------------------------------------------------------------

_IPV4_RE = re.compile(r"(?<![\d.])(\d{1,3})\.(\d{1,3})\.(\d{1,3})\.(\d{1,3})(?![\d.])")


def _is_sensitive_text(s: str) -> bool:
    """判断字符串是否触碰红线（公网 IP / 令牌 / 绝对路径等）。"""
    if "Bearer " in s:
        return True
    if re.search(r"sk-[A-Za-z0-9_\-]{8,}", s):
        return True
    if re.search(r"gh[pousr]_[A-Za-z0-9]{6,}", s):
        return True
    if "-----BEGIN" in s:
        return True
    if "/home/" in s or "/vault/" in s or s.startswith("/"):
        return True
    for m in _IPV4_RE.finditer(s):
        octets = [int(m.group(i)) for i in range(1, 5)]
        if any(o > 255 for o in octets):
            continue
        a, b, c, _d = octets
        if a == 127 or a == 10:
            continue
        if a == 172 and 16 <= b <= 31:
            continue
        if a == 192 and b == 168:
            continue
        # 文档专用段允许出现
        if (a, b, c) in ((192, 0, 2), (198, 51, 100), (203, 0, 113)):
            continue
        return True
    return False


def _redact_check(payload: Dict[str, Any]) -> Dict[str, Any]:
    """递归扫描输出，替换敏感字符串为 [已脱敏]，并在顶层记数。"""
    counter = {"n": 0}

    def walk(value: Any) -> Any:
        if isinstance(value, dict):
            return {k: walk(v) for k, v in value.items()}
        if isinstance(value, list):
            return [walk(v) for v in value]
        if isinstance(value, str) and _is_sensitive_text(value):
            counter["n"] += 1
            return "[已脱敏]"
        return value

    out = walk(payload)
    out["redactions"] = counter["n"]
    return out


# ---------------------------------------------------------------------------
# URL 安全过滤
# ---------------------------------------------------------------------------


def _clean_url(url: Any) -> Optional[str]:
    """仅保留干净的 https 链接；去掉含反斜杠/本机/凭据的条目。"""
    if not isinstance(url, str):
        return None
    u = url.strip()
    low = u.lower()
    if not low.startswith("https://"):
        return None
    for bad in ("%5c", "\\", "file:", "/home/", "localhost", "127.0.0.1"):
        if bad in low:
            return None
    try:
        parsed = urlparse(u)
    except ValueError:
        return None
    if "@" in (parsed.netloc or "") or not parsed.hostname:
        return None
    return u


def _url_domain(url: str) -> str:
    try:
        host = urlparse(url).hostname or ""
        return host
    except ValueError:
        return ""


# ---------------------------------------------------------------------------
# Muse 收件箱草稿
# ---------------------------------------------------------------------------


def _parse_inbox_filename(name: str) -> Optional[datetime]:
    m = re.match(r"^(\d{8}T\d{6})Z", name)
    if not m:
        return None
    try:
        return datetime.strptime(m.group(1), "%Y%m%dT%H%M%S").replace(tzinfo=UTC)
    except ValueError:
        return None


def _load_muse_drafts(dash: Any) -> Tuple[List[dict], bool]:
    """读取 vault/inbox/muse/{pending,processed}/*.json，按交卷时间倒序。

    pending 是待审交卷；processed 是已消化归档。两者都要读，避免消化后
    「海外前沿」与「11 板块状态卡」变空。
    """
    items: List[dict] = []
    inbox_ok = False
    for folder in ("pending", "processed"):
        pdir = _find_dir(dash, f"inbox/muse/{folder}")
        if pdir is None:
            continue
        inbox_ok = True
        try:
            files = list(pdir.glob("*.json"))
        except OSError:
            continue
        for f in files:
            data = _read_json(f)
            if not isinstance(data, dict):
                continue
            text = str(data.get("result_text") or "")
            first_line = (text.strip().splitlines() or [""])[0]
            items.append(
                {
                    "task_id": str(data.get("task_id") or f.stem),
                    "submitted_at": _parse_inbox_filename(f.name) or _mtime(f),
                    "result_text": text,
                    "headline": first_line[:120],
                    "sources": data.get("sources") or [],
                    "inbox_folder": folder,
                }
            )
    items.sort(key=lambda x: x["submitted_at"], reverse=True)
    return items, inbox_ok


def _is_overseas_draft(draft: dict) -> bool:
    if "overseas" in str(draft.get("task_id", "")).lower():
        return True
    return "海外源" in draft.get("result_text", "")[:60]


def _tokenize_title(title: str) -> List[str]:
    if not title:
        return []
    tokens = []
    for m in re.finditer(r'[A-Za-z0-9]+', title):
        tokens.append(m.group().lower())
    for m in re.finditer(r'[\u4e00-\u9fff]+', title):
        tokens.append(m.group())
    return tokens

def _parse_overseas_groups(text: str) -> List[dict]:
    """解析海外雷达草稿的分组小标题与编号条目。"""
    groups: List[dict] = []
    current: Optional[dict] = None
    stop_content = False
    for raw in text.splitlines():
        line = raw.strip()
        if not line:
            continue
        if not re.match(r"^\d+\.\s+", line) and (line.endswith("：") or line.endswith(":")):
            heading_name = line[:-1].strip()
            if heading_name == "来源":
                stop_content = True
                current = None
                continue
            current = {"name": heading_name, "items": []}
            groups.append(current)
            continue
        if stop_content:
            continue
        item = re.match(r"^\d+\.\s+(.*)$", line)
        if item:
            if current is None:
                current = {"name": "未分组", "items": []}
                groups.append(current)
            body = item.group(1).strip()
            colon_idx = -1
            idx1 = body.find("：")
            idx2 = body.find(":")
            if idx1 != -1 and idx2 != -1:
                colon_idx = min(idx1, idx2)
            elif idx1 != -1:
                colon_idx = idx1
            elif idx2 != -1:
                colon_idx = idx2
            if colon_idx != -1 and colon_idx <= 80:
                title = body[:colon_idx]
            else:
                title = body
            dm = re.search(r"\d{4}-\d{2}-\d{2}", body)
            current["items"].append({
                "title": title,
                "summary": body,
                "date": dm.group(0) if dm else None,
                "sources": [],
                "link_status": "未匹配链接",
            })
    return groups


def _assign_overseas_sources(groups: List[dict], sources: List[dict]) -> List[dict]:
    entries = []
    for g in groups:
        for item in g.get("items", []):
            entries.append(item)

    src_tokens_list = [_tokenize_title(s.get('title', '')) for s in sources]
    src_token_sets = [set(toks) for toks in src_tokens_list]

    entry_texts = []
    entry_token_sets = []
    for e in entries:
        t = e.get('title', '')
        s = e.get('summary', '')
        combined = (t + ' ' + s).strip()
        entry_texts.append(combined)
        entry_token_sets.append(set(_tokenize_title(combined)))

    unmatched = []

    for si, src in enumerate(sources):
        s_toks = src_tokens_list[si]
        s_set = src_token_sets[si]
        scores = {}
        for ei in range(len(entries)):
            score = 0
            score += len(s_set & entry_token_sets[ei])
            text = entry_texts[ei]
            text_lower = text.lower()
            for tok in s_toks:
                if re.match(r'^[a-z0-9]+$', tok) and len(tok) >= 3:
                    if tok in text_lower:
                        score += 1
            seen_chinese = set()
            hit_windows = set()
            for tok in s_toks:
                if re.match(r'^[\u4e00-\u9fff]+$', tok) and tok not in seen_chinese:
                    seen_chinese.add(tok)
                    if tok in text:
                        score += 1
                    for w in (2, 3):
                        if len(tok) > w:
                            for k in range(len(tok) - w + 1):
                                window = tok[k:k + w]
                                if window in text:
                                    hit_windows.add(window)
            score += len(hit_windows)
            if score >= 2:
                scores[ei] = score
        if not scores:
            unmatched.append(src)
            continue
        max_score = max(scores.values())
        best = [ei for ei, sc in scores.items() if sc == max_score]
        if len(best) == 1:
            winner = best[0]
            entries[winner].setdefault("sources", []).append(src)
            entries[winner]["link_status"] = "matched"
        else:
            unmatched.append(src)
    return unmatched

def _freshness_dict(updated_at: Optional[datetime], cadence: str, now: datetime) -> dict:
    status = assess_artifact(updated_at, cadence, now)
    age = round((now - updated_at).total_seconds() / 3600, 1) if updated_at else None
    return {"status": status, "status_label": _STATUS_LABEL[status], "age_hours": age}


def _quant_block(dash: Any, now: datetime) -> dict:
    empty = {
        "available": False,
        "updated_at": None,
        "updated_at_cn": None,
        "freshness": _freshness_dict(None, "daily", now),
        "framework": None,
        "market_regime": None,
        "signals": [],
    }
    try:
        path = _find(dash, "outputs/quant_signals.json")
        data = _read_json(path)
        if not isinstance(data, dict):
            return empty
        updated = _parse_dt(data.get("updated_at")) or _mtime(path)
    except (OSError, ValueError, TypeError, KeyError) as exc:
        print(f"quant signal read: {type(exc).__name__}", file=sys.stderr)
        return empty
    signals: List[dict] = []
    for sig in data.get("signals") or []:
        if not isinstance(sig, dict):
            continue
        raw_guard = str(sig.get("guardrail_status") or "").lower()
        guard = raw_guard if raw_guard in ("ok", "warn", "block") else "unknown"
        signals.append(
            {
                "asset": sig.get("asset"),
                "trend": sig.get("ma10_trend"),
                "guardrail": guard,
                "guardrail_label": _GUARDRAIL_MAP.get(guard, "未知"),
                "momentum_rank": sig.get("momentum_rank"),
                "valuation_percentile": sig.get("valuation_percentile"),
                "action_hint": sig.get("action_hint"),
            }
        )
    return {
        "available": True,
        "updated_at": _iso_utc(updated),
        "updated_at_cn": _cn(updated),
        "freshness": _freshness_dict(updated, "daily", now),
        "framework": data.get("strategy_framework"),
        "market_regime": data.get("market_regime"),
        "signals": signals,
    }


DEFAULT_SECTORS: List[Tuple[str, str]] = [
    ("cn-broad", "A股宽基"),
    ("chinext-50", "创业50"),
    ("hang-seng-tech", "恒生科技"),
    ("nasdaq-100", "纳指100"),
    ("dividend-low-vol", "红利低波"),
    ("gold", "黄金"),
    ("robotics", "机器人"),
    ("brokerages", "券商"),
    ("semiconductors", "半导体"),
    ("low-altitude", "低空经济"),
    ("silver-economy", "银发经济"),
]

SECTOR_ALIASES: Dict[str, List[str]] = {
    "nasdaq-100": ["纳斯达克100", "纳斯达克 100", "纳指100", "纳指", "NASDAQ", "Nasdaq-100", "QQQ"],
    "gold": ["黄金", "金价", "Gold"],
    "low-altitude": ["低空经济", "低空", "eVTOL"],
    "chinext-50": ["创业板50", "创业板 50", "创业50"],
    "hang-seng-tech": ["恒生科技", "恒科", "HSTECH"],
    "cn-broad": ["A股宽基", "沪深300", "中证500", "上证50"],
    "dividend-low-vol": ["红利低波", "红利"],
    "robotics": ["机器人", "人形机器人"],
    "brokerages": ["券商", "证券板块"],
    "semiconductors": ["半导体", "芯片"],
    "silver-economy": ["银发经济", "养老"],
}



def _load_sector_cards(dash: Any) -> Optional[dict]:
    for rel in ("outputs/sector_cards.json", "config/sector_cards.seed.json"):
        try:
            path = _find(dash, rel)
        except FileNotFoundError:
            continue
        data = _read_json(path)
        if isinstance(data, dict) and isinstance(data.get("sectors"), list):
            return data
    return None


def _match_draft_sector(head: str, sector_id: str) -> bool:
    low = head.lower()
    return any(alias.lower() in low for alias in SECTOR_ALIASES.get(sector_id, []))



_SECTOR_STATE_LABEL = {
    "latest": "有最新研报",
    "pending_review": "待审入库",
    "digested": "交卷已处理",
    "missing": "缺失",
}

QUANT_ASSET_KEYS: Dict[str, List[str]] = {
    "cn-broad": ["000300", "510300"],
    "chinext-50": ["399673", "159949"],
    "hang-seng-tech": ["HSTECH", "513130"],
    "nasdaq-100": ["NDX", "513100"],
    "dividend-low-vol": ["H30269", "512890"],
    "gold": ["518880"],
    "robotics": ["H30590", "562500"],
    "brokerages": ["399975", "512880"],
    "semiconductors": ["H30184", "512480"],
    "low-altitude": ["931855", "159378"],
    "silver-economy": ["931893", "512170"],
}


def _empty_window_for_sector(text: str, sector_id: str) -> bool:
    try:
        if not text or not sector_id:
            return False
        aliases = SECTOR_ALIASES.get(sector_id, [])
        all_aliases: List[str] = []
        for lst in SECTOR_ALIASES.values():
            all_aliases.extend(lst)
        markers = ("空窗", "报空")
        lines = str(text).split("\n")
        for line in lines:
            segments = re.split(r'[。；;，,！!？?]', line)
            last_sid: Optional[str] = None
            for seg in segments:
                seg_lower = seg.lower()
                matched_sid: Optional[str] = None
                for sid_iter, alias_list in SECTOR_ALIASES.items():
                    if any(a.lower() in seg_lower for a in alias_list):
                        matched_sid = sid_iter
                        break
                if matched_sid is not None:
                    last_sid = matched_sid
                has_marker = any(m in seg for m in markers)
                if not has_marker:
                    continue
                has_own = any(a.lower() in seg_lower for a in aliases)
                if has_own:
                    return True
                if last_sid == sector_id and not any(
                    a.lower() in seg_lower for a in all_aliases if a not in aliases
                ):
                    return True
        return False
    except Exception:
        return False


def _coverage(card: dict, now: datetime) -> dict:
    try:
        last_report = card.get("last_report_date")
        evidence_chain = card.get("evidence_chain")
        ev_list = evidence_chain if isinstance(evidence_chain, list) else []
        evidence_count = len(ev_list)
        cn_now = now.astimezone(CN_TZ).date()
        age_days: Optional[int] = None
        state = "empty"
        label = "空窗"
        if last_report and evidence_count > 0:
            try:
                rd = datetime.strptime(str(last_report)[:10], "%Y-%m-%d").date()
                age_days = (cn_now - rd).days
                if age_days <= 14:
                    state = "complete"
                    label = "齐全"
                else:
                    state = "stale"
                    label = "过期"
            except ValueError:
                pass
        return {
            "state": state,
            "label": label,
            "last_report_date": last_report,
            "age_days": age_days,
            "evidence_count": evidence_count,
        }
    except Exception:
        return {
            "state": "empty",
            "label": "空窗",
            "last_report_date": None,
            "age_days": None,
            "evidence_count": 0,
        }


def _load_quant_signal_index(dash: Any) -> List[dict]:
    try:
        path = _find(dash, "outputs/quant_signals.json")
        data = _read_json(path)
        if isinstance(data, dict):
            sigs = data.get("signals")
            if isinstance(sigs, list):
                return [s for s in sigs if isinstance(s, dict)]
    except (OSError, ValueError, TypeError, KeyError) as exc:
        print(f"quant signal index: {type(exc).__name__}", file=sys.stderr)
    return []


def _match_quant_signal(sid: str, signals: List[dict]) -> Optional[dict]:
    try:
        keys = QUANT_ASSET_KEYS.get(sid, [])
        if not keys:
            return None
        for sig in signals:
            asset = str(sig.get("asset") or "")
            if any(k in asset for k in keys):
                return sig
    except (AttributeError, TypeError, ValueError, KeyError) as exc:
        print(f"quant signal match: {type(exc).__name__}", file=sys.stderr)
    return None


def _load_framework_evidence(dash: Any) -> Optional[dict]:
    try:
        path = _find(dash, "config/sector_framework_evidence.json")
        data = _read_json(path)
        if isinstance(data, dict) and data.get("schema") == "sector_framework_evidence_v1":
            return data
    except (OSError, ValueError, TypeError, KeyError) as exc:
        print(f"framework evidence: {type(exc).__name__}", file=sys.stderr)
    return None


def _sectors_block(dash: Any, now: datetime, drafts: List[dict]) -> dict:
    cards = _load_sector_cards(dash)
    if cards is not None:
        sector_cards = [s for s in cards.get("sectors") or [] if isinstance(s, dict)]
        updated_at = _parse_dt(cards.get("updated_at"))
    else:
        sector_cards = [{"id": sid, "name": name, "tier": None} for sid, name in DEFAULT_SECTORS]
        updated_at = None

    local_drafts = [d for d in drafts if not _is_overseas_draft(d)]
    quant_signals = _load_quant_signal_index(dash)
    framework_data = _load_framework_evidence(dash)
    fw_sectors = {}
    fw_meta = None
    if framework_data is not None:
        fs = framework_data.get("sectors")
        if isinstance(fs, dict):
            fw_sectors = fs
        es = framework_data.get("evidence_strength")
        fw_meta = {
            "verdict": framework_data.get("verdict"),
            "verdict_label": framework_data.get("verdict_label"),
            "positioning": framework_data.get("positioning"),
            "conclusion": framework_data.get("conclusion"),
            "as_of_month": framework_data.get("as_of_month"),
            "generated_at": framework_data.get("generated_at"),
            "evidence_strength": es if isinstance(es, dict) else None,
        }

    items: List[dict] = []
    counts = {"latest": 0, "pending_review": 0, "digested": 0, "missing": 0}
    coverage_counts = {"complete": 0, "stale": 0, "empty": 0}

    for card in sector_cards:
        sid = str(card.get("id") or "")
        quant = card.get("quant") or {}
        cov = _coverage(card, now)
        coverage_counts[cov["state"]] += 1

        state = "missing"
        pending_draft: Optional[dict] = None

        if cov["state"] == "complete":
            state = "latest"

        if state != "latest":
            chosen: Optional[dict] = None
            chosen_state = "pending_review"
            for draft in local_drafts:
                rt = draft.get("result_text") or ""
                head = rt[:400]
                if not _match_draft_sector(head, sid):
                    continue
                folder = draft.get("inbox_folder") or "pending"
                if folder == "pending":
                    chosen = draft
                    chosen_state = "pending_review"
                    break
                if chosen is None:
                    chosen = draft
                    chosen_state = "digested"
            if chosen is not None:
                state = chosen_state
                full_text = chosen.get("result_text") or ""
                empty_window = _empty_window_for_sector(full_text, sid)
                pending_draft = {
                    "task_id": chosen.get("task_id"),
                    "submitted_at": _iso_utc(chosen.get("submitted_at")),
                    "submitted_at_cn": _cn(chosen.get("submitted_at")),
                    "headline": chosen.get("headline"),
                    "empty_window": empty_window,
                    "inbox_folder": chosen.get("inbox_folder") or "pending",
                }

        counts[state] += 1

        data_gaps: List[str] = []
        ma10_val = quant.get("ma10_above")
        if not isinstance(ma10_val, bool):
            data_gaps.append("MA10 缺数据")
        mom_rank = quant.get("momentum_rank")
        if mom_rank is None:
            data_gaps.append("动量名次缺数据")

        qs = _match_quant_signal(sid, quant_signals)
        quant_signal_out = None
        if qs is not None:
            quant_signal_out = {
                "asset": qs.get("asset"),
                "ma10_trend": qs.get("ma10_trend"),
                "valuation_percentile": qs.get("valuation_percentile"),
                "action_hint": qs.get("action_hint"),
            }
        else:
            data_gaps.append("量化信号缺数据")

        val_pct_card = quant.get("valuation_pct")
        val_pct_qs = qs.get("valuation_percentile") if qs is not None else None
        if val_pct_card is None and val_pct_qs is None:
            data_gaps.append("估值分位缺数据")

        industry_raw = card.get("industry") or {}
        if not isinstance(industry_raw, dict):
            industry_raw = {}
        ct = card.get("current_thesis")
        if ct is None:
            ct = industry_raw.get("current_thesis")
        cd = card.get("core_drivers")
        if cd is None:
            cd = industry_raw.get("core_drivers")
        mc = card.get("marginal_change")
        if mc is None:
            mc = industry_raw.get("marginal_change")
        ir = card.get("invalidation_redline")
        if ir is None:
            ir = industry_raw.get("invalidation_redline")
        if isinstance(cd, list):
            core_drivers = [x for x in cd if isinstance(x, str) and x]
        else:
            core_drivers = []
        industry = {
            "current_thesis": ct,
            "core_drivers": core_drivers,
            "marginal_change": mc,
            "invalidation_redline": ir,
        }

        ev_chain = card.get("evidence_chain")
        ev_list = ev_chain if isinstance(ev_chain, list) else []
        ev_dicts = [e for e in ev_list if isinstance(e, dict)]
        ev_sorted = sorted(ev_dicts, key=lambda e: str(e.get("date") or ""), reverse=True)
        evidence_out: List[dict] = []
        for e in ev_sorted[:5]:
            url = e.get("url")
            if not isinstance(url, str) or not url.startswith("https://"):
                url = None
            evidence_out.append({
                "date": e.get("date"),
                "source": e.get("source"),
                "title": e.get("title"),
                "url": url,
                "delta_note": e.get("delta_note"),
            })

        framework = None
        if framework_data is not None:
            fs_data = fw_sectors.get(sid)
            if isinstance(fs_data, dict):
                rule = fs_data.get("rule")
                es_all = framework_data.get("evidence_strength") or {}
                es_entry = es_all.get(rule) if isinstance(es_all, dict) else None
                es_out = None
                if isinstance(es_entry, dict):
                    es_out = {"label": es_entry.get("label"), "reason": es_entry.get("reason")}
                framework = {
                    "signal": fs_data.get("signal"),
                    "rule": rule,
                    "as_of_month": fs_data.get("as_of_month"),
                    "inputs": fs_data.get("inputs"),
                    "falsify": fs_data.get("falsify"),
                    "evidence_strength": es_out,
                }

        items.append({
            "id": sid,
            "name": card.get("name"),
            "tier": card.get("tier"),
            "quant": {
                "ma10_above": quant.get("ma10_above"),
                "momentum_rank": quant.get("momentum_rank"),
                "valuation_pct": quant.get("valuation_pct"),
            },
            "report_state": state,
            "report_state_label": _SECTOR_STATE_LABEL.get(state, state),
            "last_report_date": cov["last_report_date"],
            "pending_draft": pending_draft,
            "coverage": cov,
            "data_gaps": data_gaps,
            "quant_signal": quant_signal_out,
            "industry": industry,
            "evidence": evidence_out,
            "framework": framework,
        })

    return {
        "updated_at": _iso_utc(updated_at) if updated_at else None,
        "items": items,
        "counts": counts,
        "coverage_counts": coverage_counts,
        "framework_meta": fw_meta,
    }


def _overseas_block(drafts: List[dict]) -> dict:
    oversea = [d for d in drafts if _is_overseas_draft(d)]
    history = len(oversea)
    if not oversea:
        return {"available": False, "latest": None, "history_count": history}
    latest = oversea[0]
    text = latest["result_text"]
    cm = re.search(r"共\s*([0-9]+)\s*条", text)
    if cm:
        item_count = int(cm.group(1))
    else:
        item_count = len(re.findall(r"(?m)^\s*\d+\.\s", text))
    sources: List[dict] = []
    for src in latest.get("sources") or []:
        if not isinstance(src, dict):
            continue
        url = _clean_url(src.get("url"))
        if not url:
            continue
        sources.append({"title": src.get("title"), "url": url, "domain": _url_domain(url)})
        if len(sources) >= 20:
            break

    groups = _parse_overseas_groups(text)
    unmatched_sources = _assign_overseas_sources(groups, sources)

    return {
        "available": True,
        "latest": {
            "task_id": latest["task_id"],
            "submitted_at": _iso_utc(latest["submitted_at"]),
            "submitted_at_cn": _cn(latest["submitted_at"]),
            "headline": latest["headline"],
            "item_count": item_count,
            "groups": groups,
            "sources": sources,
            "unmatched_sources": unmatched_sources,
        },
        "history_count": history,
    }

def _trend_block(dash: Any, now: datetime) -> dict:
    note = "热榜雷达接口已预留，待 TrendRadar 模块（T-75）合入后自动呈现"
    try:
        path = _find(dash, "outputs/trend_radar.json")
        data = _read_json(path)
        valid = isinstance(data, dict) and data.get("schema") == "trend_radar_v1"
    except FileNotFoundError:
        return {"connected": False, "note": note}
    if not valid:
        return {"connected": False, "note": note}
    updated = _parse_dt(data.get("updated_at")) or _mtime(path)
    summary_in = data.get("summary") or {}
    last_crawl = _parse_dt(summary_in.get("last_crawl"))
    items: List[dict] = []
    for it in data.get("items") or []:
        if not isinstance(it, dict):
            continue
        url = _clean_url(it.get("url"))
        if not url:
            continue
        last_seen = _parse_dt(it.get("last_seen"))
        items.append(
            {
                "title": it.get("title"),
                "url": url,
                "source": it.get("source"),
                "category": it.get("category"),
                "rank": it.get("rank"),
                "is_new": bool(it.get("is_new")),
                "last_seen_cn": _cn(last_seen) if last_seen else None,
            }
        )
        if len(items) >= 30:
            break
    return {
        "connected": True,
        "updated_at": _iso_utc(updated),
        "updated_at_cn": _cn(updated),
        "freshness": _freshness_dict(updated, "daily", now),
        "summary": {
            "matched_items": summary_in.get("matched_items"),
            "new_items": summary_in.get("new_items"),
            "platforms": summary_in.get("platforms"),
            "platforms_ok": summary_in.get("platforms_ok"),
            "last_crawl": _iso_utc(last_crawl) if last_crawl else None,
            "last_crawl_cn": _cn(last_crawl) if last_crawl else None,
            "group_counts": summary_in.get("group_counts") or {},
        },
        "items": items,
    }


def _review_queue_block(dash: Any, now: Optional[datetime] = None) -> dict:
    preview = _safe_dash_read(dash, "review_queue_preview") or {}
    health = _safe_dash_read(dash, "review_queue_health") or {}
    muse_pending = _safe_dash_read(dash, "inbox_pending_summary")
    if not isinstance(health, dict):
        health = {}
    items: List[dict] = []
    for it in (preview.get("items") if isinstance(preview, dict) else None) or []:
        if not isinstance(it, dict):
            continue
        try:
            dwell = float(it.get("dwell_hours") or 0)
        except (TypeError, ValueError):
            dwell = 0.0
        source = str(it.get("source") or "")
        enqueued_raw = it.get("enqueued_at")
        enqueued_dt = _parse_dt(enqueued_raw)
        enqueued_out = enqueued_raw if isinstance(enqueued_raw, str) and enqueued_raw.strip() else (
            _iso_utc(enqueued_dt) if enqueued_dt else None
        )
        items.append(
            {
                "item_id": it.get("item_id"),
                "source": source,
                "source_label": _SOURCE_LABELS.get(source, source or "未知"),
                "title": it.get("title"),
                "url": it.get("url"),
                "enqueued_at": enqueued_out,
                "queued_at": enqueued_out,
                "queued_at_cn": _cn(enqueued_dt) if enqueued_dt else None,
                "dwell_hours": dwell,
                "status": it.get("status"),
                "overdue": dwell > OVERDUE_HOURS,
            }
        )
    items.sort(key=lambda x: x["dwell_hours"], reverse=True)
    items = items[:50]
    by_source_map: Dict[str, dict] = {}
    for it in items:
        entry = by_source_map.setdefault(it["source"], {"source": it["source"], "count": 0, "overdue": 0})
        entry["count"] += 1
        if it["overdue"]:
            entry["overdue"] += 1
    return {
        "health": health,
        "items": items,
        "by_source": list(by_source_map.values()),
        "muse_pending": muse_pending,
        "overdue_threshold_hours": int(OVERDUE_HOURS),
    }


def _build_decision(dash: Any, now: datetime) -> dict:
    try:
        drafts, _inbox_ok = _load_muse_drafts(dash)
    except Exception:
        drafts = []
    return {
        "quant": _guarded(_quant_block, dash, now),
        "sectors": _guarded(lambda d, n: _sectors_block(d, n, drafts), dash, now),
        "overseas": _guarded(lambda d, n: _overseas_block(drafts), dash, now),
        "trend_radar": _guarded(_trend_block, dash, now),
        "review_queue": _guarded(_review_queue_block, dash, now),
        "overseas_queue": _guarded(_build_overseas_queue, dash, now),
    }


# ---------------------------------------------------------------------------
# tasks 子块：升级计划解析
# ---------------------------------------------------------------------------

_STATUS_WORDS: List[Tuple[str, str]] = [
    ("已完成", "done"),
    ("进行中", "in_progress"),
    ("实施中", "in_progress"),
    ("待实施", "planned"),
    ("未开始", "planned"),
    ("未生效", "planned"),
    ("纳入更新计划", "planned"),
]
_ROADMAP_STATUS_LABEL = {"done": "已完成", "in_progress": "进行中", "planned": "待实施", "unknown": "未知"}


def _map_status(text: str) -> str:
    for word, state in _STATUS_WORDS:
        if word in text:
            return state
    return "unknown"


def _clean_title(title: str) -> str:
    title = re.sub(r"^[0-9]+[\.、]\s*", "", title)
    title = re.sub(r"^P[0-3]\s*", "", title)
    return title.strip()


# 升级计划唯一真值边界：
# - 权威条目 = 带「状态：」行的 ### 工作条目。
# - 「实施路线与优先级」只登记已完成 / 进行中的权威条目，以及不写「状态：」的路线索引。
# - 「已纳入更新计划（待实施）」登记待实施权威条目。
# - 路线节里以 P0–P3 开头、状态为待实施的小节，若同优先级已在明细节出现，视为索引重复，不计数。
_ROUTE_GROUP_MARK = "实施路线与优先级"
_DETAIL_GROUP_MARK = "已纳入更新计划"


def _normalize_plan_identity(title: str) -> str:
    text = _clean_title(title)
    text = re.sub(r"（[^）]*）", "", text)
    text = re.sub(r"\([^)]*\)", "", text)
    return re.sub(r"\s+", "", text)


def _evidence_kind(body: str) -> str:
    if "线上验活" in body:
        return "线上验活"
    if "文档同步" in body:
        return "文档同步"
    if "CI" in body or "PR" in body:
        return "CI/PR"
    return "其他"


def _collect_upgrade_plan_status_entries(text: str) -> List[dict]:
    """原始采集：所有带「状态：」的 ### 条目，尚未按唯一真值边界去重。"""
    entries: List[dict] = []
    group: Optional[str] = None
    current: Optional[dict] = None
    in_fence = False
    in_comment = False
    evidence_mode = False

    def flush() -> None:
        nonlocal current
        if current is not None:
            entries.append(current)
            current = None

    for raw in text.splitlines():
        stripped = raw.strip()
        if stripped.startswith("```"):
            in_fence = not in_fence
            continue
        if in_fence:
            continue
        if in_comment:
            if "-->" in stripped:
                in_comment = False
            continue
        if stripped.startswith("<!--"):
            if "-->" not in stripped:
                in_comment = True
            continue
        if re.match(r"^###\s+", stripped):
            flush()
            title_raw = re.sub(r"^###\s+", "", stripped).strip()
            level_m = re.search(r"P([0-3])", title_raw)
            current = {
                "key": title_raw,
                "title": _clean_title(title_raw),
                "group": group,
                "level": f"P{level_m.group(1)}" if level_m else None,
                "status": "unknown",
                "status_line": None,
                "evidence": [],
            }
            evidence_mode = False
            continue
        if re.match(r"^##\s+", stripped):
            flush()
            group = re.sub(r"^##\s+", "", stripped).strip()
            evidence_mode = False
            continue
        if current is None:
            continue
        if stripped.startswith("状态：") or stripped.startswith("状态:"):
            sep = "：" if "：" in stripped else ":"
            body = stripped.split(sep, 1)[-1].strip()
            current["status_line"] = body[:80]
            current["status"] = _map_status(body)
            continue
        if stripped.startswith("优先级：") or stripped.startswith("优先级:"):
            if current["level"] is None:
                pm = re.search(r"P([0-3])", stripped)
                if pm:
                    current["level"] = f"P{pm.group(1)}"
            continue
        if "三处对账证据" in stripped:
            evidence_mode = True
            continue
        if evidence_mode:
            em = re.match(r"^(\d)[\.、]\s*(.*)$", stripped)
            if em and len(current["evidence"]) < 3:
                body = em.group(2).strip()
                current["evidence"].append({"kind": _evidence_kind(body), "summary": body[:140], "ok": False})
                continue
            if stripped:
                evidence_mode = False
    flush()
    kept = [e for e in entries if e["status_line"]]
    for entry in kept:
        done = entry["status"] == "done"
        for ev in entry["evidence"]:
            ev["ok"] = done
    return kept


def _is_route_index(entry: dict, detail_levels: set) -> bool:
    group = entry.get("group") or ""
    if _ROUTE_GROUP_MARK not in group:
        return False
    if entry.get("status") != "planned":
        return False
    key = str(entry.get("key") or "")
    if not re.match(r"^P[0-3]\b", key):
        return False
    return entry.get("level") in detail_levels


def _entry_keep_score(entry: dict) -> tuple:
    group = entry.get("group") or ""
    title = str(entry.get("title") or "")
    return (
        int(_DETAIL_GROUP_MARK in group),
        len(entry.get("evidence") or []),
        len(title),
    )


def _finalize_upgrade_plan(entries: List[dict]) -> Tuple[List[dict], List[str]]:
    """去掉路线索引与同名重复，并返回供 CI 拦截的问题列表。"""
    issues: List[str] = []
    detail_levels = {
        entry.get("level")
        for entry in entries
        if _DETAIL_GROUP_MARK in (entry.get("group") or "")
        and entry.get("status") == "planned"
        and entry.get("level")
    }
    kept: List[dict] = []
    skipped: List[dict] = []
    for entry in entries:
        if _is_route_index(entry, detail_levels):
            skipped.append(entry)
            continue
        kept.append(entry)
    if skipped:
        names = "、".join(str(entry["key"]) for entry in skipped)
        issues.append(
            "「实施路线与优先级」中的待实施概览与「已纳入更新计划」明细重复登记："
            f"{names}。路线节只保留已完成/进行中的权威条目和不写状态行的索引，"
            "待实施状态行只写在明细节。"
        )
    unique: List[dict] = []
    by_identity: dict = {}
    for entry in kept:
        ident = _normalize_plan_identity(entry.get("title") or "")
        if not ident:
            unique.append(entry)
            continue
        prev = by_identity.get(ident)
        if prev is None:
            by_identity[ident] = entry
            unique.append(entry)
            continue
        issues.append(f"重复条目「{prev['key']}」与「{entry['key']}」（规范化标题相同）。")
        if _entry_keep_score(entry) > _entry_keep_score(prev):
            unique[unique.index(prev)] = entry
            by_identity[ident] = entry
    return unique, issues


def _parse_upgrade_plan(text: str) -> List[dict]:
    """解析 system-upgrade-plan.md 的权威任务清单（已去掉路线索引与重复项）。"""
    unique, _issues = _finalize_upgrade_plan(_collect_upgrade_plan_status_entries(text))
    return unique


def upgrade_plan_inventory_issues(text: str) -> List[str]:
    """检查升级计划是否把同一工作重复登记为多条权威条目。空列表表示通过。"""
    _unique, issues = _finalize_upgrade_plan(_collect_upgrade_plan_status_entries(text))
    return issues


def _roadmap_block(dash: Any, now: datetime) -> dict:
    counts = {"done": 0, "in_progress": 0, "planned": 0, "unknown": 0}
    base = {"source": "docs/system-upgrade-plan.md", "updated_at": None, "items": [], "counts": counts}
    try:
        path = _find(dash, "docs/system-upgrade-plan.md")
    except FileNotFoundError:
        return base
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return base
    items: List[dict] = []
    for entry in _parse_upgrade_plan(text):
        counts[entry["status"]] += 1
        items.append(
            {
                "key": entry["key"],
                "title": entry["title"],
                "level": entry["level"],
                "status": entry["status"],
                "status_label": _ROADMAP_STATUS_LABEL[entry["status"]],
                "status_line": entry["status_line"],
                "evidence": entry["evidence"],
                "group": entry["group"],
            }
        )
    return {"source": "docs/system-upgrade-plan.md", "updated_at": _iso_utc(_mtime(path)), "items": items, "counts": counts}


# ---------------------------------------------------------------------------
# tasks 子块：交付 / 部署 / Muse 任务流
# ---------------------------------------------------------------------------


def _deliveries_block(dash: Any, now: datetime) -> dict:
    merged: List[dict] = []
    pulls = _dash_cached_pulls(dash)
    if isinstance(pulls, dict) and pulls.get("status") == "ok":
        for it in (pulls.get("items") or [])[:10]:
            if not isinstance(it, dict):
                continue
            ma = _parse_dt(it.get("merged_at"))
            merged.append(
                {
                    "number": it.get("number"),
                    "title": it.get("title"),
                    "merged_at": _iso_utc(ma) if ma else None,
                    "merged_at_cn": _cn(ma) if ma else None,
                    "url": it.get("html_url"),
                }
            )
    latest = _dash_github_latest(dash)
    gh_status = "ok" if latest is not None else "unavailable"
    open_prs: List[dict] = []
    ci: Optional[dict] = None
    if latest is not None:
        for it in (latest.get("pulls") or [])[:10]:
            if not isinstance(it, dict):
                continue
            ua = _parse_dt(it.get("updated_at"))
            open_prs.append(
                {
                    "number": it.get("number"),
                    "title": it.get("title"),
                    "updated_at_cn": _cn(ua) if ua else None,
                    "url": it.get("html_url"),
                    "draft": bool(it.get("draft")),
                }
            )
        wf = latest.get("validate.yml")
        if isinstance(wf, dict):
            wu = _parse_dt(wf.get("updated_at"))
            ci = {
                "status": wf.get("status"),
                "conclusion": wf.get("conclusion"),
                "updated_at_cn": _cn(wu) if wu else None,
                "sha": str(wf.get("head_sha") or "")[:7],
            }
    return {"merged": merged, "open": open_prs, "ci": ci, "github_status": gh_status}


def _ledger_path(dash: Any) -> Optional[Path]:
    p = getattr(dash, "ledger_path", None)
    if p:
        return Path(p)
    env = os.environ.get("AI_HUB_WORK_LEDGER_PATH")
    if env:
        return Path(env)
    return None


def _extract_sha(task_id: str) -> Optional[str]:
    m = re.search(r"([0-9a-f]{7,40})$", task_id or "")
    return m.group(1)[:7] if m else None


def _extract_repo(task_id: str) -> Optional[str]:
    m = re.match(r"^deploy-([a-z0-9-]+)-[0-9a-f]{7,40}$", task_id or "")
    return m.group(1) if m else None


def _deploy_result(raw: Any) -> Tuple[str, str]:
    r = str(raw or "").lower()
    if r == "success":
        return "success", "成功"
    if r == "failure":
        return "failure", "失败"
    if r in ("canceled", "cancelled"):
        return "canceled", "取消"
    return "unknown", "未知"


def _deploys_block(dash: Any, now: datetime) -> dict:
    empty = {"available": False, "items": [], "last_success_at_cn": None, "total_7d": 0, "failures_7d": 0}
    path = _ledger_path(dash)
    if path is None or not path.is_file():
        return empty
    try:
        con = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=2)
    except sqlite3.Error:
        return empty
    try:
        rows = con.execute(
            "SELECT task_id, channel, platform, task_type, started_at, duration_seconds, result "
            "FROM runs ORDER BY CASE WHEN task_type='deploy' THEN 0 ELSE 1 END, started_at DESC LIMIT 15"
        ).fetchall()
        week_rows = con.execute("SELECT started_at, result FROM runs WHERE task_type='deploy'").fetchall()
    except sqlite3.Error:
        return empty
    finally:
        con.close()
    items: List[dict] = []
    last_success_cn: Optional[str] = None
    for task_id, channel, platform, task_type, started_at, duration, result in rows:
        started = _parse_dt(started_at)
        res, res_label = _deploy_result(result)
        if task_type == "deploy" and res == "success" and last_success_cn is None and started:
            last_success_cn = _cn(started)
        try:
            dur = round(float(duration), 1) if duration is not None else None
        except (TypeError, ValueError):
            dur = None
        items.append(
            {
                "started_at": _iso_utc(started) if started else None,
                "started_at_cn": _cn(started) if started else None,
                "sha": _extract_sha(str(task_id or "")),
                "repo": _extract_repo(str(task_id or "")),
                "result": res,
                "result_label": res_label,
                "duration_seconds": dur,
                "channel": channel,
                "platform": platform,
            }
        )
    cutoff = now - timedelta(days=7)
    total_7d = 0
    failures_7d = 0
    for started_at, result in week_rows:
        started = _parse_dt(started_at)
        if started is None or started < cutoff:
            continue
        total_7d += 1
        if str(result or "").lower() != "success":
            failures_7d += 1
    return {
        "available": True,
        "items": items,
        "last_success_at_cn": last_success_cn,
        "total_7d": total_7d,
        "failures_7d": failures_7d,
    }


def _muse_flow_block(dash: Any, now: datetime) -> dict:
    outbox_items: List[dict] = []
    outbox_available = False
    try:
        path = _find(dash, "muse/outbox.json")
        data = _read_json(path)
        if isinstance(data, dict) and isinstance(data.get("items"), list):
            outbox_items = [o for o in data["items"] if isinstance(o, dict)]
            outbox_available = True
    except FileNotFoundError:
        pass
    drafts, inbox_available = _load_muse_drafts(dash)
    draft_by_id = {d["task_id"]: d for d in drafts}
    merged: List[dict] = []
    seen: set = set()
    for ob in outbox_items:
        task_id = str(ob.get("task_id") or "")
        status = str(ob.get("status") or "")
        created = _parse_dt(ob.get("created_at")) or now
        expires = _parse_dt(ob.get("expires_at"))
        acked = _parse_dt(ob.get("acked_at"))
        if status == "done":
            state, at = "acked", (acked or created)
        elif status == "failed":
            state, at = "failed", (acked or created)
        elif task_id in draft_by_id:
            state, at = "submitted", draft_by_id[task_id]["submitted_at"]
        elif expires is not None and now >= expires:
            state, at = "expired", expires
        else:
            state, at = "dispatched", created
        entry: Dict[str, Any] = {
            "task_id": task_id,
            "topic": str(ob.get("topic") or "")[:60],
            "origin": "outbox",
            "state": state,
            "state_label": _FLOW_LABEL[state],
            "priority": ob.get("priority"),
            "at": _iso_utc(at),
            "at_cn": _cn(at),
            "created_at_cn": _cn(created),
        }
        if state == "acked":
            note = str(ob.get("ack_note") or "")
            entry["note"] = note[:60] if note else None
        merged.append(entry)
        seen.add(task_id)
    for draft in drafts:
        if draft["task_id"] in seen:
            continue
        merged.append(
            {
                "task_id": draft["task_id"],
                "topic": draft["headline"][:60],
                "origin": "inbox",
                "state": "submitted",
                "state_label": _FLOW_LABEL["submitted"],
                "priority": None,
                "at": _iso_utc(draft["submitted_at"]),
                "at_cn": _cn(draft["submitted_at"]),
                "created_at_cn": _cn(draft["submitted_at"]),
            }
        )
    merged.sort(key=lambda e: e["at"], reverse=True)
    merged = merged[:40]
    counts = {k: 0 for k in ("dispatched", "submitted", "acked", "failed", "expired")}
    for entry in merged:
        counts[entry["state"]] += 1
    return {"items": merged, "counts": counts, "outbox_available": outbox_available, "inbox_available": inbox_available}


def _build_tasks(dash: Any, now: datetime) -> dict:
    return {
        "roadmap": _guarded(_roadmap_block, dash, now),
        "deliveries": _guarded(_deliveries_block, dash, now),
        "deploys": _guarded(_deploys_block, dash, now),
        "muse_flow": _guarded(_muse_flow_block, dash, now),
    }


# ---------------------------------------------------------------------------
# architecture
# ---------------------------------------------------------------------------


def _node(node_id: str, name: str, what: str, source: str, cadence: str, status: str, evidence: str) -> dict:
    return {
        "id": node_id,
        "name": name,
        "what": what,
        "source": source,
        "cadence": cadence,
        "status": status,
        "status_label": _NODE_STATUS_LABEL[status],
        "evidence": evidence,
    }


def _artifact_times(dash: Any, rel: str) -> Tuple[Optional[datetime], Optional[datetime]]:
    """返回 (更新时间, mtime)；更新时间取 JSON 字段与 mtime 中较旧者。"""
    try:
        path = _find(dash, rel)
    except FileNotFoundError:
        return None, None
    try:
        mtime = _mtime(path)
    except OSError:
        return None, None
    field: Optional[datetime] = None
    if path.suffix == ".json":
        data = _read_json(path)
        if isinstance(data, dict):
            field = _parse_dt(data.get("updated_at")) or _parse_dt(data.get("generated_at"))
    if field is not None:
        return min(field, mtime), mtime
    return mtime, mtime


def _artifact_status(dash: Any, rel: str, cadence: str, now: datetime) -> str:
    updated, _mt = _artifact_times(dash, rel)
    return assess_artifact(updated, cadence, now)


def _ledger_evidence(dash: Any) -> Optional[str]:
    path = _ledger_path(dash)
    if path is None or not path.is_file():
        return None
    try:
        con = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=2)
    except sqlite3.Error:
        return None
    try:
        row = con.execute(
            "SELECT started_at FROM runs WHERE task_type='deploy' ORDER BY started_at DESC LIMIT 1"
        ).fetchone()
    except sqlite3.Error:
        return None
    finally:
        con.close()
    if row and row[0]:
        dt = _parse_dt(row[0])
        if dt:
            return f"最近部署 {_cn(dt)}"
    return "账本可读，暂无部署记录"


def _build_architecture(dash: Any, now: datetime) -> dict:
    roadmap = _guarded(_roadmap_block, dash, now)
    roadmap_items = roadmap.get("items", []) if isinstance(roadmap, dict) else []

    def entry_done(keyword: str) -> bool:
        for it in roadmap_items:
            if keyword in str(it.get("key", "")) or keyword in str(it.get("title", "")):
                return it.get("status") == "done"
        return False

    # entry 层
    identity = getattr(dash, "startup_identity", None) or {}
    if not isinstance(identity, dict):
        identity = {}
    version = str(identity.get("version_id") or "")[:7] or "未知版本"
    started = _parse_dt(identity.get("started_at"))
    jarvis = _node(
        "jarvis", "贾维斯总控对话", "在对话里下指令、汇总结论", "对话记录", "实时", "live", "静态说明"
    )
    cockpit = _node(
        "cockpit",
        "Web 驾驶舱",
        "本页面：把仓库数据汇总成 4 个页签",
        "dashboard_api",
        "每 60 秒轮询",
        "running",
        f"版本 {version}，启动于 {_cn(started) if started else '未知时间'}",
    )

    # governance 层
    root = Path(getattr(dash, "root", ".") or ".")
    protect_status = "live" if entry_done("前置硬锁") else "planned"
    protect_main = _node(
        "protect_main",
        "GitHub Protect main 规则集",
        "合并到 main 必须过 CI 与评审",
        "docs/system-upgrade-plan.md",
        "变更时",
        protect_status,
        "升级计划 P0 前置硬锁状态为已完成" if protect_status == "live" else "升级计划中未见已完成记录",
    )
    guard_file = root / "scripts" / "guards" / "doc_completion_guard.py"
    gate_live = entry_done("完成声明门禁") and guard_file.is_file()
    completion_gate = _node(
        "completion_gate",
        "完成声明三处对账门禁",
        "声称已完成必须给出三处对账证据",
        "升级计划 + 门禁脚本",
        "每次 PR",
        "live" if gate_live else "planned",
        "门禁脚本存在且计划状态已完成" if gate_live else "门禁脚本或完成状态缺失",
    )
    outbound_file = root / "scripts" / "guards" / "outbound_guard.py"
    outbound_live = outbound_file.is_file()
    outbound_guard = _node(
        "outbound_guard",
        "外发脱敏红线",
        "雇主及公司内部数据零外发，对外接口出参先过脱敏扫描",
        "脱敏脚本",
        "每次外发",
        "live" if outbound_live else "planned",
        "脱敏脚本存在" if outbound_live else "脱敏脚本缺失",
    )

    # collect 层
    try:
        drafts, _ok = _load_muse_drafts(dash)
    except Exception:
        drafts = []
    activity: Optional[datetime] = None
    try:
        activity = _mtime(_find(dash, "muse/outbox.json"))
    except (FileNotFoundError, OSError):
        pass
    if drafts:
        activity = max(activity, drafts[0]["submitted_at"]) if activity else drafts[0]["submitted_at"]
    if activity is None:
        muse_status, muse_ev = "planned", "未发现收发件箱文件"
    else:
        age_h = (now - activity).total_seconds() / 3600
        today_cn = now.astimezone(CN_TZ).date()
        n_today = sum(1 for d in drafts if d["submitted_at"].astimezone(CN_TZ).date() == today_cn)
        if age_h <= 72:
            muse_status = "running"
            muse_ev = f"最近活动于 {_cn(activity)}"
        else:
            muse_status = "degraded"
            muse_ev = f"已 {int(age_h)} 小时无动静"
        if n_today:
            muse_ev += f"，今日已交卷 {n_today} 份"
    muse_box = _node(
        "muse_box", "Muse 反向收/发件箱", "给 Muse 派任务、收交卷", "outbox.json + pending 目录", "小时级",
        muse_status, muse_ev,
    )
    quant_status = _artifact_status(dash, "outputs/quant_signals.json", "daily", now)
    quant_node_status = {"ok": "running", "stale": "degraded", "missing": "planned"}[quant_status]
    quant_job = _node(
        "quant_job", "量化信号定时任务", "每日计算均线/动量/估值信号", "outputs/quant_signals.json", "每日",
        quant_node_status, f"新鲜度：{_STATUS_LABEL[quant_status]}",
    )
    try:
        trend_path = _find(dash, "outputs/trend_radar.json")
        trend_age_h = (now - _mtime(trend_path)).total_seconds() / 3600
        if trend_age_h <= 36:
            trend_status, trend_ev = "running", f"最近更新 {round(trend_age_h, 1)} 小时前"
        else:
            trend_status, trend_ev = "degraded", f"已 {int(trend_age_h)} 小时未更新"
    except FileNotFoundError:
        trend_status, trend_ev = "planned", "待 T-75 合入"
    trend_radar = _node(
        "trend_radar", "本地 newsnow/TrendRadar 热榜增量", "抓取全网热榜并做分组匹配", "outputs/trend_radar.json",
        "小时级", trend_status, trend_ev,
    )

    # storage 层
    vault_dir = getattr(dash, "vault", None)
    vault_live = bool(vault_dir) and Path(vault_dir).is_dir()
    vault = _node(
        "vault", "ECS vault 数据仓", "所有交卷与产物的落盘目录", "目录检查", "实时",
        "live" if vault_live else "planned", "数据目录在线" if vault_live else "数据目录不存在",
    )
    ledger_ev = _ledger_evidence(dash)
    ledger = _node(
        "ledger", "work_ledger.sqlite", "任务运行账本（部署/成本/结果）", "只读 SQL", "每次运行",
        "live" if ledger_ev else "planned", ledger_ev or "账本不可读",
    )
    dashboard_api = _node(
        "dashboard_api", "ai-hub-dashboard-api", "本后端：只读汇总仓库数据", "当前进程", "实时",
        "running", "当前进程正在响应",
    )
    try:
        not_after = TLS_PROBE()
    except Exception:
        not_after = None
    if not_after is not None:
        days = round((not_after - now).total_seconds() / 86400, 1)
        caddy_status, caddy_ev = "running", f"证书剩余 {days} 天"
    else:
        caddy_status, caddy_ev = "degraded", "443 TLS 握手失败"
    caddy = _node(
        "caddy", "Caddy HTTPS", "反向代理，对外只提供 HTTPS", "TLS 探测", "实时", caddy_status, caddy_ev,
    )

    layers = [
        {"id": "entry", "name": "第 1 层 · 用户入口", "nodes": [jarvis, cockpit]},
        {"id": "governance", "name": "第 2 层 · 门禁与治理", "nodes": [protect_main, completion_gate, outbound_guard]},
        {"id": "collect", "name": "第 3 层 · 数据采集与执行", "nodes": [muse_box, quant_job, trend_radar]},
        {"id": "storage", "name": "第 4 层 · 存储与服务", "nodes": [vault, ledger, dashboard_api, caddy]},
    ]
    edges = [
        {"from": "jarvis", "to": "muse_box", "label": "下发任务"},
        {"from": "muse_box", "to": "vault", "label": "交卷落盘"},
        {"from": "quant_job", "to": "vault", "label": "写信号"},
        {"from": "trend_radar", "to": "vault", "label": "写热榜"},
        {"from": "vault", "to": "dashboard_api", "label": "只读汇总"},
        {"from": "dashboard_api", "to": "caddy", "label": "反向代理"},
        {"from": "caddy", "to": "cockpit", "label": "HTTPS 访问"},
        {"from": "protect_main", "to": "dashboard_api", "label": "合并即部署"},
        {"from": "outbound_guard", "to": "dashboard_api", "label": "出参脱敏"},
        {"from": "completion_gate", "to": "protect_main", "label": "CI 阻断"},
    ]
    return {
        "layers": layers,
        "edges": edges,
        "legend": {"live": "已上线", "running": "运行中", "planned": "规划中", "degraded": "异常/过期"},
        "archive_note": "旧版 context/my_architecture.md 仅作历史档案，已不作为主展示",
        "ops_map": {
            "title": "系统操作地图",
            "repo_path": "docs/ops-map.md",
            "href": "./docs/ops-map.md",
            "note": "只提供路径、入口和禁止项，不含操作步骤",
        },
    }


# ---------------------------------------------------------------------------
# ops 子块
# ---------------------------------------------------------------------------


def _host_status(load_pct: Optional[int], mem_used_pct: Optional[int], disk_used_pct: Optional[int]) -> str:
    level = "ok"
    for value, err, warn in ((load_pct, 90, 75), (mem_used_pct, 90, 85), (disk_used_pct, 90, 85)):
        if value is None:
            continue
        if value > err:
            return "error"
        if value > warn:
            level = "warn"
    return level


def _host_metrics(now: datetime, proc_root: Path = Path("/proc")) -> dict:
    load1 = load5 = load15 = None
    try:
        parts = (Path(proc_root) / "loadavg").read_text(encoding="ascii").split()
        load1, load5, load15 = float(parts[0]), float(parts[1]), float(parts[2])
    except Exception:
        pass
    mem_total_kb = mem_avail_kb = None
    try:
        for line in (Path(proc_root) / "meminfo").read_text(encoding="ascii").splitlines():
            if line.startswith("MemTotal:"):
                mem_total_kb = int(line.split()[1])
            elif line.startswith("MemAvailable:"):
                mem_avail_kb = int(line.split()[1])
    except Exception:
        pass
    uptime_hours: Optional[float] = None
    try:
        uptime_hours = float((Path(proc_root) / "uptime").read_text(encoding="ascii").split()[0]) / 3600
    except Exception:
        pass
    cpu = os.cpu_count() or 1
    load_pct = int(load1 / cpu * 100) if load1 is not None else None
    mem_total_mb = round(mem_total_kb / 1024) if mem_total_kb else None
    mem_avail_mb = round(mem_avail_kb / 1024) if mem_avail_kb else None
    mem_used_pct = (
        round((mem_total_kb - mem_avail_kb) / mem_total_kb * 100)
        if (mem_total_kb and mem_avail_kb is not None)
        else None
    )
    disk_used_pct: Optional[int] = None
    disk_free_gb: Optional[float] = None
    try:
        usage = shutil.disk_usage("/")
        disk_used_pct = round(usage.used / usage.total * 100)
        disk_free_gb = round(usage.free / (1024 ** 3), 1)
    except Exception:
        pass
    return {
        "cpu_count": cpu,
        "load_1m": load1,
        "load_5m": load5,
        "load_15m": load15,
        "load_pct": load_pct,
        "mem_total_mb": mem_total_mb,
        "mem_avail_mb": mem_avail_mb,
        "mem_used_pct": mem_used_pct,
        "disk_used_pct": disk_used_pct,
        "disk_free_gb": disk_free_gb,
        "uptime_hours": round(uptime_hours, 1) if uptime_hours is not None else None,
        "status": _host_status(load_pct, mem_used_pct, disk_used_pct),
    }


def _run_cmd(args: List[str]) -> Tuple[Optional[int], str]:
    try:
        proc = RUNNER(args, timeout=2, capture_output=True, text=True)
        out = (getattr(proc, "stdout", "") or "") + (getattr(proc, "stderr", "") or "")
        return getattr(proc, "returncode", None), out
    except Exception:
        return None, ""


def _service(service_id: str, name: str, status: str, detail: str) -> dict:
    return {"id": service_id, "name": name, "status": status, "status_label": _SVC_STATUS_LABEL[status], "detail": detail}


def _services_block(dash: Any, now: datetime) -> List[dict]:
    services: List[dict] = []
    identity = getattr(dash, "startup_identity", None) or {}
    if not isinstance(identity, dict):
        identity = {}
    version = str(identity.get("version_id") or "")[:7] or "未知版本"
    started = _parse_dt(identity.get("started_at"))
    services.append(
        _service("dashboard_api", "Dashboard API", "up", f"版本 {version}，启动于 {_cn(started) if started else '未知时间'}")
    )
    # caddy：docker ps 优先，失败退化为 443 TCP 探测
    rc, out = _run_cmd(["docker", "ps", "--filter", "name=caddy", "--format", "{{.Names}}|{{.Status}}"])
    if rc == 0 and "Up" in out:
        services.append(_service("caddy", "Caddy HTTPS", "up", "容器运行中"))
    elif TCP_PROBE("127.0.0.1", 443):
        services.append(_service("caddy", "Caddy HTTPS", "up", "HTTPS 端口可达"))
    else:
        services.append(_service("caddy", "Caddy HTTPS", "down", "容器与 HTTPS 端口均不可达"))
    # crond
    rc, out = _run_cmd(["systemctl", "is-active", "crond"])
    if rc == 0 and out.strip() == "active":
        services.append(_service("crond", "定时任务服务", "up", "定时服务激活"))
    else:
        rc2, out2 = _run_cmd(["systemctl", "is-active", "cron"])
        if rc2 == 0 and out2.strip() == "active":
            services.append(_service("crond", "定时任务服务", "up", "定时服务激活"))
        else:
            services.append(_service("crond", "定时任务服务", "down", "定时服务未激活或不可查"))
    # newsnow
    rc, out = _run_cmd(["docker", "ps", "--filter", "name=newsnow", "--format", "{{.Names}}|{{.Status}}"])
    if rc == 0:
        if "Up" in out:
            services.append(_service("newsnow", "NewsNow 热榜", "up", "容器运行中"))
        else:
            services.append(_service("newsnow", "NewsNow 热榜", "unknown", "未部署或未接入"))
    else:
        services.append(_service("newsnow", "NewsNow 热榜", "unknown", "docker 不可用，无法确认"))
    # webhook
    if TCP_PROBE("127.0.0.1", 8765):
        services.append(_service("webhook", "部署回钩", "up", "本机回钩端口可达"))
    else:
        services.append(_service("webhook", "部署回钩", "down", "回钩端口未响应"))
    return services


_FRESH_ITEMS: List[Tuple[str, str, str, str, bool]] = [
    ("quant_signals", "量化信号", "outputs/quant_signals.json", "daily", False),
    ("quant_sync_health", "量化同步健康", "outputs/quant_sync_health.json", "daily", False),
    ("sector_cards", "板块卡片", "outputs/sector_cards.json", "daily", False),
    ("muse_pending", "Muse 交卷", "inbox/muse/pending", "daily", False),
    ("system_status", "系统状态快照", "outputs/system_status.json", "daily", False),
    ("trend_radar", "热榜雷达", "outputs/trend_radar.json", "daily", True),
    ("curated_candidates", "千问精选", "outputs/curated_candidates.json", "weekly", False),
    ("latest_report", "周报", "outputs/latest_report.md", "weekly", False),
    ("wechat_digest", "公众号摘要", "outputs/wechat_digest.txt", "weekly", False),
]


def _dir_latest_mtime(dash: Any, rel: str) -> Optional[datetime]:
    d = _find_dir(dash, rel)
    if d is None:
        return None
    latest: Optional[datetime] = None
    try:
        for f in d.glob("*.json"):
            try:
                mt = _mtime(f)
            except OSError:
                continue
            if latest is None or mt > latest:
                latest = mt
    except OSError:
        return None
    return latest


def _freshness_item(key: str, name: str, rel: str, cadence: str, optional: bool, dash: Any, now: datetime) -> dict:
    if key == "muse_pending":
        times = [t for t in (
            _dir_latest_mtime(dash, "inbox/muse/pending"),
            _dir_latest_mtime(dash, "inbox/muse/processed"),
        ) if t is not None]
        updated = max(times) if times else None
    else:
        updated, _mt = _artifact_times(dash, rel)
    status = assess_artifact(updated, cadence, now)
    age = round((now - updated).total_seconds() / 3600, 1) if updated else None
    item: Dict[str, Any] = {
        "key": key,
        "name": name,
        "path": rel,
        "cadence": cadence,
        "status": status,
        "status_label": _STATUS_LABEL[status],
        "updated_at": _iso_utc(updated) if updated else None,
        "updated_at_cn": _cn(updated) if updated else None,
        "age_hours": age,
    }
    if optional:
        item["optional"] = True
    return item


def _build_freshness(dash: Any, now: datetime) -> dict:
    items = [_freshness_item(k, n, r, c, o, dash, now) for k, n, r, c, o in _FRESH_ITEMS]

    def rank(it: dict) -> int:
        problem = it["status"] in ("stale", "missing")
        if problem and not it.get("optional"):
            return 0
        if it["status"] == "ok":
            return 1
        return 2

    items.sort(key=lambda it: (rank(it), it["key"]))
    counts = {"ok": 0, "stale": 0, "missing": 0}
    for it in items:
        counts[it["status"]] += 1
    return {"rules": {"daily_hours": int(DAILY_LIMIT_HOURS), "weekly_days": int(WEEKLY_LIMIT_DAYS)}, "items": items, "counts": counts}


_MUSE_ACCESS: Dict[str, Any] = {"count": 0, "errors": 0, "last_at": None, "last_status": None}


def record_muse_access(status: int, now: datetime) -> None:
    """供 dashboard_api.log_request 调用：只记状态码与时间，不记令牌。"""
    _MUSE_ACCESS["count"] += 1
    if isinstance(status, int) and status >= 400:
        _MUSE_ACCESS["errors"] += 1
    _MUSE_ACCESS["last_at"] = now
    _MUSE_ACCESS["last_status"] = status


def _tls_block(now: datetime) -> dict:
    try:
        not_after = TLS_PROBE()
    except Exception:
        not_after = None
    if not_after is None:
        return {
            "available": False,
            "not_after": None,
            "not_after_cn": None,
            "days_left": None,
            "level": "error",
            "note": "无法获取本机证书到期时间",
        }
    days = (not_after - now).total_seconds() / 86400
    if days < 2:
        level = "error"
    elif days < 4:
        level = "warn"
    else:
        level = "ok"
    return {
        "available": True,
        "not_after": _iso_utc(not_after),
        "not_after_cn": _cn(not_after),
        "days_left": round(days, 1),
        "level": level,
        "note": "Let's Encrypt 短期证书，每日 03:17 自动检查续期",
    }


def _security_block(dash: Any, now: datetime) -> dict:
    return {
        "muse_access_log": {
            "enabled": True,
            "note": "仅记时间/方法/路径/状态码/来源哈希，不记令牌",
            "last_seen_at_cn": _cn(_MUSE_ACCESS["last_at"]) if _MUSE_ACCESS["last_at"] else None,
            "last_status": _MUSE_ACCESS["last_status"],
            "count_since_start": _MUSE_ACCESS["count"],
            "error_count_since_start": _MUSE_ACCESS["errors"],
        },
        "tls": _tls_block(now),
        "redlines": [
            "严禁公网 IP、令牌、口令、密钥出现在页面或仓库",
            "雇主及公司内部数据零外发",
            "不修改 Caddyfile / LiteLLM / .env / crontab",
        ],
    }


_PLACEHOLDER_FILES: List[Tuple[str, str, str]] = [
    ("research_reports", "研报库", "outputs/research_reports.json"),
    ("media_opportunities", "内容与商机", "outputs/media_opportunities.json"),
    ("pr_review_status", "PR 评审", "outputs/pr_review_status.json"),
]


def _is_empty_shell(dash: Any, rel: str) -> bool:
    try:
        path = _find(dash, rel)
    except FileNotFoundError:
        return True
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        # 读不出或不是合法 JSON：按空壳处理
        return True
    if not isinstance(data, dict):
        return True
    lists = [v for v in data.values() if isinstance(v, list)]
    if not lists:
        return True
    return all(len(v) == 0 for v in lists)


def _quota_unconfigured(dash: Any) -> bool:
    data = _safe_dash_read(dash, "quota_status")
    if not isinstance(data, dict) or not data:
        return True
    statuses: List[str] = []

    def walk(value: Any) -> None:
        if isinstance(value, dict):
            for key, val in value.items():
                if key == "status" and isinstance(val, str):
                    statuses.append(val)
                walk(val)
        elif isinstance(value, list):
            for item in value:
                walk(item)

    walk(data)
    if not statuses:
        return True
    return all(s == "unconfigured" for s in statuses)


def _placeholders_block(dash: Any, now: datetime) -> dict:
    items: List[dict] = []
    for key, name, rel in _PLACEHOLDER_FILES:
        if _is_empty_shell(dash, rel):
            items.append({"key": key, "name": name, "reason": "空壳文件，未接入真实数据"})
    if _quota_unconfigured(dash):
        items.append({"key": "quota_status", "name": "额度观测", "reason": "全部额度未配置"})
    return {"collapsed": True, "note": "以下数据源暂未接入，不占首屏", "items": items}


_QUOTA_OBSERVED = frozenset({"ok", "stale"})
_QUOTA_NOTE = "已核到只表示观测证据已记录，不是正式验收通过。本块不请求、不展示、不保存余量数字。"
_BACKUP_NOTE = "日备时间取备份清单 created_at 或加密包修改时间中较新的一项；周归档时间取加密包修改时间。读不到则为缺测，不编造。页面展示不能代替人工登录核看。"
_HARD_LOCK_NOTE = "告警摘要不等于已经阻断合并，也不能代替页面核看。"
_HARD_LOCK_COUNT_KEYS = (
    "findings", "outbound", "boundary", "scan_errors", "product", "tests", "docs", "guard_source",
)
_HARD_LOCK_CACHE: Dict[str, Any] = {"at": 0.0, "value": None}
_BACKUP_MODULE: Dict[str, Any] = {"module": None}


def _backup_module():
    cached = _BACKUP_MODULE["module"]
    if cached is not None:
        return cached
    path = Path(__file__).resolve().parents[1] / "ops" / "scripts" / "vault_backup.py"
    spec = spec_from_file_location("vault_backup_status", path)
    if spec is None or spec.loader is None:
        raise ImportError("vault_backup")
    module = module_from_spec(spec)
    spec.loader.exec_module(module)
    _BACKUP_MODULE["module"] = module
    return module


def _backup_roots() -> Tuple[Path, Path]:
    module = _backup_module()
    daily = Path(module.DEFAULT_DEST)
    weekly = daily.parent / f"{daily.name}-weekly"
    return daily, weekly


def _latest_daily_success(root: Path) -> Optional[datetime]:
    """只返回时间。不返回路径、文件名或份数。"""
    if not isinstance(root, Path) or root.is_symlink() or not root.is_dir():
        return None
    latest: Optional[datetime] = None
    try:
        entries = list(root.iterdir())
    except OSError:
        return None
    for entry in entries:
        if entry.is_symlink():
            continue
        moment: Optional[datetime] = None
        try:
            if entry.is_dir():
                manifest_path = entry / "manifest.json"
                if manifest_path.is_symlink() or not manifest_path.is_file():
                    continue
                payload = json.loads(manifest_path.read_text(encoding="utf-8"))
                if not isinstance(payload, dict) or payload.get("tool") != "vault_backup":
                    continue
                moment = _parse_dt(payload.get("created_at"))
            elif entry.is_file() and entry.name.endswith(".tar.gz.enc"):
                moment = datetime.fromtimestamp(entry.stat().st_mtime, tz=UTC)
        except (OSError, ValueError):
            continue
        if moment is not None and (latest is None or moment > latest):
            latest = moment
    return latest


def _latest_weekly_archive(root: Path) -> Optional[datetime]:
    """周归档只认加密包的修改时间。不返回路径或份数。"""
    if not isinstance(root, Path) or root.is_symlink() or not root.is_dir():
        return None
    latest: Optional[datetime] = None
    try:
        entries = list(root.iterdir())
    except OSError:
        return None
    for entry in entries:
        if entry.is_symlink() or not entry.is_file() or not entry.name.endswith(".tar.gz.enc"):
            continue
        try:
            moment = datetime.fromtimestamp(entry.stat().st_mtime, tz=UTC)
        except OSError:
            continue
        if latest is None or moment > latest:
            latest = moment
    return latest


def _default_backup_observation() -> dict:
    try:
        daily_root, weekly_root = _backup_roots()
        return {
            "daily_success_at": _latest_daily_success(daily_root),
            "weekly_archive_at": _latest_weekly_archive(weekly_root),
        }
    except Exception:
        return {"daily_success_at": None, "weekly_archive_at": None}


def _hard_lock_gate():
    try:
        from guards import hard_lock_gate as gate
        return gate
    except ImportError:
        from scripts.guards import hard_lock_gate as gate
        return gate


def _default_hard_lock_summary() -> dict:
    now_m = time.monotonic()
    cached = _HARD_LOCK_CACHE["value"]
    if isinstance(cached, dict) and now_m - float(_HARD_LOCK_CACHE["at"]) < 60:
        return cached
    gate = _hard_lock_gate()
    summary = {
        "mode": gate.resolve_mode(None),
        "counts": gate.summarize(gate.scan_all(gate.ROOT)),
    }
    _HARD_LOCK_CACHE["at"] = now_m
    _HARD_LOCK_CACHE["value"] = summary
    return summary


BACKUP_OBSERVATION: Callable[[], dict] = _default_backup_observation
HARD_LOCK_SUMMARY: Callable[[], dict] = _default_hard_lock_summary


def _time_entry(label: str, moment: Any) -> dict:
    if not isinstance(moment, datetime):
        return {"label": label, "at": None, "at_cn": None, "state": "缺测"}
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=UTC)
    return {"label": label, "at": _iso_utc(moment), "at_cn": _cn(moment), "state": "已观测"}


def _clean_hard_lock_counts(counts: Any) -> Optional[dict]:
    if not isinstance(counts, dict):
        return None
    clean: Dict[str, int] = {}
    for key in _HARD_LOCK_COUNT_KEYS:
        value = counts.get(key)
        if isinstance(value, bool) or not isinstance(value, int) or value < 0:
            continue
        clean[key] = value
    return clean or None


def _hard_lock_entry() -> dict:
    try:
        summary = HARD_LOCK_SUMMARY()
    except Exception:
        summary = None
    if not isinstance(summary, dict):
        return {
            "mode": None,
            "mode_label": "缺测",
            "counts": None,
            "note": "硬锁摘要缺测。" + _HARD_LOCK_NOTE,
        }
    mode = summary.get("mode")
    if mode not in ("alert", "enforce"):
        mode = None
    if mode == "alert":
        label = "只读告警（不拦住合并）"
    elif mode == "enforce":
        label = "阻断开关已打开"
    else:
        label = "缺测"
    return {
        "mode": mode,
        "mode_label": label,
        "counts": _clean_hard_lock_counts(summary.get("counts")),
        "note": _HARD_LOCK_NOTE,
    }


def _quota_rows(data: Any) -> List[dict]:
    if not isinstance(data, dict):
        return []
    providers = data.get("providers")
    if isinstance(providers, list):
        return [row for row in providers if isinstance(row, dict)]
    return [row for row in data.values() if isinstance(row, dict)]


def _quota_observation(dash: Any) -> dict:
    """只投影证据状态和观测时点。余量字段即使出现在来源里也不复制。"""
    data = _safe_dash_read(dash, "quota_status")
    observed_at: Optional[datetime] = None
    saw = False
    for row in _quota_rows(data):
        if row.get("status") not in _QUOTA_OBSERVED:
            continue
        saw = True
        moment = _parse_dt(row.get("collected_at"))
        if moment is not None and (observed_at is None or moment > observed_at):
            observed_at = moment
    return {
        "evidence": "已核到" if saw else "缺测",
        "observed_at": _iso_utc(observed_at) if observed_at else None,
        "observed_at_cn": _cn(observed_at) if observed_at else None,
        "note": _QUOTA_NOTE,
    }


def _entry_checks_block(dash: Any, now: datetime) -> dict:
    del now
    try:
        observed = BACKUP_OBSERVATION()
    except Exception:
        observed = {}
    if not isinstance(observed, dict):
        observed = {}
    return {
        "note": _BACKUP_NOTE,
        "daily_backup": _time_entry("日备最近成功时间", observed.get("daily_success_at")),
        "weekly_archive": _time_entry("周归档最近时间", observed.get("weekly_archive_at")),
        "hard_lock": _hard_lock_entry(),
        "quota": _quota_observation(dash),
    }


def _build_ops(dash: Any, now: datetime) -> dict:
    return {
        "entry_checks": _guarded(_entry_checks_block, dash, now),
        "host": _guarded(lambda d, n: _host_metrics(n), dash, now),
        "services": _guarded(_services_block, dash, now),
        "freshness": _guarded(_build_freshness, dash, now),
        "security": _guarded(_security_block, dash, now),
        "placeholders": _guarded(_placeholders_block, dash, now),
    }


def _build_overseas_queue(dash: Any, now: datetime) -> dict:
    """海外情报五分项只读；与 Muse 交卷 overseas 块分离。"""
    return overseas_queue_blocks.build_overseas_queue_for_dash(dash)


def _build_commander(dash: Any, now: datetime) -> dict:
    return commander_briefing.build_commander(
        dash,
        now,
        find=_find,
        parse_time=_parse_dt,
        iso_utc=_iso_utc,
        cn=_cn,
        sensitive=_is_sensitive_text,
    )


# ---------------------------------------------------------------------------
# overview
# ---------------------------------------------------------------------------


def _build_overview(dash: Any, now: datetime) -> dict:
    services = _guarded(_services_block, dash, now)
    if not isinstance(services, list):
        services = []
    freshness = _guarded(_build_freshness, dash, now)
    fresh_items = freshness.get("items", []) if isinstance(freshness, dict) else []
    health_raw = _safe_dash_read(dash, "review_queue_health")
    health = health_raw if isinstance(health_raw, dict) else {}
    preview_raw = _safe_dash_read(dash, "review_queue_preview")
    preview = preview_raw if isinstance(preview_raw, dict) else {}
    raw_items = [it for it in (preview.get("items") or []) if isinstance(it, dict)]

    def _dwell(it: dict) -> float:
        try:
            return float(it.get("dwell_hours") or 0)
        except (TypeError, ValueError):
            return 0.0

    count = health.get("pending_count")
    if not isinstance(count, int):
        count = len(raw_items)
    overdue = sum(1 for it in raw_items if _dwell(it) > OVERDUE_HOURS)
    alert = health.get("alert_over_12h")
    if isinstance(alert, int) and alert > overdue:
        overdue = alert
    max_dwell = health.get("max_dwell_hours")
    if max_dwell is None:
        max_dwell = max((_dwell(it) for it in raw_items), default=0.0)

    level = "ok"
    reasons: List[str] = []
    down = [s for s in services if s.get("status") == "down"]
    if down:
        level = "error"
        reasons.extend(f"服务 {s.get('name')} 已停止" for s in down)
    problems = [it for it in fresh_items if it.get("status") != "ok" and not it.get("optional")]
    if problems:
        if level == "ok":
            level = "warn"
        reasons.append(f"{len(problems)} 个产物过期或缺失")
    if overdue > 0:
        if level == "ok":
            level = "warn"
        reasons.append(f"待审 {overdue} 条超 {int(OVERDUE_HOURS)} 小时")
    if not reasons:
        reasons.append("各项实时接口正常")
    return {
        "health": {"level": level, "label": _HEALTH_LABEL[level], "reasons": reasons},
        "last_refresh_at": _iso_utc(now),
        "last_refresh_at_cn": _cn(now),
        "review_backlog": {"count": count, "overdue_count": overdue, "max_dwell_hours": max_dwell},
        "auto_refresh_seconds": 60,
        "auto_refresh_note": "自动轮询本地实时接口（每 60 秒）",
    }


# ---------------------------------------------------------------------------
# 对外入口
# ---------------------------------------------------------------------------


def _guarded(fn: Callable[..., Any], dash: Any, now: datetime) -> Any:
    try:
        return fn(dash, now)
    except Exception:
        return {"available": False, "error": "source_unavailable"}


def _build_panorama(dash: Any, now: datetime) -> dict:
    return _guarded(panorama_report.build_panorama, dash, now)


_HANDLERS: Dict[str, Callable[[Any, datetime], dict]] = {
    "overview": _build_overview,
    "decision": _build_decision,
    "tasks": _build_tasks,
    "architecture": _build_architecture,
    "ops": _build_ops,
    "panorama": _build_panorama,
    "commander": _build_commander,
}


def build(section: str, dash: Any, now: datetime) -> dict:
    """构建指定 section 的 JSON 可序列化数据。未知 section 抛 FileNotFoundError。"""
    if section not in _HANDLERS:
        raise FileNotFoundError(f"未知驾驶舱页签: {section}")
    if now.tzinfo is None:
        now = now.replace(tzinfo=UTC)
    base: Dict[str, Any] = {
        "schema": SCHEMA,
        "section": section,
        "generated_at": _iso_utc(now),
        "generated_at_cn": _cn(now),
    }
    try:
        payload = _HANDLERS[section](dash, now)
    except Exception:
        payload = {"available": False, "error": "source_unavailable"}
    if isinstance(payload, dict):
        base.update(payload)
    return _redact_check(base)


if __name__ == "__main__":  # pragma: no cover
    section_name = sys.argv[1] if len(sys.argv) > 1 else "overview"

    class _NullDash:
        root = Path(".")
        vault = Path("./vault")
        ledger_path = None
        startup_identity = {}

        def read(self, source: str) -> Any:
            raise FileNotFoundError(source)

    print(json.dumps(build(section_name, _NullDash(), datetime.now(timezone.utc)), ensure_ascii=False, indent=2))
