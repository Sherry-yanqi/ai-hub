"""Opt-in Gmail bridge. Only --live starts polling (one instance per vault).

Plain text contract, one field per line (ASCII or Chinese colon):
Order-ID：Jarvis-Task-Grok-20261221-BusIssuesACK
目标仓库：Sherry-yanqi/ai-hub

工单类型 is optional. Explicit 内容排期、投研同步、出图 stay in mail.
Set JARVIS_BUS_ACK_DIR to the absolute private state directory (required).
Supply GMAIL_APP_PASSWORD and GITHUB_TOKEN via the host environment.
Only the order identifier is published. Keep logs/screenshots in PR/Issue
comments or Actions artifacts. This bridge sends intake ACKs, not final reports.
"""
import argparse
import base64
import calendar
import fcntl
import imaplib
import json
import logging
import os
import re
import smtplib
import socket
import sqlite3
import ssl
import time
from datetime import datetime, timedelta, timezone
from email import policy
from email.message import EmailMessage
from email.parser import BytesParser
from pathlib import Path
from urllib.parse import unquote, urlsplit
from urllib.request import Request, urlopen

OWNER = "fangxiacn@gmail.com"
PREFIX = "[Jarvis-Task-Grok]"
REPOS = {"Sherry-yanqi/" + name for name in
         ("ai-hub", "investment-research-system", "jarvis-reader")}
STATUS = "status:执行中"
POLL_SECONDS = 120
LOG = logging.getLogger("jarvis_bus_ack")


def checked(response):
    status, data = response
    if status != "OK":
        raise RuntimeError("IMAP operation failed")
    return data


def gmail_labels(meta):
    start = re.search(rb'X-GM-LABELS \(', meta)
    if not start:
        return []
    pos = start.end()
    labels = []
    while True:
        match = re.match(rb'(?:"((?:[^"\\]|\\["\\])*)"|([^ "()]+))( +|\))', meta[pos:])
        if not match:
            return []
        quoted, atom, delimiter = match.groups()
        labels.append(atom if atom is not None else re.sub(rb'\\(["\\])', rb'\1', quoted))
        if delimiter == b')':
            return labels
        pos += match.end()


def failure_summary(exc, stage):
    # Server responses and exception messages may contain credentials.
    if isinstance(exc, TimeoutError):
        reason = "连接超时"
    elif isinstance(exc, imaplib.IMAP4.error):
        reason = "IMAP 请求失败"
    elif isinstance(exc, smtplib.SMTPAuthenticationError):
        reason = "SMTP 认证失败"
    elif isinstance(exc, ConnectionError):
        reason = "连接失败"
    else:
        reason = stage
    return f"{type(exc).__name__}（{reason}）"


def inbox(seen=lambda key: False, prefixes=()):
    # Only an explicitly injected proxy (load_proxy_env_file) tunnels IMAP;
    # ambient HTTPS_PROXY in the host env must not change poller behavior.
    proxy_url = mail_proxy_url() if os.environ.get("JARVIS_PROXY_INJECTED") else None
    if proxy_url:
        # Proxy configured: tunnel only. Failure must surface as an alert,
        # never silently fall back to a direct connection.
        client_ctx = ProxyIMAP4_SSL("imap.gmail.com", proxy_url, timeout=15,
                                    ssl_context=ssl.create_default_context())
    else:
        client_ctx = imaplib.IMAP4_SSL("imap.gmail.com", timeout=15,
                                       ssl_context=ssl.create_default_context())
    with client_ctx as client:
        checked(client.login(OWNER, os.environ["GMAIL_APP_PASSWORD"]))
        checked(client.select("INBOX", readonly=True))
        # Include malformed prefixes and untrusted senders for alerting.
        # Yesterday covers midnight and already-read mail from the other watcher.
        day = datetime.now(timezone.utc) - timedelta(days=1)
        since = f"{day.day:02}-{calendar.month_abbr[day.month]}-{day.year}"
        query = 'SUBJECT "Jarvis-Task-Grok"'
        for prefix in prefixes:
            query = f'OR SUBJECT "{prefix[1:-1]}" {query}'
        ids = checked(client.uid("SEARCH", None, f'SINCE {since} {query}'))[0]
        for uid in reversed(ids.split()):
            meta = checked(client.uid("FETCH", uid, "(X-GM-MSGID X-GM-LABELS)"))[0]
            key = re.search(rb'X-GM-MSGID (\d+)', meta)[1].decode()
            if seen(key):
                continue
            tokens = gmail_labels(meta)
            data = checked(client.uid("FETCH", uid, "(BODY.PEEK[])"))
            raw = next(row[1] for row in data if isinstance(row, tuple))
            yield key, tokens, raw



SMTP_HOST = "smtp.gmail.com"
SMTP_PORT = 465
SMTP_TIMEOUT = 15
_PROXY_ENV_KEYS = ("HTTPS_PROXY", "https_proxy", "HTTP_PROXY", "http_proxy")
_CONNECT_HEADER_LIMIT = 65536


def mail_proxy_url(environ=None):
    env = os.environ if environ is None else environ
    for key in _PROXY_ENV_KEYS:
        value = (env.get(key) or "").strip()
        if value:
            return value
    return None


def load_proxy_env_file(path=None, environ=None):
    """Load proxy vars from a repo-external chmod-600 env file.

    Only proxy keys are read. Injected into this poller process only
    (and, via codex_env, its codex exec child); never global routing.
    Returns the loaded dict; raises OSError (redacted) on loose perms.
    """
    env = os.environ if environ is None else environ
    path = path or env.get("JARVIS_PROXY_ENV_FILE") or env.get("CODEX_PROXY_ENV_FILE")
    if not path:
        return {}
    info = os.stat(path)
    if info.st_mode & 0o077:
        raise OSError("proxy env file permissions too open (require chmod 600)")
    loaded = {}
    for line in Path(path).read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        if key.strip() in _PROXY_ENV_KEYS and value.strip():
            loaded[key.strip()] = value.strip().strip("'\"")
    if loaded:
        env["JARVIS_PROXY_INJECTED"] = "1"
    if environ is None:
        os.environ.update(loaded)
    return loaded


def redact_proxy_url(url):
    try:
        parts = urlsplit(url)
    except ValueError:
        return "proxy"
    host = parts.hostname or ""
    if not host:
        return "proxy"
    port = f":{parts.port}" if parts.port else ""
    scheme = parts.scheme or "http"
    if parts.username is not None or parts.password is not None:
        return f"{scheme}://***:***@{host}{port}"
    return f"{scheme}://{host}{port}"


def _proxy_endpoint(url):
    try:
        parts = urlsplit(url)
    except ValueError:
        raise OSError("invalid mail proxy URL") from None
    scheme = (parts.scheme or "http").lower()
    if scheme != "http" or not parts.hostname:
        raise OSError("unsupported mail proxy URL " + redact_proxy_url(url))
    return parts.hostname, parts.port or 80, parts.username, parts.password


def open_http_connect_tunnel(proxy_url, dest_host, dest_port, timeout):
    redacted = redact_proxy_url(proxy_url)
    sock = None
    try:
        proxy_host, proxy_port, username, password = _proxy_endpoint(proxy_url)
        sock = socket.create_connection((proxy_host, proxy_port), timeout=timeout)
        headers = [
            f"CONNECT {dest_host}:{dest_port} HTTP/1.1",
            f"Host: {dest_host}:{dest_port}",
        ]
        if username is not None:
            token = base64.b64encode(
                f"{unquote(username)}:{unquote(password or '')}".encode()
            ).decode("ascii")
            headers.append("Proxy-Authorization: Basic " + token)
        sock.sendall(("\r\n".join(headers) + "\r\n\r\n").encode("ascii"))
        buf = b""
        while b"\r\n\r\n" not in buf:
            chunk = sock.recv(4096)
            if not chunk:
                raise OSError("mail proxy closed before CONNECT response via " + redacted)
            buf += chunk
            if len(buf) > _CONNECT_HEADER_LIMIT:
                raise OSError("mail proxy CONNECT response too large via " + redacted)
        status_line = buf.split(b"\r\n", 1)[0].decode("iso-8859-1", "replace")
        fields = status_line.split(" ", 2)
        try:
            code = int(fields[1])
        except (IndexError, ValueError):
            raise OSError("mail proxy CONNECT failed via " + redacted) from None
        if code != 200:
            raise OSError(f"mail proxy CONNECT failed: HTTP {code} via {redacted}")
        return sock
    except OSError as exc:
        if sock is not None:
            sock.close()
        message = str(exc)
        if _proxy_secret_in(message, proxy_url):
            raise OSError("mail proxy connection failed via " + redacted) from None
        if message.startswith("mail proxy ") or message.startswith("invalid mail ") or message.startswith("unsupported mail "):
            raise
        raise OSError("mail proxy connection failed via " + redacted) from None
    except Exception:
        if sock is not None:
            sock.close()
        raise OSError("mail proxy connection failed via " + redacted) from None


def _proxy_secret_in(message, proxy_url):
    try:
        parts = urlsplit(proxy_url)
    except ValueError:
        return False
    secrets = [parts.username, parts.password, unquote(parts.username or ""),
               unquote(parts.password or "")]
    return any(secret and secret in message for secret in secrets)


class ProxySMTP_SSL(smtplib.SMTP_SSL):
    def __init__(self, host, port, proxy_url, *, timeout, context):
        self._proxy_url = proxy_url
        super().__init__(host, port, timeout=timeout, context=context)

    def _get_socket(self, host, port, timeout):
        raw = open_http_connect_tunnel(self._proxy_url, host, port, timeout)
        try:
            return self.context.wrap_socket(raw, server_hostname=self._host)
        except Exception:
            raw.close()
            raise OSError(
                "mail proxy TLS handshake failed via " + redact_proxy_url(self._proxy_url)
            ) from None


class ProxyIMAP4_SSL(imaplib.IMAP4_SSL):
    def __init__(self, host, proxy_url, *, timeout, ssl_context):
        self._proxy_url = proxy_url
        super().__init__(host, timeout=timeout, ssl_context=ssl_context)

    def _create_socket(self, timeout):
        raw = open_http_connect_tunnel(self._proxy_url, self.host, self.port, timeout)
        try:
            return self.ssl_context.wrap_socket(raw, server_hostname=self.host)
        except Exception:
            raw.close()
            raise OSError(
                "mail proxy TLS handshake failed via " + redact_proxy_url(self._proxy_url)
            ) from None


def smtp_send(message):
    proxy_url = mail_proxy_url()
    if not proxy_url:
        with smtplib.SMTP_SSL("smtp.gmail.com", 465, timeout=15,
                              context=ssl.create_default_context()) as client:
            client.login(OWNER, os.environ["GMAIL_APP_PASSWORD"])
            client.send_message(message)
        return
    with ProxySMTP_SSL(SMTP_HOST, SMTP_PORT, proxy_url, timeout=SMTP_TIMEOUT,
                       context=ssl.create_default_context()) as client:
        client.login(OWNER, os.environ["GMAIL_APP_PASSWORD"])
        client.send_message(message)


def send_owner_mail(subject, body, *, send=None):
    msg = EmailMessage()
    msg["From"] = msg["To"] = OWNER
    msg["Subject"] = subject
    msg.set_content(body)
    if send is None:
        send = smtp_send
    send(msg)


def github(path, payload=None, *, method=None):
    request = Request("https://api.github.com/repos/" + path,
                      data=json.dumps(payload).encode() if payload else None, method=method,
                      headers={"Authorization": "Bearer " + os.environ["GITHUB_TOKEN"],
                               "Content-Type": "application/json"})
    with urlopen(request, timeout=15) as response:
        return json.load(response)


def ensure_issue(repo, order, api=github):
    path = repo + "/issues"
    marker = "Order-ID: " + order
    page = 1
    while True:
        rows = api(f"{path}?state=all&per_page=100&page={page}")
        for row in rows:
            if "pull_request" in row or marker not in (row["body"] or "").splitlines():
                continue
            number = row["number"]
            labels = row["labels"]
            if row["state"] == "closed" or any(
                    item["name"].startswith("status:") and item["name"] != STATUS
                    for item in labels):
                raise ValueError("existing workflow state requires review")
            if not any(item["name"] == STATUS for item in labels):
                labels = api(f"{path}/{number}/labels", {"labels": [STATUS]})
            break
        else:
            if len(rows) == 100:
                page += 1
                continue
            created = api(path, {"title": order, "body": marker, "labels": [STATUS]})
            number, labels = created["number"], created["labels"]
        if not any(item["name"] == STATUS for item in labels):
            raise RuntimeError("missing execution label")
        return f"https://github.com/{repo}/issues/{number}"


def field_pairs(message):
    part = message.get_body(preferencelist=("plain",))
    body = part.get_content() if part else ""
    for line in body.splitlines():
        pair = re.split("[:：]", line, maxsplit=1)
        if len(pair) == 2:
            yield pair[0].strip(), pair[1].strip()


def task_fields(message):
    fields = {}
    for name, value in field_pairs(message):
        fields.setdefault(name, []).append(value)
    return fields


def task_sections(message):
    pairs = [(k, v) for k, v in field_pairs(message)
             if k in {"Order-ID", "目标仓库", "工单类型"}]
    fields = {}
    for i, (name, value) in enumerate(pairs):
        # A type immediately preceding the next ID belongs to that order.
        new_type = (name == "工单类型" and i + 1 < len(pairs)
                    and pairs[i + 1][0] == "Order-ID")
        if "Order-ID" in fields and (name == "Order-ID" or new_type):
            yield fields
            fields = {}
        fields.setdefault(name, []).append(value)
    yield fields


class Bridge:
    def __init__(self, db, receive, issue, send, channels=None):
        self.channels = channels
        self.db, self.receive, self.issue, self.send = db, receive, issue, send
        db.execute("CREATE TABLE IF NOT EXISTS seen (id TEXT PRIMARY KEY)")
        db.execute("""CREATE TABLE IF NOT EXISTS orders (
            id TEXT PRIMARY KEY, repo TEXT, url TEXT, accepted TEXT, acked INTEGER)""")
        self.failures = 0

    def mail(self, subject, body):
        send_owner_mail(subject, body, send=self.send)

    def alert(self, reason, key, detail=None):
        LOG.error("%s id=%s", reason, key)
        body = f"{reason}\nID: {key}"
        if detail:
            body += f"\n最近一次失败：{detail}"
        self.mail("[Jarvis-Alert] " + reason, body)

    def handle(self, key, labels, raw):
        msg = BytesParser(policy=policy.default).parsebytes(raw)
        sender = msg["From"]
        prefixes = (PREFIX,) + (self.channels.prefixes if self.channels else ())
        if not (sender and not sender.defects and len(msg.get_all("From")) == 1
                and len(sender.addresses) == 1 and sender.addresses[0].addr_spec.lower() == OWNER
                and len(msg.get_all("Subject", [])) == 1 and msg["Subject"].startswith(prefixes)
                and rb"\Sent" in labels):
            self.alert("防伪校验失败", key)
            return
        if not msg["Subject"].startswith(PREFIX):
            self.channels.dispatch(msg["Subject"], msg, self.mail, message_id=key)
            return
        for fields in task_sections(msg):
            self.handle_order(key, fields)

    def handle_order(self, key, fields):
        kinds = fields.get("工单类型", [])
        if len(kinds) == 1 and kinds[0] in {"内容排期", "投研同步", "出图", "非代码"}:
            LOG.info("非代码工单保留在邮件 id=%s", key)
            return
        orders, repos = fields.get("Order-ID", []), fields.get("目标仓库", [])
        if len(orders) != 1:
            self.alert("Order-ID 缺失或不唯一", key)
            return
        repo = re.split(r"[\s（(]", repos[0], maxsplit=1)[0] if len(repos) == 1 else None
        if (kinds not in ([], ["代码"]) or repo not in REPOS
                or not re.fullmatch("[A-Za-z0-9][A-Za-z0-9._-]{0,127}", orders[0])):
            self.alert("代码工单字段异常", key)
            return
        order = orders[0]
        row = self.db.execute("SELECT repo,url,accepted,acked FROM orders WHERE id=?", (order,)).fetchone()
        if row:
            original, url, accepted, acked = row
            if original != repo:
                self.alert("工单仓库冲突", key)
                return
            if acked:
                return
        else:
            accepted = datetime.now(timezone.utc).isoformat(timespec="seconds")
            url = self.issue(repo, order)
            # Commit before SMTP so retries reuse the Issue even after a restart.
            with self.db:
                self.db.execute("INSERT INTO orders VALUES (?,?,?,?,0)", (order, repo, url, accepted))
        self.mail(f"[Jarvis-Feedback] Grok｜ACK {order}",
                  f"Order-ID: {order}\nIssue: {url}\n接单时间: {accepted}\n当前状态: {STATUS}")
        with self.db:
            self.db.execute("UPDATE orders SET acked=1 WHERE id=?", (order,))

    def seen(self, key):
        return self.db.execute("SELECT 1 FROM seen WHERE id=?", (key,)).fetchone() is not None

    def poll(self):
        failure = None
        try:
            for key, labels, raw in self.receive(self.seen):
                if self.seen(key):
                    continue
                try:
                    self.handle(key, labels, raw)
                    with self.db:
                        self.db.execute("INSERT INTO seen VALUES (?)", (key,))
                except Exception as exc:
                    LOG.error("message %s failed: %s", key, type(exc).__name__)
                    failure = failure_summary(exc, "邮件处理失败")
        except Exception as exc:
            LOG.error("poll failed: %s", type(exc).__name__)
            failure = failure_summary(exc, "收件箱读取失败")
        if self.channels:
            try:
                self.channels.inspect_queue(self.mail)
            except Exception as exc:
                LOG.error("queue inspection failed: %s", type(exc).__name__)
                failure = failure_summary(exc, "巡检失败")
        self.failures = self.failures + 1 if failure else 0
        if self.failures == 3:
            try:
                self.alert("轮询连续失败 3 次", self.failures, failure)
            except Exception as exc:
                LOG.error("alert failed: %s", type(exc).__name__)
                self.failures = 2  # Retry on the next failure.


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--live", action="store_true", required=True)
    parser.add_argument("--ecs", action="store_true")
    parser.add_argument("--codex", action="store_true")
    parser.add_argument("--no-codex-mention", action="store_true")
    parser.add_argument("--queue-codex", action="store_true",
                        help="Opt in to one serial Codex worker and private status snapshots")
    args = parser.parse_args()
    if args.queue_codex and not args.codex:
        parser.error("--queue-codex requires --codex")
    root = Path(os.environ.get("JARVIS_BUS_ACK_DIR", ""))
    if not root.is_absolute():
        parser.error("JARVIS_BUS_ACK_DIR must be an absolute path")
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    logging.basicConfig(filename=root / "bridge.log", level=logging.INFO,
                        format="%(asctime)s %(message)s")
    try:
        load_proxy_env_file()
    except OSError as exc:
        LOG.error("proxy env load failed: %s", exc)
        raise SystemExit("proxy env load failed (see bridge.log)") from None
    proxy_url = mail_proxy_url()
    LOG.info("poller start codex=%s ecs=%s proxy=%s", args.codex, args.ecs,
             redact_proxy_url(proxy_url) if proxy_url else "none")
    with (root / "lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        db = sqlite3.connect(root / "state.sqlite")
        channels = None
        receive = inbox
        if args.ecs or args.codex:
            if __package__:
                from .jarvis_channels import Channels
            else:
                from jarvis_channels import Channels
            channels = Channels(db, github, ecs=args.ecs, codex=args.codex,
                                mention=not args.no_codex_mention)
            def receive(seen):
                return inbox(seen, channels.prefixes)
        bridge = Bridge(db, receive, ensure_issue, smtp_send, channels)
        if args.queue_codex:
            if __package__:
                from .jarvis_spool import Spool
            else:
                from jarvis_spool import Spool
            channels.spool = Spool(db)
            worker = channels.spool.start(root, channels.codex_runner, bridge.mail)
        while True:
            if args.queue_codex and not worker.is_alive():
                raise RuntimeError("Codex worker stopped, inspect vault")
            start = time.monotonic()
            bridge.poll()
            if args.queue_codex:
                channels.spool.snapshot(root, bridge.failures)
            time.sleep(max(0, start + POLL_SECONDS - time.monotonic()))


if __name__ == "__main__":
    main()
