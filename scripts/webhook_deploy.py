#!/usr/bin/env python3
from __future__ import annotations

import hashlib
import hmac
import json
import os
import subprocess
import sys
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

VAULT_ENV = Path("/home/lixianrui/vault/.env")
LOG_FILE = Path("/home/lixianrui/vault/logs/webhook_deploy.log")
REPOS = {
    "ai-hub": Path("/home/lixianrui/ai-hub"),
    "investment-research-system": Path("/home/lixianrui/investment-research-system"),
}


def load_secret() -> str:
    if VAULT_ENV.exists():
        for raw in VAULT_ENV.read_text(encoding="utf-8").splitlines():
            if raw.strip().startswith("GITHUB_WEBHOOK_SECRET="):
                return raw.split("=", 1)[1].strip().strip('"').strip("'")
    return os.environ.get("GITHUB_WEBHOOK_SECRET", "").strip()


def log_msg(msg: str) -> None:
    ts = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")
    LOG_FILE.parent.mkdir(parents=True, exist_ok=True)
    with LOG_FILE.open("a", encoding="utf-8") as f:
        f.write(f"[{ts}] {msg}\n")


def run_deploy(repo_name: str, repo_dir: Path):
    if not (repo_dir / ".git").exists():
        return False, f"skip {repo_name}: .git not initialized"
    try:
        subprocess.run(["git", "-C", str(repo_dir), "fetch", "origin"], check=True, capture_output=True, text=True, timeout=30)
        res = subprocess.run(["git", "-C", str(repo_dir), "pull", "--ff-only"], check=True, capture_output=True, text=True, timeout=30)
        if repo_name == "ai-hub" and (repo_dir / "scripts" / "collect_status.py").exists():
            subprocess.run([sys.executable, str(repo_dir / "scripts" / "collect_status.py")], timeout=15)
        return True, res.stdout.strip() or "already up to date"
    except Exception as exc:
        return False, f"deploy error ({repo_name}): {exc}"


class Handler(BaseHTTPRequestHandler):
    def _reply(self, code: int, body: dict) -> None:
        raw = json.dumps(body, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def do_POST(self) -> None:
        if self.path.rstrip("/") not in ("/ai-hub/webhook", "/webhook"):
            return self._reply(404, {"error": "not found"})
        secret = load_secret()
        body = self.rfile.read(int(self.headers.get("Content-Length", "0")))
        expected = "sha256=" + hmac.new(secret.encode("utf-8"), body, hashlib.sha256).hexdigest()
        if not secret or not hmac.compare_digest(self.headers.get("X-Hub-Signature-256", ""), expected):
            log_msg(f"WARN invalid signature from {self.client_address[0]}")
            return self._reply(401, {"error": "invalid signature"})
        event = self.headers.get("X-GitHub-Event", "")
        if event == "ping":
            log_msg("INFO GitHub webhook ping verified")
            return self._reply(200, {"ok": True, "msg": "pong"})
        if event != "push":
            return self._reply(200, {"ok": True, "ignored_event": event})
        payload = json.loads(body.decode("utf-8"))
        ref, repo = payload.get("ref", ""), (payload.get("repository") or {}).get("name", "")
        if ref not in ("refs/heads/main", "refs/heads/master") or repo not in REPOS:
            return self._reply(200, {"ok": True, "ignored": f"{repo}:{ref}"})
        ok, detail = run_deploy(repo, REPOS[repo])
        log_msg(f"{'INFO' if ok else 'ERROR'} push {repo} ({ref}): {detail}")
        self._reply(200 if ok else 500, {"ok": ok, "repo": repo, "detail": detail})

    def log_message(self, *args) -> None:
        return


if __name__ == "__main__":
    log_msg("INFO webhook_deploy listening on 127.0.0.1:8765")
    HTTPServer(("127.0.0.1", 8765), Handler).serve_forever()
