"""Authenticated Gmail channels, called only after Bridge verifies From and Sent.

One plain-text order per message. Both require Order-ID. Optional 目标仓库 must
be Sherry-yanqi/ai-hub. ECS takes Action (动作), and for logs only, Service
(服务) and Lines (行数). Codex publishes the remaining plain text as the
public task, never headers or attachments. JARVIS_CODEX_MENTION=0 disables
the default first-line @codex. The GitHub trigger is configured separately.
"""
from datetime import datetime, timedelta, timezone
import os
from pathlib import Path
import re
import shutil
import socket
import subprocess
import time

if __package__:
    from .guards.outbound_guard import scan_outbound_payload
    from .ops_journal import redact_text
else:
    from guards.outbound_guard import scan_outbound_payload
    from ops_journal import redact_text


ECS = "[Jarvis-Task-ECS]"
CODEX = "[Jarvis-Task-Codex]"
REPO = "Sherry-yanqi/ai-hub"
ISSUES = f"{REPO}/issues"
LABEL = "runner:codex"
DEADLINE = timedelta(minutes=30)
SERVICES = ("ai-hub-webhook-deploy", "ai-hub-dashboard-api")
POLLER = "run_poller.sh"
FIELD_NAMES = {"动作": "action", "服务": "service", "行数": "lines", "n": "lines"}
CREDENTIAL = re.compile(
    r"""(?ix) (?:authorization|bearer|cookie|password|passwd|secret|token|api[_-]?key|
    private[_-]?key|access[_-]?key|app[_-]?pass|密钥|密码)["']?(?:\s*[:=：]|\s+)
    | (?:key|auth|pass|pwd|signature)["']?\s*[:=：]"""
)


class Rejected(ValueError):
    """Invalid or non-public request. Never echo untrusted input."""


def parse_order(message, ecs):
    part = message.get_body(preferencelist=("plain",))
    if part is None:
        raise Rejected
    fields, task = {}, []
    allowed = {"order-id", "目标仓库", "工单类型"}
    if ecs:
        allowed.update(("action", "service", "lines"))
    for line in part.get_content().splitlines():
        pair = re.split("[:：]", line, maxsplit=1)
        name = pair[0].strip().lower()
        name = FIELD_NAMES.get(name, name)
        if len(pair) == 2 and name in allowed:
            if name in fields:
                raise Rejected
            fields[name] = pair[1].strip()
        elif ecs and line.strip():
            raise Rejected
        else:
            task.append(line)
    order = fields.get("order-id", "")
    if (not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}", order)
            or fields.get("目标仓库", REPO) != REPO
            or not scan_outbound_payload(order).allowed):
        raise Rejected
    return order, fields, "\n".join(task).strip()


def sanitized(text):
    # Remove whole assignment lines, including quoted values and short secrets.
    text = re.sub(r"(?s)-----BEGIN [^-]*PRIVATE KEY-----.*?(?:-----END [^-]*PRIVATE KEY-----|\Z)",
                  "[redacted]", text)
    text = "\n".join("[redacted]" if CREDENTIAL.search(line) else line for line in text.splitlines())
    clean, _ = redact_text(text)
    return clean if scan_outbound_payload(clean).allowed else "[redacted]"


def _read(argv):
    result = subprocess.run(argv, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                            stderr=subprocess.DEVNULL, text=True, errors="replace",
                            timeout=5, check=True, env={"LC_ALL": "C.UTF-8", "SYSTEMD_COLORS": "0"})
    return result.stdout.strip()


def _poller():
    """Find the script itself, not a grep match or an arbitrary command argument."""
    for proc in Path("/proc").glob("[0-9]*"):
        try:
            args = (proc / "cmdline").read_bytes().split(b"\0")
            if not args[0]:
                continue
            script = args[0]
            if os.path.basename(script) in (b"bash", b"sh", b"dash"):
                script = next((a for a in args[1:] if not a.startswith(b"-")), b"")
            if os.path.basename(script) != POLLER.encode():
                continue
            group = (proc / "cgroup").read_text()
        except OSError:
            continue
        unit = re.search(r"/([\w.@-]+\.service)$", group, re.MULTILINE)
        return proc.name, unit[1] if unit else None
    return None, None


def service_status():
    rows = []
    pid, unit = _poller()
    for name in (*SERVICES, POLLER):
        if name == POLLER and not unit:
            state = "running" if pid else "not_found"
            rows.append(f"{name}: state={state} pid={pid or '-'} NRestarts=unknown")
            continue
        target = unit if name == POLLER else name + ".service"
        try:
            output = _read(["/usr/bin/systemctl", "show", "--no-pager",
                            "--property=LoadState,ActiveState,SubState,MainPID,NRestarts", "--", target])
            if name == POLLER and f"MainPID={pid}" not in output.splitlines():
                # A parent (e.g. cron) may own the cgroup. Its restarts are unrelated.
                output = f"state=running pid={pid} NRestarts=unknown"
        except (OSError, subprocess.SubprocessError):
            output = "state=unknown NRestarts=unknown"
        rows.append(f"{name}:\n{output}")
    return "\n".join(rows)


def service_logs(service, lines):
    if service not in (*SERVICES, POLLER) or not re.fullmatch(r"[1-9][0-9]{0,2}", lines):
        raise Rejected
    count = min(int(lines), 200)
    if service == POLLER:
        # The poller may share a unit with other processes. Never export that whole journal.
        pid, _ = _poller()
        selector = ["--boot=0", f"_PID={pid}" if pid else "SYSLOG_IDENTIFIER=run_poller.sh"]
    else:
        selector = ["--unit", service + ".service"]
    return _read(["/usr/bin/journalctl", "--no-pager", "--quiet", "--output=short-iso",
                  "--lines", str(count), *selector]) or "(no entries)"


def health():
    disk = shutil.disk_usage("/")
    rows = [f"disk_free={disk.free >> 20} MiB disk_total={disk.total >> 20} MiB",
            f"load={os.getloadavg()}"]
    rows.extend(line for line in Path("/proc/meminfo").read_text().splitlines()
                if line.startswith(("MemTotal:", "MemAvailable:")))
    for port in (8765, 8766):
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=2):
                state = "up"
        except OSError:
            state = "down"
        rows.append(f"port {port}: {state}")
    return "\n".join(rows)


def issue_url(number):
    return f"https://github.com/{ISSUES}/{int(number)}"


def created_at(row):
    return datetime.fromisoformat(row["created_at"].replace("Z", "+00:00")).astimezone(timezone.utc)


def pages(api, path):
    page = 1
    while True:
        rows = api(f"{path}&per_page=100&page={page}")
        if not isinstance(rows, list):
            raise RuntimeError("invalid GitHub list")
        yield from rows
        if len(rows) < 100:
            return
        page += 1


def open_issues(api):
    return [row for row in pages(api, f"{ISSUES}?state=open&labels={LABEL}")
            if "pull_request" not in row and row["state"] == "open"
            and any(label["name"] == LABEL for label in row["labels"])]


# Require an explicit same-repository reference, e.g. Refs #123.
ISSUE_REF = re.compile(
    rf"(?<![a-z0-9_./-])(?:#|{re.escape(REPO)}#|https://github\.com/{re.escape(ISSUES)}/)([0-9]+)(?![a-z0-9_])",
    re.IGNORECASE,
)


def draft_refs(api):
    refs = set()
    for pr in pages(api, f"{REPO}/pulls?state=open"):
        if pr.get("draft"):
            text = f"{pr.get('title', '')}\n{pr.get('body') or ''}"
            refs.update(int(number) for number in ISSUE_REF.findall(text))
    return refs


def queue_status(api, now):
    issues = open_issues(api)
    refs = draft_refs(api) if issues else set()
    rows = [f"open {LABEL}: {len(issues)}"]
    for issue in issues:
        number = issue["number"]
        overdue = now - created_at(issue) > DEADLINE
        state = "draft" if number in refs else ("timeout" if overdue else "waiting")
        rows.append(f"{issue_url(number)} {state}")
    return "\n".join(rows)


def ecs_action(fields, api):
    action = fields.get("action")
    if action == "logs":
        return service_logs(fields.get("service"), fields.get("lines", "50"))
    if "service" in fields or "lines" in fields:
        raise Rejected
    if action == "health":
        return health()
    if action == "status":
        return service_status()
    if action == "queue":
        return queue_status(api, datetime.now(timezone.utc))
    raise Rejected


class Channels:
    def __init__(self, db, mail, api):
        self.db, self.mail, self.api = db, mail, api
        db.execute("""CREATE TABLE IF NOT EXISTS codex_orders (
            id TEXT PRIMARY KEY, number INTEGER UNIQUE, created TEXT NOT NULL, labelled INTEGER NOT NULL,
            acked INTEGER DEFAULT 0, checked INTEGER DEFAULT 0)""")

    def handle(self, message):
        ecs = message["Subject"].startswith(ECS)
        try:
            order, fields, task = parse_order(message, ecs)
        except Rejected:
            self.mail("[Jarvis-Alert] 工单字段异常", "请核查 Order-ID、目标仓库和工单字段。")
            return
        if ecs:
            start = time.monotonic()
            try:
                output = ecs_action(fields, self.api)
            except Rejected:
                self.mail("[Jarvis-Alert] ECS｜拒绝非白名单动作或参数", f"Order-ID: {order}")
                return
            except (OSError, subprocess.SubprocessError, ValueError, RuntimeError, KeyError) as exc:
                self.mail("[Jarvis-Alert] ECS｜只读检查失败", f"Order-ID: {order}\n{type(exc).__name__}")
                return
            elapsed = time.monotonic() - start
            self.mail(f"[Jarvis-Feedback] ECS｜回执 {order}",
                      f"Order-ID: {order}\n动作: {fields['action']}\n耗时: {elapsed:.3f}s\n{sanitized(output)}")
            return
        if (not task or len(task) > 64000 or sanitized(task) != task
                or re.search(r"@codex\b", task, re.IGNORECASE)):
            self.mail("[Jarvis-Alert] Codex｜请核查公开任务正文", f"Order-ID: {order}")
            return
        self.submit(order, task)

    def submit(self, order, task):
        # Serialize the remote check and creation across pollers sharing the vault.
        # Persist before SMTP so a failed receipt cannot trigger another Issue.
        blocked = False
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            saved = self.db.execute("SELECT number,acked,labelled FROM codex_orders WHERE id=?", (order,)).fetchone()
            if saved:
                number, acked, labelled = saved
                if acked:
                    return
            else:
                opened = open_issues(self.api)
                if opened:
                    issue = opened[0]
                    blocked = True
                else:
                    mention = os.environ.get("JARVIS_CODEX_MENTION", "1").lower() not in ("0", "false", "off")
                    body = ("@codex\n" if mention else "") + f"Order-ID: {order}\n\n{task}"
                    issue = self.api(ISSUES, {"title": order, "body": body, "labels": [LABEL]})
                number = int(issue["number"])
                if not blocked:
                    labelled = any(item["name"] == LABEL for item in issue["labels"])
                    self.db.execute("INSERT INTO codex_orders(id,number,created,labelled) VALUES (?,?,?,?)",
                                    (order, number, created_at(issue).isoformat(), labelled))
        link = issue_url(number)
        if blocked:
            self.mail(f"[Jarvis-Feedback] 排队阻塞 {order}",
                      f"Order-ID: {order}\n进行中: {link}\n未新建工单，请在当前 Issue 关闭后重发。")
            return
        if not labelled:
            self.mail("[Jarvis-Alert] Codex｜未应用 runner:codex 标签", f"Order-ID: {order}\nIssue: {link}")
        else:
            self.mail(f"[Jarvis-Feedback] Codex｜ACK {order}", f"Order-ID: {order}\nIssue: {link}")
        with self.db:
            self.db.execute("UPDATE codex_orders SET acked=1 WHERE id=?", (order,))

    def watch(self, now=None):
        now = now or datetime.now(timezone.utc)
        pending = self.db.execute(
            "SELECT id,number,created FROM codex_orders WHERE checked=0 AND labelled=1"
        ).fetchall()
        for order, number, created in pending:
            if now - datetime.fromisoformat(created) <= DEADLINE:
                continue
            issue = self.api(f"{ISSUES}/{number}")
            if issue["state"] == "open" and number not in draft_refs(self.api):
                self.mail(f"[Jarvis-Alert] Codex｜超过 30 分钟未发现 Draft PR {order}",
                          f"Order-ID: {order}\nIssue: {issue_url(number)}\n请人工核查或重试。")
            with self.db:
                self.db.execute("UPDATE codex_orders SET checked=1 WHERE id=?", (order,))
