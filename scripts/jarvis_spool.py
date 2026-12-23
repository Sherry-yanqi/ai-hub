"""Opt-in serial worker. The calling bridge holds the exclusive vault lock.

Only the poller reads IMAP. The worker has a separate SQLite connection.
Pending jobs contain screened text. Erase it on claim, retain metadata only.
A crash after claim is ambiguous: never retry a side effect automatically.
"""
import json
import logging
import os
import sqlite3
import threading
import time
from datetime import datetime, timezone

LOG = logging.getLogger("jarvis_bus_ack")


class Spool:
    def __init__(self, db):
        self.db = db
        db.execute("PRAGMA secure_delete=ON")
        db.execute("""CREATE TABLE IF NOT EXISTS jarvis_jobs (
            order_id TEXT PRIMARY KEY, message_id TEXT UNIQUE NOT NULL,
            task TEXT, state TEXT NOT NULL, updated INTEGER NOT NULL,
            FOREIGN KEY(order_id) REFERENCES codex_orders(order_id))""")

    def known(self, order):
        return self.db.execute("SELECT 1 FROM jarvis_jobs WHERE order_id=? AND state IN "
                               "('queued','running')", (order,)).fetchone() is not None

    def enqueue(self, order, task, message_id):
        if not message_id or not task.strip():
            raise ValueError("missing order data")
        with self.db:
            self.db.execute("INSERT INTO codex_orders(order_id) VALUES (?)", (order,))
            self.db.execute("INSERT INTO jarvis_jobs VALUES (?,?,?,'queued',?)",
                            (order, message_id, task, int(time.time())))

    def recover(self):
        # Called once, only after the launcher acquired the vault lock.
        with self.db:
            return self.db.execute("UPDATE jarvis_jobs SET state='unknown', updated=? "
                                   "WHERE state='running'", (int(time.time()),)).rowcount

    def process_one(self, runner, mail):
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            item = self.db.execute("SELECT order_id, task FROM jarvis_jobs "
                                   "WHERE state='queued' ORDER BY rowid LIMIT 1").fetchone()
            if not item:
                return False
            order, task = item
            self.db.execute("UPDATE jarvis_jobs SET task=NULL,state='running',updated=? "
                            "WHERE order_id=?", (int(time.time()), order))
        # No SQLite transaction or IMAP session held for the model call.
        try:
            result = runner(order, task, mail)
            status = result["status"]
            number = result.get("pr_number")
            if status not in ("pr_created", "no_change", "failed", "timeout", "blocked", "needs_review"):
                raise ValueError("unknown status")
            if status in ("pr_created", "needs_review") and (type(number) is not int or number <= 0):
                raise ValueError("unconfirmed draft")
        except Exception as exc:
            LOG.error("Codex outcome unknown: %s", type(exc).__name__)
            status, number = "unknown", None
        with self.db:
            self.db.execute("UPDATE jarvis_jobs SET state=?,updated=? WHERE order_id=?",
                            (status, int(time.time()), order))
            if status in ("pr_created", "needs_review", "no_change"):
                self.db.execute("UPDATE codex_orders SET number=? WHERE order_id=?", (number or 0, order))
        if status == "unknown":
            self.notify(mail, "执行结果未知，核对分支及 PR，禁止重派", order)
        return True

    @staticmethod
    def notify(mail, reason, order=None):
        try:
            mail("[Jarvis-Alert] Codex 待人工核对", (f"Order-ID: {order}\n" if order else "") + reason)
        except Exception as exc:
            LOG.error("worker alert failed: %s", type(exc).__name__)

    def start(self, root, runner, mail):
        recovered = self.recover()

        def work():
            db = sqlite3.connect(root / "state.sqlite", timeout=15)
            try:
                worker = Spool(db)
                if recovered:
                    self.notify(mail, f"重启时有 {recovered} 单状态未知，未重派")
                while True:
                    if not worker.process_one(runner, mail):
                        time.sleep(3)
            finally:
                db.close()

        thread = threading.Thread(target=work, name="jarvis-serial-worker", daemon=True)
        thread.start()
        return thread

    def snapshot(self, root, failures):
        """Local operational snapshot, no raw messages, task text or account data."""
        counts = dict(self.db.execute("SELECT state,count(*) FROM jarvis_jobs GROUP BY state"))
        data = {"schema": 1, "at": datetime.now(timezone.utc).isoformat(),
                "consecutive_poll_failures": failures, "codex": counts,
                "grok_ack_pending": self.db.execute("SELECT count(*) FROM orders WHERE acked=0").fetchone()[0],
                "legacy_unknown": self.db.execute("SELECT count(*) FROM codex_orders o WHERE number IS NULL "
                                                 "AND NOT EXISTS (SELECT 1 FROM jarvis_jobs j "
                                                 "WHERE j.order_id=o.order_id)").fetchone()[0]}
        path = root / "jarvis_status.json"
        temp = path.with_suffix(".tmp")
        with temp.open("w", encoding="utf-8") as stream:
            os.fchmod(stream.fileno(), 0o600)
            json.dump(data, stream, sort_keys=True)
            stream.flush()
            os.fsync(stream.fileno())
        temp.replace(path)
        return data
