from __future__ import annotations

import argparse
import json
from pathlib import Path

from summarize_guard import evaluate_fixture


def _replace_trial_root(value, trial_root: Path):
    token = "__TRIAL_ROOT__"
    if isinstance(value, str):
        return value.replace(token, str(trial_root))
    if isinstance(value, list):
        return [_replace_trial_root(x, trial_root) for x in value]
    if isinstance(value, dict):
        return {k: _replace_trial_root(v, trial_root) for k, v in value.items()}
    return value


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Offline structural gate for trial fixtures (non-production)."
    )
    parser.add_argument("fixture", help="Path to fixture JSON file")
    parser.add_argument(
        "--expect",
        choices=("accept", "reject"),
        required=True,
        help="Expected decision for this fixture",
    )
    parser.add_argument(
        "--out",
        default="results/gate-report.json",
        help="Output report path, relative to trial root by default",
    )
    args = parser.parse_args()

    trial_root = Path(__file__).resolve().parent
    fixture_path = Path(args.fixture)
    if not fixture_path.is_absolute():
        fixture_path = (trial_root / fixture_path).resolve()

    payload = json.loads(fixture_path.read_text())
    payload = _replace_trial_root(payload, trial_root.resolve())
    result = evaluate_fixture(payload)

    report = {
        "fixture": str(fixture_path.relative_to(trial_root)),
        "expected": args.expect,
        "decision": result["decision"],
        "ok": result["decision"] == args.expect,
        "gaps_count": len(result["gaps"]),
        "tool_calls_count": len(result["tool_calls"]),
        "gaps": result["gaps"],
        "citations": result["citations"],
    }

    out_path = Path(args.out)
    if not out_path.is_absolute():
        out_path = (trial_root / out_path).resolve()
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(report, ensure_ascii=False, indent=2))

    print(json.dumps(report, ensure_ascii=False))
    return 0 if report["ok"] else 2


if __name__ == "__main__":
    raise SystemExit(main())
