"""Requires Python 3.9+ on Unix. Run once per scheduler tick. Set READER_WORKFLOW and VAULT_DIR or pass CLI options."""
import argparse
import fcntl
import imaplib
import json
import math
import os
import re
import ssl
import time
from contextlib import ExitStack
from email import policy
from email.parser import BytesHeaderParser
from pathlib import Path
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener

if __package__:
    from . import jarvis_bus_ack as bus
    from .reader_batch_preflight import SUBJECT
else:
    import jarvis_bus_ack as bus
    from reader_batch_preflight import SUBJECT

API = "https://api.github.com/repos/Sherry-yanqi/jarvis-reader/actions/workflows/"


FETCH = "(X-GM-MSGID X-GM-LABELS BODY.PEEK[HEADER.FIELDS (SUBJECT FROM)])"


def unread_ids():
    found = set()
    proxy = bus.mail_proxy_url()
    options = dict(timeout=15, ssl_context=ssl.create_default_context())
    password = os.environ["GMAIL_APP_PASSWORD"]
    if not password:
        raise ValueError
    host = "imap.gmail.com"
    client = (bus.ProxyIMAP4_SSL(host, proxy, **options) if proxy
              else imaplib.IMAP4_SSL(host, **options))
    with client:
        bus.checked(client.login(os.getenv("GMAIL_USER") or bus.OWNER, password))
        bus.checked(client.select("INBOX", readonly=True))
        matches = bus.checked(client.uid("SEARCH", None, "UNSEEN", "SUBJECT", f'"{SUBJECT}"'))
        for uid in reversed(matches[0].split()):
            rows = bus.checked(client.uid("FETCH", uid, FETCH))
            for row in rows:
                if isinstance(row, tuple):
                    headers = BytesHeaderParser(policy=policy.default).parsebytes(row[1])
                    msgid = re.search(rb"X-GM-MSGID (\d+)", row[0])
                    sender = headers["From"]
                    if (headers.get_all("Subject") == [SUBJECT] and msgid
                            and rb"\Sent" in bus.gmail_labels(row[0])
                            and len(headers.get_all("From", [])) == 1 and not sender.defects
                            and len(sender.addresses) == 1
                            and sender.addresses[0].addr_spec.lower() == bus.OWNER):
                        found.add(msgid[1].decode())
    return found


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args):
        raise ValueError


def dispatch(workflow):
    token = os.getenv("GITHUB_TOKEN") or os.environ["GH_TOKEN"]
    if not token:
        raise ValueError
    request = Request(API + workflow + "/dispatches", json.dumps({"ref": "main"}).encode(),
                      {"Authorization": "Bearer " + token, "Content-Type": "application/json"})
    proxy = bus.mail_proxy_url()
    opener = build_opener(NoRedirect(), ProxyHandler({"https": proxy} if proxy else {}))
    with opener.open(request, timeout=15) as response:
        if response.status not in (200, 204):
            raise RuntimeError


def run(args):
    state = args.state_file or Path(os.environ["VAULT_DIR"]) / "reader_publish_trigger.json"
    # Keep a stable lock across the cooldown check, dispatch and atomic replacement.
    lock_path = state.with_name(state.name + ".lock")
    with ExitStack() as stack:
        if not args.dry_run:
            lock = stack.enter_context(lock_path.open("a"))
            fcntl.flock(lock, fcntl.LOCK_EX)
        ids = unread_ids()
        if not ids:
            return "无匹配未读邮件"
        if state.exists():
            saved = json.loads(state.read_text())
            last = saved["last_trigger"]
            previous = saved.get("ids", [])
            if not isinstance(previous, list) or not all(isinstance(v, str) and v.isdigit() for v in previous):
                raise ValueError
            if saved.get("pending"):
                raise RuntimeError("dispatch outcome unknown, reconcile first")
            if ids.issubset(previous):
                return "已请求发布，仍待消费，请核查 Actions"
            if type(last) not in (float, int) or not math.isfinite(last) or last < 0:
                raise ValueError
            if time.time() - last <= args.cooldown:
                return "冷却中"
        if args.dry_run:
            return "DRY-RUN 将触发"
        if not (os.getenv("GITHUB_TOKEN") or os.getenv("GH_TOKEN")):
            raise ValueError
        # Record intent before POST. On ambiguous transport failure stop until
        # an operator reconciles Actions instead of retrying the side effect.
        def record(pending):
            temp = state.with_suffix(state.suffix + ".tmp")
            temp.write_text(json.dumps({"last_trigger": time.time(), "ids": sorted(ids),
                                        "pending": pending}))
            temp.replace(state)
        record(True)
        dispatch(args.workflow)
        record(False)
        return "已请求发布，待 Actions 核验"


def main(argv=None):
    parser = argparse.ArgumentParser(allow_abbrev=False)
    parser.add_argument("--workflow", default=os.getenv("READER_WORKFLOW"))
    parser.add_argument("--state-file", type=Path)
    parser.add_argument("--cooldown", type=int, default=600)
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args(argv)
    if args.cooldown < 0 or not re.fullmatch(r"[\w.-]+\.ya?ml", args.workflow or ""):
        parser.error("请指定 workflow 文件名和非负冷却秒数")
    try:
        print(run(args))
    except Exception as exc:
        # Provider errors can contain credentials or message data.
        print("FAIL Reader 发布检查", type(exc).__name__)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
