#!/usr/bin/env python3
from __future__ import annotations
import json, shutil, subprocess
from datetime import datetime, timedelta, timezone
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent.parent
OUT_STATUS = BASE_DIR / "outputs" / "system_status.json"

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

def main() -> int:
    now = datetime.now(timezone.utc)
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
        "metrics": {**curated_stats, "history_pool_count": hist_count},
        "artifacts": artifacts,
        "log_tail": log_tail,
    }
    OUT_STATUS.write_text(json.dumps(doc, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print("collect_status ok")
    return 0

if __name__ == "__main__":
    raise SystemExit(main())
