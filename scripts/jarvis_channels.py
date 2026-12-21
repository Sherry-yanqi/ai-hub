"""Optional --live flags: --ecs, --codex, --no-codex-mention.

One plain-text order per message. Use Order-ID and optionally 目标仓库.
ECS: Action: status|health|queue|logs, logs requires Service and optional Lines.
Codex: only the ID and optional single-line 脱敏任务 are published.
SQLite in the bridge vault stores only issue metadata and alert delivery state.
"""
import os
import re
import shutil
import socket
import stat
import subprocess
import time
from collections import deque
from datetime import datetime, timedelta, timezone
from pathlib import Path

if __package__:
    from .guards.outbound_guard import scan_outbound_payload
else:
    from guards.outbound_guard import scan_outbound_payload

ECS = "[Jarvis-Task-ECS]"
CODEX = "[Jarvis-Task-Codex]"
REPO = "Sherry-yanqi/ai-hub"
ISSUES = REPO + "/issues"
LABEL = "runner:codex"
SERVICES = ("ai-hub-webhook-deploy", "ai-hub-dashboard-api")
POLLER = "run_poller.sh"


def redact(text):
    text = re.sub(r"(?is)-----BEGIN [^-]*PRIVATE KEY-----.*?(?:-----END [^-]*PRIVATE KEY-----|\Z)",
                  "[redacted]", text)
    text = re.sub(r"(?im)^.*(?:authorization|bearer|cookie|password|passwd|secret|token|"
                  r"api[-_ ]?key|private[-_ ]?key|credential|密钥|密码|\bkey\b|"
                  r"github_pat_|gh[pousr]_|sk-|AKIA|://[^/\s]+@).*$", "[redacted]", text)
    # A journal tail can start inside a PEM block, without its header.
    text = re.sub(r"(?m)^[A-Za-z0-9+/]{40,}={0,2}$", "[redacted]", text)
    return re.sub(r"(?<![^\s<>@])[^\s<>@]+@[^\s<>@]+", "[email]", text)


def run(*argv):
    return subprocess.run(argv, capture_output=True, text=True, errors="replace",
                          timeout=10, check=True, env={"LANG": "C.UTF-8"}).stdout


def status():
    rows = [run("systemctl", "show", "--property=Id,ActiveState,SubState,NRestarts",
                *SERVICES)]
    found = False
    for cmdline in Path("/proc").glob("[0-9]*/cmdline"):
        try:
            if cmdline.stat().st_uid != os.getuid():
                continue
            argv = cmdline.read_bytes().split(b"\0")
            if (len(argv) < 3 or not re.fullmatch(rb"python(?:3(?:\.\d+)?)?", os.path.basename(argv[0]))
                    or argv[1] not in (b"scripts/jarvis_bus_ack.py",
                                       os.fsencode(Path.home() / "ai-hub/scripts/jarvis_bus_ack.py"))
                    or b"--live" not in argv[2:]):
                continue
            state = (cmdline.parent / "stat").read_text().rsplit(")", 1)[1].split()[0]
        except (OSError, UnicodeError, IndexError):
            continue
        found = True
        rows.append(f"{POLLER} pid={cmdline.parent.name} state={state} NRestarts=unknown")
    if not found:
        rows.append(f"{POLLER} absent NRestarts=unknown")
    return "\n".join(rows)


def health():
    rows = [str(shutil.disk_usage("/")), f"load={os.getloadavg()}"]
    rows.extend(line for line in Path("/proc/meminfo").read_text().splitlines()
                if line.startswith(("MemTotal:", "MemAvailable:")))
    for port in (8765, 8766):
        with socket.socket() as sock:
            sock.settimeout(2)
            rows.append(f"{port} alive={sock.connect_ex(('127.0.0.1', port)) == 0}")
    return "\n".join(rows)


def logs(service, lines):
    if service != POLLER:
        return run("journalctl", "--no-pager", "-o", "cat", "-n", str(lines), "-u", service)

    # The nohup poller writes bridge.log directly (jarvis_bus_ack.main).
    root = Path.home() / "vault/jarvis_bus_ack"
    path = root / "bridge.log"
    unavailable = f"{POLLER} bridge.log 不可用"
    try:
        if Path(os.environ.get("JARVIS_BUS_ACK_DIR", "")) != root or path.resolve(strict=True) != path:
            return unavailable
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, "r", encoding="utf-8", errors="replace") as stream:
            if not stat.S_ISREG(os.fstat(fd).st_mode):
                return unavailable
            return "".join(deque(stream, maxlen=lines)) or f"{POLLER} bridge.log 为空"
    except (OSError, RuntimeError):
        return unavailable


class InvalidOrder(ValueError):
    pass


def parse(msg):
    part = msg.get_body(preferencelist=("plain",))
    fields = {}
    for line in (part.get_content() if part else "").splitlines():
        if not line.strip():
            continue
        pair = re.split("[:：]", line, maxsplit=1)
        if len(pair) != 2 or pair[0].strip() in fields:
            raise InvalidOrder
        fields[pair[0].strip()] = pair[1].strip()
    order = fields.pop("Order-ID", "")
    if (not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}", order)
            or fields.pop("目标仓库", REPO) != REPO):
        raise InvalidOrder
    return order, fields


class Channels:
    def __init__(self, db, api, *, ecs=False, codex=False, mention=True):
        self.db, self.api, self.mention = db, api, mention
        self.prefixes = ((ECS,) if ecs else ()) + ((CODEX,) if codex else ())
        if codex:
            db.execute("""CREATE TABLE IF NOT EXISTS codex_queue (
                number INTEGER PRIMARY KEY, created TEXT, alerted INTEGER DEFAULT 0)""")
            db.execute("""CREATE TABLE IF NOT EXISTS codex_orders (
                order_id TEXT PRIMARY KEY, number INTEGER)""")

    def pages(self, path):
        separator = "&" if "?" in path else "?"
        page = 1
        while True:
            rows = self.api(f"{path}{separator}per_page=100&page={page}")
            yield from rows
            if len(rows) < 100:
                return
            page += 1

    def opened(self):
        return [row for row in self.pages(ISSUES + "?state=open&labels=runner%3Acodex")
                if "pull_request" not in row]

    def overdue(self, row):
        created = datetime.fromisoformat(row["created_at"].replace("Z", "+00:00"))
        if datetime.now(timezone.utc) - created <= timedelta(minutes=30):
            return False
        for event in self.pages(f"{ISSUES}/{row['number']}/timeline"):
            if event["event"] != "cross-referenced":
                continue
            source = event["source"].get("issue", {})
            same_repo = (source.get("repository", {}).get("full_name") == REPO
                         or source.get("repository_url") == f"https://api.github.com/repos/{REPO}")
            if ("pull_request" in source and same_repo
                    and self.api(f"{REPO}/pulls/{source['number']}")["draft"]):
                return False
        return True

    def remember(self, row):
        with self.db:
            self.db.execute("INSERT OR IGNORE INTO codex_queue(number,created) VALUES (?,?)",
                            (row["number"], row["created_at"]))

    def inspect_queue(self, mail):
        if CODEX not in self.prefixes:
            return
        for row in self.opened():
            self.remember(row)
            number = row["number"]
            if self.db.execute("SELECT alerted FROM codex_queue WHERE number=?", (number,)).fetchone()[0]:
                continue
            if self.overdue(row):
                mail("[Jarvis-Alert] Codex 超时", f"{row['html_url']} 超过 30 分钟未检测到关联 Draft PR，请人工核查或重试")
                with self.db:
                    self.db.execute("UPDATE codex_queue SET alerted=1 WHERE number=?", (number,))

    def submit(self, order, task, mail):
        # The bridge holds its exclusive vault lock across the check and POST.
        saved = self.db.execute("SELECT number FROM codex_orders WHERE order_id=?", (order,)).fetchone()
        if saved:
            if saved[0] is None:
                mail("[Jarvis-Alert] Codex 建单结果未知", f"Order-ID: {order}\n请人工核查，未重复建单")
            return
        body = ("@codex\n" if self.mention else "") + "Order-ID: " + order
        if task:
            body += "\n" + redact(task)
        payload = {"title": order, "body": body, "labels": [LABEL]}
        if not scan_outbound_payload(task).allowed or not scan_outbound_payload(payload).allowed:
            mail("[Jarvis-Alert] Codex 工单拒绝", "外发扫描未通过，请核查脱敏内容")
            return
        current = self.opened()
        if current:
            mail("[Jarvis-Feedback] Codex 排队阻塞", f"Order-ID: {order}\n{current[0]['html_url']}")
            return
        # Commit before POST. A crash or lost response leaves an ambiguous order
        # for manual review, even if the remote issue has since been closed.
        with self.db:
            self.db.execute("INSERT INTO codex_orders(order_id) VALUES (?)", (order,))
        row = self.api(ISSUES, payload)
        with self.db:
            self.db.execute("UPDATE codex_orders SET number=? WHERE order_id=?", (row["number"], order))
        if not any(label["name"] == LABEL for label in row["labels"]):
            raise RuntimeError("missing runner label")
        self.remember(row)

    def execute(self, action, fields):
        if action == "logs":
            service = fields.pop("Service", "")
            lines = fields.pop("Lines", "50")
            if (fields or service not in (*SERVICES, POLLER)
                    or not re.fullmatch("[1-9][0-9]{0,2}", lines) or int(lines) > 200):
                raise InvalidOrder
            return logs(service, int(lines))
        if fields:
            raise InvalidOrder
        if action == "status":
            return status()
        if action == "health":
            return health()
        if action == "queue":
            rows = self.opened()
            return "\n".join([f"open={len(rows)}"] + [
                f"#{row['number']} timeout={self.overdue(row)}" for row in rows])
        raise InvalidOrder

    def dispatch(self, subject, msg, mail):
        start = time.monotonic()
        order = "unknown"
        try:
            order, fields = parse(msg)
            if subject.startswith(CODEX):
                task = fields.pop("脱敏任务", "")
                if fields:
                    raise InvalidOrder
                return self.submit(order, task, mail)
            action = fields.pop("Action", "")
            try:
                output = self.execute(action, fields)
            except (OSError, subprocess.SubprocessError) as exc:
                # Avoid forwarding stderr, URLs or credentials on probe failure.
                output = f"检查失败：{type(exc).__name__}"
        except InvalidOrder:
            mail("[Jarvis-Alert] 工单拒绝", f"Order-ID: {order}\n动作或参数不在白名单")
            return
        mail("[Jarvis-Feedback] ECS｜回执",
             f"Order-ID: {order}\nAction: {action}\n耗时: {time.monotonic()-start:.3f}s\n{redact(output)}")
