#!/usr/bin/env python3
from __future__ import annotations
import json, shutil, subprocess, urllib.error, urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent.parent
OUT_STATUS = BASE_DIR / "outputs" / "system_status.json"

def sync_vault() -> None:
    vault_dir = Path("/home/lixianrui/vault")
    for sub in ("outputs", "archives", "context", "logs"):
        v_dir, h_dir = vault_dir / sub, BASE_DIR / sub
        if v_dir.is_dir() and h_dir.is_dir():
            for f in v_dir.iterdir():
                t = h_dir / f.name
                if f.is_file() and (not t.exists() or f.stat().st_mtime > t.stat().st_mtime + 1):
                    shutil.copy2(f, t)
            for f in h_dir.iterdir():
                t = v_dir / f.name
                if f.is_file() and (not t.exists() or f.stat().st_mtime > t.stat().st_mtime + 1):
                    shutil.copy2(f, t)

def file_meta(rel_path: str, warn_hours: float = 192.0) -> dict:
    p = BASE_DIR / rel_path
    if not p.exists():
        return {"path": rel_path, "exists": False, "status": "missing", "size_bytes": 0, "updated_at": None, "age_hours": None}
    st = p.stat()
    mtime = datetime.fromtimestamp(st.st_mtime, tz=timezone.utc)
    age_h = round((datetime.now(timezone.utc) - mtime).total_seconds() / 3600.0, 1)
    return {
        "path": rel_path, "exists": True, "status": "ok" if age_h <= warn_hours else "stale",
        "size_bytes": st.st_size, "updated_at": mtime.isoformat(timespec="seconds"), "age_hours": age_h,
    }

def next_monday_0800_utc(now: datetime) -> datetime:
    cand = now.replace(hour=8, minute=0, second=0, microsecond=0) + timedelta(days=(0 - now.weekday()) % 7)
    return cand + timedelta(days=7) if cand <= now else cand

def host_metrics() -> dict:
    du = shutil.disk_usage("/")
    disk_free_gb = round(du.free / (1024 ** 3), 1)
    disk_used_pct = round((du.used / du.total) * 100.0, 1) if du.total else 0.0
    mem_total_mb, mem_avail_mb = 0, 0
    mi = Path("/proc/meminfo")
    if mi.exists():
        kv = {}
        for line in mi.read_text(encoding="utf-8", errors="ignore").splitlines():
            parts = line.split()
            if len(parts) >= 2 and parts[1].isdigit():
                kv[parts[0].rstrip(":")] = int(parts[1])
        mem_total_mb = round(kv.get("MemTotal", 0) / 1024)
        mem_avail_mb = round(kv.get("MemAvailable", kv.get("MemFree", 0)) / 1024)
    healthy = (disk_used_pct < 85.0) and (mem_avail_mb == 0 or mem_avail_mb >= 200)
    return {
        "status": "ok" if healthy else "warn",
        "disk_free_gb": disk_free_gb,
        "disk_used_pct": disk_used_pct,
        "mem_avail_mb": mem_avail_mb,
        "mem_total_mb": mem_total_mb,
    }

def probe_webhook() -> tuple[str, str]:
    try:
        req = urllib.request.Request("http://127.0.0.1:8765/ai-hub/webhook", method="GET")
        with urllib.request.urlopen(req, timeout=2) as resp:
            return "ok", f"HTTP {resp.status} (127.0.0.1:8765)"
    except urllib.error.HTTPError as e:
        return "ok", f"HTTP {e.code} 监听正常 (127.0.0.1:8765)"
    except Exception as e:
        return "error", f"未响应: {e}"

def ops_status(cron_active: bool) -> dict:
    wh_st, wh_detail = probe_webhook()
    caddy_st, caddy_detail = "warn", "未检测到运行中的 Caddy 容器"
    try:
        res = subprocess.run(["docker", "ps", "--filter", "name=caddy", "--format", "{{.Names}} ({{.Status}})"], capture_output=True, text=True, timeout=4)
        out = res.stdout.strip()
        if res.returncode == 0 and out:
            caddy_st, caddy_detail = "ok", out.splitlines()[0]
    except Exception:
        pass

    leaked = []
    try:
        res = subprocess.run(["git", "-C", str(BASE_DIR), "ls-files"], capture_output=True, text=True, timeout=4)
        if res.returncode == 0:
            for f in res.stdout.splitlines():
                if f.endswith((".env", ".pem", ".key", ".db", ".sqlite")) and not f.endswith(".example.env"):
                    leaked.append(f)
    except Exception:
        pass

    scripts = sorted(p.name for p in (BASE_DIR / "ops" / "scripts").glob("*.sh")) if (BASE_DIR / "ops" / "scripts").is_dir() else []
    templates = []
    troot = BASE_DIR / "ops" / "templates"
    if troot.is_dir():
        templates = sorted(str(p.relative_to(BASE_DIR)) for p in troot.rglob("*") if p.is_file())

    return {
        "security_clean": len(leaked) == 0,
        "leaked_files": leaked,
        "services": [
            {"name": "GitHub Webhook 自动部署总线", "endpoint": "127.0.0.1:8765", "status": wh_st, "detail": wh_detail},
            {"name": "Caddy HTTPS 反向代理网关", "endpoint": "0.0.0.0:443 -> 容器", "status": caddy_st, "detail": caddy_detail},
            {"name": "Cron 后台定时调度守护", "endpoint": "系统 crontab", "status": "ok" if cron_active else "error", "detail": "ai_radar 每周定时已挂载" if cron_active else "未检测到定时条目"},
            {"name": "仓库零密钥安全扫描基线", "endpoint": "Git 跟踪树审计", "status": "ok" if not leaked else "error", "detail": "无 .env / 私钥 / 数据库文件入库" if not leaked else f"发现敏感文件: {leaked}"},
        ],
        "scripts": scripts,
        "templates": templates,
    }

def main() -> int:
    sync_vault()
    now = datetime.now(timezone.utc)
    cron_active = False
    try:
        res = subprocess.run(["crontab", "-l"], capture_output=True, text=True, timeout=5)
        cron_active = res.returncode == 0 and any("ai_radar.py" in l and not l.strip().startswith("#") for l in res.stdout.splitlines())
    except Exception:
        pass

    artifacts = {
        "raw_candidates": file_meta("archives/latest_candidates.json", 192),
        "curated_candidates": file_meta("outputs/curated_candidates.json", 192),
        "quant_signals": file_meta("outputs/quant_signals.json", 192),
        "roadmap_tasks": file_meta("outputs/roadmap_tasks.json", 720),
        "wechat_digest": file_meta("outputs/wechat_digest.txt", 192),
        "latest_report": file_meta("outputs/latest_report.md", 192),
        "architecture_doc": file_meta("context/my_architecture.md", 720),
    }

    curated_stats = {"raw_count": 0, "dedup_skipped": 0, "curated_count": 0, "model": "qwen-plus"}
    cp = BASE_DIR / "outputs" / "curated_candidates.json"
    if cp.exists():
        try:
            d = json.loads(cp.read_text(encoding="utf-8"))
            curated_stats = {"raw_count": d.get("raw_count", 0), "dedup_skipped": d.get("dedup_skipped", 0), "curated_count": d.get("count", 0), "model": d.get("model", "qwen-plus")}
        except Exception:
            pass

    hist_count = 0
    hp = BASE_DIR / "archives" / "seen_history.json"
    if hp.exists():
        try:
            h = json.loads(hp.read_text(encoding="utf-8"))
            if isinstance(h, dict):
                hist_count = len(h)
        except Exception:
            pass

    log_path = BASE_DIR / "logs" / "cron_radar.log"
    log_tail = "\n".join(log_path.read_text(encoding="utf-8", errors="replace").splitlines()[-30:]) if log_path.exists() else "暂无定时任务运行日志。"
    pipe_ok = artifacts["curated_candidates"]["status"] == "ok" and artifacts["wechat_digest"]["status"] == "ok"

    doc = {
        "generated_at": now.isoformat(timespec="seconds"),
        "pipeline_status": "ok" if pipe_ok else "stale",
        "cron": {"active": cron_active, "next_run_utc": next_monday_0800_utc(now).isoformat(timespec="seconds")},
        "host": host_metrics(),
        "ops": ops_status(cron_active),
        "metrics": {**curated_stats, "history_pool_count": hist_count},
        "artifacts": artifacts,
        "log_tail": log_tail,
    }
    OUT_STATUS.write_text(json.dumps(doc, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    sync_vault()
    print("collect_status ok")
    return 0

if __name__ == "__main__":
    raise SystemExit(main())
