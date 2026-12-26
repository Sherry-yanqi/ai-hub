"""Optional --live flags: --ecs, --codex, --no-codex-mention.

One plain-text order per message. Use Order-ID and optionally 目标仓库.
ECS: Action: status|health|queue|logs, logs requires Service and optional Lines.
Codex (--codex only): run local `codex exec` in an isolated git worktree
based on origin/main; the outer process commits/pushes and opens a Draft PR
only when files changed. Without --codex polling behavior is unchanged.
Optional queue retains only pending, screened tasks in the private vault.
"""
import fcntl
import os
import re
import shutil
import signal
import socket
import stat
import subprocess
import tempfile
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


PROXY_KEYS = ("HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy")
SECRET_KEYS = ("GMAIL_APP_PASSWORD", "JARVIS_SMTP_PASS", "GITHUB_TOKEN")


def sanitize_order(order):
    return re.sub(r"[^A-Za-z0-9._-]+", "-", order).strip("-.") or "order"


def codex_timeout(environ=None):
    env = os.environ if environ is None else environ
    try:
        value = int(env.get("CODEX_EXEC_TIMEOUT", "600"))
    except ValueError:
        value = 600
    return min(max(value, 1), 3600)


def codex_env(environ=None):
    """Minimal env for `codex exec`: never carries mail/GitHub secrets."""
    src = os.environ if environ is None else environ
    env = {"HOME": src.get("HOME") or str(Path.home()),
           "LANG": src.get("LANG") or "C.UTF-8"}
    codex_bin = src.get("CODEX_BIN") or shutil.which("codex") or "codex"
    dirs = ["/usr/local/bin", "/usr/bin", "/bin"]
    parent = str(Path(codex_bin).expanduser().parent)
    if parent and parent != ".":
        dirs.insert(0, parent)
    env["PATH"] = ":".join(dict.fromkeys(dirs))
    proxy = {}
    env_file = src.get("CODEX_PROXY_ENV_FILE")
    if env_file:
        try:
            for line in Path(env_file).read_text(encoding="utf-8").splitlines():
                line = line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                key, _, value = line.partition("=")
                if key.strip() in PROXY_KEYS:
                    proxy[key.strip()] = value.strip().strip("'\"")
        except OSError:
            proxy = {}
    for key in PROXY_KEYS:
        if src.get(key):
            proxy[key] = src[key]
    env.update({k: v for k, v in proxy.items() if v})
    for key in SECRET_KEYS:
        env.pop(key, None)
    return env, codex_bin


def _git(cwd, *args):
    return subprocess.run(["git", "-C", str(cwd), *args], capture_output=True,
                          text=True, errors="replace", timeout=120,
                          check=True).stdout


def _receipt(mail, order, status, branch, head="", pr_url="", files=(), summary=""):
    lines = [f"Order-ID: {order}", f"状态: {status}", f"分支: {branch}"]
    if head:
        lines.append(f"head SHA: {head}")
    if pr_url:
        lines.append(f"Draft PR: {pr_url}")
    lines.append("变更文件: " + (", ".join(files) if files else "无"))
    if summary:
        lines.append("摘要:\n" + redact(summary)[-2000:])
    mail(f"[Jarvis-Feedback] Codex｜回执 {order}", "\n".join(lines))


def run_codex_order(order, task, mail, api, *, repo_dir=None, environ=None,
                    popen_factory=None, git=None):
    """Execute one Codex order locally; returns status dict.

    Outer process owns git push + Draft PR creation; the codex subprocess
    gets a minimal env without mail/GitHub secrets.
    """
    env_src = os.environ if environ is None else environ
    git = git or _git
    popen_factory = popen_factory or subprocess.Popen
    repo = Path(repo_dir or env_src.get("CODEX_REPO_DIR")
                or Path(__file__).resolve().parents[1])
    # codex/** belongs to the cloud auto-PR workflow. Only this runner
    # owns the draft and its evidence on the separate ECS namespace.
    branch = "ecs-codex/" + sanitize_order(order)
    if not task.strip():
        raise ValueError("empty task")
    lock_dir = Path(env_src.get("JARVIS_BUS_ACK_DIR") or tempfile.gettempdir())
    lock_path = Path(env_src.get("CODEX_EXEC_LOCK") or lock_dir / "codex-exec.lock")
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    lock_file = lock_path.open("a+")
    try:
        try:
            fcntl.flock(lock_file, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            _receipt(mail, order, "排队阻塞（已有 Codex 任务运行）", branch)
            return {"status": "blocked", "branch": branch}
        tmp = Path(tempfile.mkdtemp(prefix="jarvis-codex-"))
        worktree = tmp / "wt"
        pushed = False
        try:
            git(repo, "fetch", "origin", "main")
            git(repo, "worktree", "add", "-b", branch, str(worktree), "origin/main")
            env, codex_bin = codex_env(env_src)
            prompt = (f"Order-ID: {order}\n任务: {task}\n"
                      "只在当前隔离 worktree 内修改并跑 python3 -m unittest discover -s tests -v，最后逐行原样输出 Ran 和 OK 或 FAILED 的摘要；"
                      "不要 commit、不要 push、不要创建 PR（外层流程负责）；"
                      "不要读取或输出任何密钥、Token、auth.json。")
            # Default codex sandbox is read-only; workspace-write is required
            # for codex to write files inside the isolated worktree.
            proc = popen_factory(
                [codex_bin, "exec", "--sandbox", "workspace-write", prompt],
                cwd=str(worktree), stdin=subprocess.DEVNULL,
                env=env, stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT, text=True,
                errors="replace", start_new_session=True)
            try:
                output, _ = proc.communicate(timeout=codex_timeout(env_src))
            except subprocess.TimeoutExpired:
                try:
                    os.killpg(proc.pid, signal.SIGKILL)
                except (ProcessLookupError, PermissionError, OSError):
                    proc.kill()
                try:
                    output, _ = proc.communicate(timeout=10)
                except Exception:
                    output = ""
                _receipt(mail, order, "超时强杀", branch, summary=output or "")
                return {"status": "timeout", "branch": branch}
            if getattr(proc, "returncode", 0) != 0:
                _receipt(mail, order, "Codex 非零退出，未推送", branch)
                return {"status": "failed", "branch": branch}
            status_out = git(worktree, "status", "--porcelain")
            files = [line[3:].strip() for line in status_out.splitlines() if line.strip()]
            if not files:
                _receipt(mail, order, "无改动，未建 PR", branch, summary=output or "")
                return {"status": "no_change", "branch": branch, "files": []}
            git(worktree, "add", "-A")
            git(worktree, "commit", "-m", f"Codex: {order}")
            head = git(worktree, "rev-parse", "HEAD").strip()
            paths = git(worktree, "diff", "--name-only", "--no-renames", "-z",
                        "origin/main...HEAD", "--").split("\0")
            evidence = draft_body(order, head, paths, output or "")
            git(worktree, "push", "origin", branch)
            pushed = True
            row = api(REPO + "/pulls", {
                "title": f"Codex: {order}", "head": branch, "base": "main",
                "draft": True,
                "body": evidence})
            pr_url = row.get("html_url", "")
            number = int(row["number"])
            try:
                api(f"{REPO}/pulls/{number}", {
                    "body": draft_body(order, head, paths, output or "", number)},
                    method="PATCH")
            except Exception:
                _receipt(mail, order, "草稿已建，编号回填失败，须人工核验，不重派",
                         branch, head=head, pr_url=pr_url, files=files)
                return {"status": "needs_review", "pr_number": number, "head": head}
            _receipt(mail, order, "已提交 Draft PR", branch, head=head,
                     pr_url=pr_url, files=files, summary=output or "")
            return {"status": "pr_created", "branch": branch, "head": head,
                    "pr_url": pr_url, "pr_number": row.get("number"), "files": files}
        except Exception as exc:  # never echo credentials from errors
            _receipt(mail, order, f"失败（{type(exc).__name__}）", branch,
                     summary=redact(str(exc)))
            return {"status": "failed", "branch": branch}
        finally:
            try:
                git(repo, "worktree", "remove", "--force", str(worktree))
            except Exception:
                pass
            try:
                git(repo, "branch", "-D", branch)
            except Exception:
                pass
            shutil.rmtree(tmp, ignore_errors=True)
    finally:
        lock_file.close()


def draft_body(order, head, paths, output, number=None):
    # Only accept bounded unittest summary lines. Never copy a model's free
    # text, prompts, file names or environment into the PR.
    summary = re.findall(r"(?m)^(?:Ran [0-9]+ tests? in [0-9.]+s|OK(?: \(skipped=[0-9]+\))?|FAILED \([a-z0-9=, ]+\))$", output)
    evidence = "\n".join(summary[-2:]) or "未采集到本地单测摘要，需核对 validate 原始日志"
    frontend = any(p.startswith("tests/fixtures/visual-acceptance/") or
                   p.lower().endswith((".html", ".css", ".js", ".mjs", ".ts", ".tsx", ".jsx", ".vue"))
                   for p in paths)
    screenshot = "需人工补充实际截图，禁止合并" if frontend else "无前端改动（N/A）"
    pr = f"#{number}" if number else "等待 GitHub 返回编号"
    return (f"Order-ID: {order}\n\n仅供独立复核，待人工决定。\n\n"
            f"## 批次号\n{order}\n\n## PR号\n{pr}\n\n## head SHA\n{head}\n\n"
            f"## CI结果\n待核对 [当前提交检查](https://github.com/{REPO}/commit/{head}/checks)\n\n"
            f"## 测试原始输出\n本地子进程摘要，未独立确认\n```text\n{evidence}\n```\n\n"
            f"## 截图\n{screenshot}")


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
    def __init__(self, db, api, *, ecs=False, codex=False, mention=True,
                 codex_runner=None, spool=None):
        self.spool = spool
        self.db, self.api, self.mention = db, api, mention
        self.codex_runner = codex_runner or (
            lambda order, task, mail: run_codex_order(order, task, mail, api))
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

    def submit(self, order, task, mail, message_id=None):
        # The bridge holds its exclusive vault lock across the check and run.
        saved = self.db.execute("SELECT number FROM codex_orders WHERE order_id=?", (order,)).fetchone()
        if saved:
            if saved[0] is None and not (self.spool and self.spool.known(order)):
                mail("[Jarvis-Alert] Codex 执行结果未知", f"Order-ID: {order}\n请人工核查，未重复执行")
            return
        if not task.strip() or len(task) > 16000:
            mail("[Jarvis-Alert] Codex 工单拒绝", f"Order-ID: {order}\n脱敏任务为空或过长")
            return
        if not scan_outbound_payload(task).allowed:
            mail("[Jarvis-Alert] Codex 工单拒绝", "外发扫描未通过，请核查脱敏内容")
            return
        if self.spool:
            return self.spool.enqueue(order, task, message_id)
        # Commit before running. A crash leaves an ambiguous order for
        # manual review instead of a duplicate execution.
        with self.db:
            self.db.execute("INSERT INTO codex_orders(order_id) VALUES (?)", (order,))
        result = self.codex_runner(order, task, mail) or {}
        if result.get("status") == "blocked":
            with self.db:
                self.db.execute("DELETE FROM codex_orders WHERE order_id=?", (order,))
            return
        number = result.get("pr_number") or 0
        with self.db:
            self.db.execute("UPDATE codex_orders SET number=? WHERE order_id=?", (number, order))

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

    def dispatch(self, subject, msg, mail, message_id=None):
        start = time.monotonic()
        order = "unknown"
        try:
            order, fields = parse(msg)
            if subject.startswith(CODEX):
                task = fields.pop("脱敏任务", "")
                if fields:
                    raise InvalidOrder
                return self.submit(order, task, mail, message_id)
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
