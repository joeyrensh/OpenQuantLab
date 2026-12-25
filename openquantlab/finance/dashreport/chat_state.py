"""Durable Chat submission receipts, tab context, and session-scoped job references."""

from contextlib import closing, contextmanager
from dataclasses import dataclass
import json
import logging
import os
from pathlib import Path
import stat
from time import time

from finance.dashreport.accounts import database_path
from finance.utility.app_config import get_positive_config_int
from finance.utility.db import open_database


LOG = logging.getLogger(__name__)
CONVERSATION_SCHEMA_VERSION = 1
SQLITE_TIMEOUT_SECONDS = 3
CLEANUP_BATCH_SIZE = 64
# A worker killed by an OOM or a restart must not strand an account slot forever.
TASK_QUOTA_TTL_SECONDS = 30 * 60


@dataclass(frozen=True)
class Submission:
    id: str
    action: str
    theme: str
    analysis_kind: str
    status: str
    response: dict | None
    created_at: float = 0.0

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
    # Wall-clock creation time, exposed so the chat replays task cards in their real
    # position relative to the surrounding question and answer.
    created_at: float = 0.0


@dataclass(frozen=True)
class ArtifactRecord:
    id: str
    owner: str
    kind: str
    payload: dict
    observed_at: float
    expires_at: float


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
            conn.execute("CREATE INDEX IF NOT EXISTS submissions_expiry ON submissions (expires_at)")
            conn.execute("""
                CREATE TABLE IF NOT EXISTS conversations (
                    owner TEXT NOT NULL,
                    conversation_id TEXT NOT NULL,
                    payload TEXT NOT NULL,
                    expires_at REAL NOT NULL,
                    PRIMARY KEY (owner, conversation_id)
                )
            """)
            conn.execute("CREATE INDEX IF NOT EXISTS conversations_expiry ON conversations (expires_at)")
            conn.execute("""
                CREATE TABLE IF NOT EXISTS artifacts (
                    owner TEXT NOT NULL,
                    artifact_id TEXT NOT NULL,
                    kind TEXT NOT NULL,
                    payload TEXT NOT NULL,
                    observed_at REAL NOT NULL,
                    expires_at REAL NOT NULL,
                    PRIMARY KEY (owner, artifact_id)
                )
            """)
            conn.execute("CREATE INDEX IF NOT EXISTS artifacts_owner_kind ON artifacts (owner, kind, observed_at DESC)")
            conn.execute("CREATE INDEX IF NOT EXISTS artifacts_expiry ON artifacts (expires_at)")
            conn.execute("""
                CREATE TABLE IF NOT EXISTS task_quota (
                    account TEXT NOT NULL,
                    task_id TEXT NOT NULL,
                    kind TEXT NOT NULL,
                    started_at REAL NOT NULL,
                    expires_at REAL NOT NULL,
                    PRIMARY KEY (account, task_id)
                )
            """)
            conn.execute("CREATE INDEX IF NOT EXISTS task_quota_expiry ON task_quota (expires_at)")

    @contextmanager
    def _connect(self):
        # This database holds expiring chat state plus the account task quota,
        # so it takes the shared WAL policy without synchronous=FULL.
        with closing(open_database(self.path, timeout=SQLITE_TIMEOUT_SECONDS, durable=False)) as conn, conn:
            yield conn

    @staticmethod
    def _trim_conversations(conn, limit):
        while True:
            deleted = conn.execute(
                """DELETE FROM conversations WHERE rowid IN (
                       SELECT rowid FROM conversations
                       ORDER BY expires_at DESC, rowid DESC
                       LIMIT ? OFFSET ?
                   )""",
                (CLEANUP_BATCH_SIZE, limit),
            ).rowcount
            if deleted < CLEANUP_BATCH_SIZE:
                break

    @staticmethod
    def _trim_artifacts(conn, owner, limit):
        while True:
            deleted = conn.execute(
                """DELETE FROM artifacts WHERE rowid IN (
                       SELECT rowid FROM artifacts WHERE owner = ?
                       ORDER BY observed_at DESC, rowid DESC
                       LIMIT ? OFFSET ?
                   )""",
                (owner, CLEANUP_BATCH_SIZE, limit),
            ).rowcount
            if deleted < CLEANUP_BATCH_SIZE:
                break

    @staticmethod
    def _submission(row):
        if row is None:
            return None
        return Submission(row["id"], row["action"], row["theme"], row["analysis_kind"],
                          row["status"], json.loads(row["response"]) if row["response"] else None,
                          row["created_at"])

    def start(self, owner, id, action, theme, analysis_kind=""):
        now = time()
        with self._connect() as conn:
            conn.execute(
                "DELETE FROM submissions WHERE rowid IN "
                "(SELECT rowid FROM submissions WHERE expires_at <= ? LIMIT ?)",
                (now, CLEANUP_BATCH_SIZE),
            )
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
        return TrackedJob(row["job_id"], row["job_kind"], row["theme"], row["analysis_kind"],
                          row["created_at"]) if row else None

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
            conn.execute(
                "DELETE FROM conversations WHERE rowid IN "
                "(SELECT rowid FROM conversations WHERE expires_at <= ? LIMIT ?)",
                (now, CLEANUP_BATCH_SIZE),
            )
            row = conn.execute(
                """SELECT payload FROM conversations
                   WHERE owner = ? AND conversation_id = ? AND expires_at > ?""",
                (owner, conversation_id, now),
            ).fetchone()
        if row is None:
            return None
        try:
            stored = json.loads(row["payload"])
            if not isinstance(stored, dict):
                raise ValueError("Conversation payload must be an object.")
            if "schema_version" not in stored or "data" not in stored:
                return stored
            version = stored.get("schema_version")
            data = stored.get("data")
            if version != CONVERSATION_SCHEMA_VERSION or not isinstance(data, dict):
                raise ValueError(f"Unsupported conversation schema version: {version!r}")
            return data
        except (json.JSONDecodeError, TypeError, ValueError) as exc:
            LOG.warning("Discarding invalid conversation state: %s", type(exc).__name__)
            return None

    def save_conversation(self, owner, conversation_id, payload, *, ttl, limit=256):
        limit = max(1, min(int(limit), 256))
        expires_at = time() + ttl
        conversation_id = conversation_id or ""
        with self._connect() as conn:
            conn.execute(
                "DELETE FROM conversations WHERE rowid IN "
                "(SELECT rowid FROM conversations WHERE expires_at <= ? LIMIT ?)",
                (time(), CLEANUP_BATCH_SIZE),
            )
            conn.execute(
                """INSERT INTO conversations (owner, conversation_id, payload, expires_at)
                   VALUES (?, ?, ?, ?)
                   ON CONFLICT (owner, conversation_id) DO UPDATE SET
                   payload = excluded.payload, expires_at = excluded.expires_at""",
                (owner, conversation_id, json.dumps({
                    "schema_version": CONVERSATION_SCHEMA_VERSION,
                    "data": payload,
                }, ensure_ascii=False), expires_at),
            )
            self._trim_conversations(conn, limit)

    def save_artifact(self, owner, artifact_id, kind, payload, *, observed_at, ttl, limit=256):
        limit = max(1, min(int(limit), 256))
        now = time()
        expires_at = now + ttl
        with self._connect() as conn:
            conn.execute(
                "DELETE FROM artifacts WHERE rowid IN "
                "(SELECT rowid FROM artifacts WHERE expires_at <= ? LIMIT ?)",
                (now, CLEANUP_BATCH_SIZE),
            )
            conn.execute(
                """INSERT INTO artifacts (owner, artifact_id, kind, payload, observed_at, expires_at)
                   VALUES (?, ?, ?, ?, ?, ?)
                   ON CONFLICT (owner, artifact_id) DO UPDATE SET
                   kind = excluded.kind, payload = excluded.payload,
                   observed_at = excluded.observed_at, expires_at = excluded.expires_at""",
                (owner, artifact_id, kind, json.dumps(payload, ensure_ascii=False), observed_at, expires_at),
            )
            self._trim_artifacts(conn, owner, limit)

    @staticmethod
    def _artifact(row):
        if row is None:
            return None
        return ArtifactRecord(
            row["artifact_id"], row["owner"], row["kind"], json.loads(row["payload"]),
            row["observed_at"], row["expires_at"],
        )

    def load_artifact(self, owner, artifact_id):
        with self._connect() as conn:
            return self._artifact(conn.execute(
                "SELECT * FROM artifacts WHERE owner = ? AND artifact_id = ? AND expires_at > ?",
                (owner, artifact_id, time()),
            ).fetchone())

    def list_artifacts(self, owner, *, kinds=None, limit=32):
        limit = max(1, min(int(limit), 256))
        with self._connect() as conn:
            if kinds:
                placeholders = ",".join("?" for _ in kinds)
                rows = conn.execute(
                    f"""SELECT * FROM artifacts WHERE owner = ? AND expires_at > ?
                        AND kind IN ({placeholders}) ORDER BY observed_at DESC LIMIT ?""",
                    (owner, time(), *kinds, limit),
                ).fetchall()
            else:
                rows = conn.execute(
                    """SELECT * FROM artifacts WHERE owner = ? AND expires_at > ?
                       ORDER BY observed_at DESC LIMIT ?""",
                    (owner, time(), limit),
                ).fetchall()
        return [self._artifact(row) for row in rows]

    def delete_artifact(self, owner, artifact_id):
        with self._connect() as conn:
            return conn.execute(
                "DELETE FROM artifacts WHERE owner = ? AND artifact_id = ?", (owner, artifact_id),
            ).rowcount > 0

    def active_task_count(self, account):
        with self._connect() as conn:
            return conn.execute(
                "SELECT count(*) FROM task_quota WHERE account = ? AND expires_at > ?",
                (account, time()),
            ).fetchone()[0]

    def list_active_tasks(self, account):
        with self._connect() as conn:
            return [
                {"task_id": row["task_id"], "kind": row["kind"]}
                for row in conn.execute(
                    """SELECT task_id, kind FROM task_quota
                       WHERE account = ? AND expires_at > ? ORDER BY started_at, task_id""",
                    (account, time()),
                )
            ]

    def reserve_task(self, account, task_id, kind, *, limit, ttl=TASK_QUOTA_TTL_SECONDS):
        """Claim one account-wide task slot, or report the slots already held.

        The Dash app and the MCP service reserve from these rows, so the per-account
        ceiling written in ``llm_config.yaml`` holds across both entry points, both
        processes and every browser or tab the account uses. Counting and inserting
        share one IMMEDIATE transaction, which is what stops two simultaneous
        submissions from each reading the same free slot. Re-submitting a task that
        already holds a slot reuses it instead of consuming a second one, and the
        expiry covers a worker killed before it could release.
        """
        now = time()
        with self._connect() as conn, conn:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute(
                "DELETE FROM task_quota WHERE rowid IN "
                "(SELECT rowid FROM task_quota WHERE expires_at <= ? LIMIT ?)",
                (now, CLEANUP_BATCH_SIZE),
            )
            rows = conn.execute(
                """SELECT task_id, kind FROM task_quota
                   WHERE account = ? AND expires_at > ? ORDER BY started_at, task_id""",
                (account, now),
            ).fetchall()
            if any(row["task_id"] == task_id for row in rows):
                return {"reserved": True, "active": len(rows), "limit": limit, "task_id": task_id}
            if len(rows) >= limit:
                return {
                    "reserved": False, "active": len(rows), "limit": limit,
                    "tasks": [{"task_id": row["task_id"], "kind": row["kind"]} for row in rows],
                }
            conn.execute(
                "INSERT INTO task_quota (account, task_id, kind, started_at, expires_at) VALUES (?, ?, ?, ?, ?)",
                (account, task_id, kind, now, now + ttl),
            )
            return {"reserved": True, "active": len(rows) + 1, "limit": limit, "task_id": task_id}

    def release_task(self, task_id):
        with self._connect() as conn, conn:
            return conn.execute("DELETE FROM task_quota WHERE task_id = ?", (task_id,)).rowcount > 0
