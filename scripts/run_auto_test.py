"""Run the offline evidence gate and optional public-feed smoke test."""
import argparse
import json
import os
import re
import shlex
import subprocess
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
QUERY = "AI engineering"


def run_script(script, args, tmp):
    return subprocess.run(
        [sys.executable, f"scripts/{script}.py", *args], cwd=ROOT,
        env=dict(os.environ, TMPDIR=str(tmp), PYTHONDONTWRITEBYTECODE="1"),
        capture_output=True, text=True, errors="replace", timeout=120,
    )


def offline(tmp):
    cmd = shlex.join([sys.executable, "-m", "unittest", "discover", "-s", "tests"])
    result = run_script("collect_evidence", ["--cmd", cmd], tmp)
    header, _, output = result.stdout.partition("\n## stdout")
    verified = "- Verdict: VERIFIED_PASS" in header.splitlines()
    count = re.search(r"^Ran (\d+) tests? in ", output, re.M)
    total = int(count[1]) if count else 0
    passed = (result.returncode == 0 and verified and total > 0
              and "- Exit code: 0" in header.splitlines())
    return dict(status="PASS" if passed else "FAIL", exit_code=result.returncode,
                verdict="VERIFIED_PASS" if verified else "UNVERIFIED", tests=total)


def valid_archive(data):
    if not isinstance(data, dict):
        return False
    rows = data.get("candidates")
    return (isinstance(rows, list) and bool(rows)
            and type(data.get("count")) is int and data["count"] == len(rows)
            and isinstance(data.get("fetched_at"), str) and bool(data["fetched_at"].strip())
            and data.get("queries") == [QUERY] and data.get("sources") == ["github", "hn"]
            and all(isinstance(row, dict) and type(row.get("score")) is int
                    and all(isinstance(row.get(k), str) and row[k].strip()
                            for k in ("title", "url", "source", "summary")) for row in rows))


def live(tmp):
    archive = tmp / "radar.json"
    result = run_script("ai_radar", ["--queries", QUERY, "--archive-out", str(archive)], tmp)
    if result.returncode or result.stderr.strip():
        errors = re.findall(r"^ai_radar warning: (github|hn) failed: (URLError|HTTPError|TimeoutError)$",
                            result.stderr, re.M)
        reason = ", ".join(f"{source} {kind}" for source, kind in errors)
        return dict(status="FAIL", exit_code=result.returncode, reason=reason or "radar error or warning")
    try:
        data = json.loads(archive.read_text(encoding="utf-8"))
    except (ValueError, OSError):
        return dict(status="FAIL", reason="unreadable archive")
    if not valid_archive(data):
        return dict(status="FAIL", reason="invalid archive fields or empty candidates")
    return dict(status="PASS", candidates=data["count"], exit_code=0)


def check(stage, tmp):
    try:
        return stage(tmp)
    except subprocess.TimeoutExpired:
        return dict(status="FAIL", reason="timeout")
    except OSError:
        return dict(status="FAIL", reason="process or filesystem error")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--live", action="store_true")
    parser.add_argument("--log-dir", type=Path, default=Path("logs"))
    args = parser.parse_args()
    try:
        logs = (ROOT / args.log_dir).resolve()
        logs.relative_to(ROOT)
        logs.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=logs) as directory:
            tmp = Path(directory)
            report = {"offline": check(offline, tmp),
                      "live": check(live, tmp) if args.live else {"status": "SKIPPED"}}
        passed = all(stage["status"] != "FAIL" for stage in report.values())
        report["status"] = "PASS" if passed else "FAIL"
        stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
        with tempfile.NamedTemporaryFile(mode="w", dir=logs, prefix=f"auto_test_{stamp}_",
                                         suffix=".json", delete=False, encoding="utf-8") as out:
            json.dump(report, out, indent=2)
            out.write("\n")
        print(Path(out.name).name, report["status"])
        return int(not passed)
    except (OSError, ValueError, RuntimeError):
        print("Report directory or write error: FAIL")
        return 1


if __name__ == "__main__":
    sys.exit(main())
