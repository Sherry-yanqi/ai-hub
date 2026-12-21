#!/usr/bin/env python3
"""Update quantitative signals (10M MA & 12M momentum rank) in sector_cards.json."""

import argparse
from datetime import datetime
from importlib.util import module_from_spec, spec_from_file_location
import json
from pathlib import Path
import sys
import subprocess

if not __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from scripts.vault_paths import vault_dir

ROOT = Path(__file__).resolve().parents[2]

# 11 个板块对应的代表 ETF（东财 secid：1.=沪市，0.=深市）
SECTOR_ETF_MAP = {
    "cn-broad": ("1.510300", "沪深300ETF"),
    "chinext-50": ("0.159949", "创业板50ETF"),
    "hang-seng-tech": ("1.513130", "恒生科技ETF"),
    "nasdaq-100": ("1.513100", "纳指ETF"),
    "dividend-low-vol": ("1.512890", "红利低波ETF"),
    "gold": ("1.518880", "黄金ETF"),
    "robotics": ("1.562500", "机器人ETF"),
    "brokerages": ("1.512880", "证券ETF"),
    "semiconductors": ("1.512480", "半导体ETF"),
    "low-altitude": ("0.159378", "通用航空ETF"),
    "silver-economy": ("1.512170", "医疗ETF"),
}

TENCENT_URL = (
    "https://web.ifzq.gtimg.cn/appstock/app/fqkline/get"
    "?param={symbol},month,,,15,qfq"
)


def load_sector_updater():
    spec = spec_from_file_location("update_sector_card", ROOT / "ops/scripts/update_sector_card.py")
    module = module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def secid_to_tencent_symbol(secid):
    market, code = secid.split(".", 1)
    return ("sh" if market == "1" else "sz") + code


def fetch_monthly_closes(secid, timeout=10):
    symbol = secid_to_tencent_symbol(secid)
    url = TENCENT_URL.format(symbol=symbol)
    proc = subprocess.run(
        ["curl", "--noproxy", "*", "-fsSL", "--max-time", str(timeout), url],
        capture_output=True,
        text=True,
        check=True,
    )
    payload = json.loads(proc.stdout)
    item = (payload.get("data") or {}).get(symbol) or {}
    klines = item.get("qfqmonth") or item.get("month") or []
    closes = []
    for row in klines:
        if isinstance(row, list) and len(row) >= 3:
            closes.append(float(row[2]))
    return closes


def compute_metrics(closes):
    ma10_above = None
    if len(closes) >= 10:
        ma10 = sum(closes[-10:]) / 10.0
        ma10_above = bool(closes[-1] > ma10)
    momentum_12m = None
    if len(closes) >= 13 and closes[-13] > 0:
        momentum_12m = (closes[-1] / closes[-13]) - 1.0
    return {"ma10_above": ma10_above, "momentum_12m": momentum_12m}


def apply_quant_updates(cards, metrics_by_sector, now):
    ranked = sorted(
        (
            (sid, m["momentum_12m"])
            for sid, m in metrics_by_sector.items()
            if m.get("momentum_12m") is not None
        ),
        key=lambda x: x[1],
        reverse=True,
    )
    rank_map = {sid: idx + 1 for idx, (sid, _) in enumerate(ranked)}

    updated = 0
    for sector in cards.get("sectors", []):
        sid = sector.get("id")
        if sid not in metrics_by_sector:
            continue
        quant = sector.setdefault("quant", {})
        quant["ma10_above"] = metrics_by_sector[sid]["ma10_above"]
        quant["momentum_rank"] = rank_map.get(sid)
        quant.setdefault("valuation_pct", None)
        updated += 1

    if updated > 0:
        cards["updated_at"] = now.isoformat(timespec="seconds")
    return updated


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data-path", type=Path)
    parser.add_argument("--dry-run", action="store_true", help="仅拉取并打印计算结果，不写入磁盘")
    args = parser.parse_args(argv)
    args.data_path = args.data_path or vault_dir() / "outputs/sector_cards.json"

    updater = load_sector_updater()
    metrics_by_sector = {}
    failed = []
    for sid, (secid, label) in SECTOR_ETF_MAP.items():
        try:
            closes = fetch_monthly_closes(secid)
            metrics_by_sector[sid] = compute_metrics(closes)
        except (subprocess.SubprocessError, OSError, ValueError, KeyError, TypeError) as err:
            failed.append(f"{sid}({label}): {err}")

    if not metrics_by_sector:
        print("所有板块行情拉取失败，已按 fail-closed 停止写入。", file=sys.stderr)
        if failed:
            print("失败明细：", "; ".join(failed), file=sys.stderr)
        return 1

    now = datetime.now(updater.BEIJING)
    if args.dry_run:
        cards = updater.read_cards(args.data_path)
        apply_quant_updates(cards, metrics_by_sector, now)
        for s in cards.get("sectors", []):
            print(f"{s['id']:<18} quant={s.get('quant')}")
        if failed:
            print("部分失败：", "; ".join(failed), file=sys.stderr)
        return 0

    with updater.write_lock(args.data_path):
        cards = updater.read_cards(args.data_path)
        count = apply_quant_updates(cards, metrics_by_sector, now)
        updater.save_cards(args.data_path, cards)

    print(f"已更新 {count} 个板块的定量信号（失败 {len(failed)} 个）。")
    if failed:
        print("失败明细：", "; ".join(failed), file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
