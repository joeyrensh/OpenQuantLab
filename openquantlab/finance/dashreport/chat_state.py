"""Durable Chat submission receipts, tab context, and session-scoped job references."""

from contextlib import closing, contextmanager
from dataclasses import dataclass
import json
import os
from pathlib import Path
import sqlite3
import stat
from time import time

from finance.dashreport.accounts import database_path
from finance.utility.app_config import get_positive_config_int


@dataclass(frozen=True)
class Submission:
    id: str
    action: str
    theme: str
    analysis_kind: str
    status: str
    response: dict | None

    def public(self):
        if self.response is not None:
            return self.response
        return {"submission_id": self.id, "status": self.status}


@dataclass(frozen=True)
class TrackedJob:
    id: str
    kind: str
    theme: str
    analysis_kind: str


class ChatState:
    retention_seconds = get_positive_config_int("retention", "submission_record_seconds", 86400)

    def __init__(self):
        self.path = Path(str(database_path().absolute()) + ".chat.sqlite3")
        self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        directory = self.path.parent.lstat()
        if not stat.S_ISDIR(directory.st_mode) or stat.S_IMODE(directory.st_mode) != 0o700:
            raise PermissionError("The Chat state directory must have permissions 0700.")
        try:
            fd = os.open(self.path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        except FileExistsError:
            pass
        else:
            os.close(fd)
        info = self.path.lstat()
        if not stat.S_ISREG(info.st_mode) or stat.S_IMODE(info.st_mode) != 0o600:
            raise PermissionError("The Chat state database must be a file with permissions 0600.")
        with self._connect() as conn:
            conn.execute("""
                CREATE TABLE IF NOT EXISTS submissions (
                    id TEXT PRIMARY KEY,
                    owner TEXT NOT NULL,
                    action TEXT NOT NULL,
                    theme TEXT NOT NULL,
                    analysis_kind TEXT NOT NULL,
                    status TEXT NOT NULL,
                    response TEXT,
                    job_id TEXT UNIQUE,
                    job_kind TEXT,
                    created_at REAL NOT NULL,
                    expires_at REAL NOT NULL
                )
            """)
            conn.execute("CREATE INDEX IF NOT EXISTS submissions_owner ON submissions (owner, created_at)")
            conn.execute("""
                CREATE TABLE IF NOT EXISTS conversations (
                    owner TEXT NOT NULL,
                    conversation_id TEXT NOT NULL,
                    payload TEXT NOT NULL,
                    expires_at REAL NOT NULL,
                    PRIMARY KEY (owner, conversation_id)
                )
            """)

    @contextmanager
    def _connect(self):
        with closing(sqlite3.connect(self.path, timeout=3)) as conn, conn:
            conn.row_factory = sqlite3.Row
            yield conn

    @staticmethod
    def _submission(row):
        if row is None:
            return None
        return Submission(row["id"], row["action"], row["theme"], row["analysis_kind"],
                          row["status"], json.loads(row["response"]) if row["response"] else None)

    def start(self, owner, id, action, theme, analysis_kind=""):
        now = time()
        with self._connect() as conn:
            conn.execute("DELETE FROM submissions WHERE expires_at <= ?", (now,))
            created = conn.execute(
                """INSERT INTO submissions
                   (id, owner, action, theme, analysis_kind, status, created_at, expires_at)
                   VALUES (?, ?, ?, ?, ?, 'submitting', ?, ?) ON CONFLICT (id) DO NOTHING""",
                (id, owner, action, theme, analysis_kind, now, now + self.retention_seconds),
            ).rowcount
        return bool(created)

    def get(self, owner, id):
        with self._connect() as conn:
            return self._submission(conn.execute(
                "SELECT * FROM submissions WHERE owner = ? AND id = ? AND expires_at > ?",
                (owner, id, time()),
            ).fetchone())

    def finish(self, owner, id, response, *, job_id=None, job_kind=None):
        """Store the receipt and ownership in the same transaction."""
        with self._connect() as conn:
            conn.execute(
                """UPDATE submissions SET status = ?, response = ?, job_id = ?, job_kind = ?
                   WHERE owner = ? AND id = ? AND status IN ('submitting','unknown')""",
                (response["status"], json.dumps(response, ensure_ascii=False), job_id, job_kind, owner, id),
            )
            return self._submission(conn.execute(
                "SELECT * FROM submissions WHERE owner = ? AND id = ?", (owner, id),
            ).fetchone())

    def unresolved(self, owner, limit=8):
        with self._connect() as conn:
            rows = conn.execute(
                """SELECT * FROM submissions WHERE owner = ? AND expires_at > ?
                   AND status IN ('submitting','unknown') ORDER BY created_at DESC LIMIT ?""",
                (owner, time(), limit),
            ).fetchall()
        return [self._submission(row) for row in rows]

    @staticmethod
    def _job(row):
        return TrackedJob(row["job_id"], row["job_kind"], row["theme"], row["analysis_kind"]) if row else None

    def job(self, owner, job_id):
        with self._connect() as conn:
            return self._job(conn.execute(
                "SELECT * FROM submissions WHERE owner = ? AND job_id = ? AND expires_at > ?",
                (owner, job_id, time()),
            ).fetchone())

    def jobs(self, owner, *, allow_admin=False, limit=8):
        with self._connect() as conn:
            rows = conn.execute(
                """SELECT * FROM submissions WHERE owner = ? AND expires_at > ?
                   AND job_id IS NOT NULL AND (? OR job_kind = 'backtest')
                   ORDER BY created_at DESC LIMIT ?""",
                (owner, time(), allow_admin, limit),
            ).fetchall()
        return [self._job(row) for row in rows]

    def load_conversation(self, owner, conversation_id):
        now = time()
        conversation_id = conversation_id or ""
        with self._connect() as conn:
            conn.execute("DELETE FROM conversations WHERE expires_at <= ?", (now,))
            row = conn.execute(
                """SELECT payload FROM conversations
                   WHERE owner = ? AND conversation_id = ? AND expires_at > ?""",
                (owner, conversation_id, now),
            ).fetchone()
        return json.loads(row["payload"]) if row else None

    def save_conversation(self, owner, conversation_id, payload, *, ttl, limit=256):
        expires_at = time() + ttl
        conversation_id = conversation_id or ""
        with self._connect() as conn:
            conn.execute(
                """INSERT INTO conversations (owner, conversation_id, payload, expires_at)
                   VALUES (?, ?, ?, ?)
                   ON CONFLICT (owner, conversation_id) DO UPDATE SET
                   payload = excluded.payload, expires_at = excluded.expires_at""",
                (owner, conversation_id, json.dumps(payload, ensure_ascii=False), expires_at),
            )
            conn.execute(
                """DELETE FROM conversations WHERE rowid IN (
                       SELECT rowid FROM conversations ORDER BY expires_at DESC, rowid DESC LIMIT -1 OFFSET ?
                   )""",
                (limit,),
            )
