"""Durable, one-time submission receipts for confirmed Chat operations."""

from contextlib import closing
import hashlib
import json
import logging
import os
import sqlite3
from uuid import uuid4


LOG = logging.getLogger(__name__)
ACCOUNT_ACTIONS = frozenset({"create_dash_user", "reset_dash_user_password"})
_UNKNOWN = "The operation may have started. Check its outcome before submitting another request."
_SCHEMA = """
CREATE TABLE IF NOT EXISTS chat_submissions (
    owner TEXT NOT NULL,
    id TEXT NOT NULL,
    action TEXT NOT NULL,
    fingerprint TEXT NOT NULL,
    instance TEXT NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('submitting', 'accepted', 'rejected', 'unknown')),
    result_json TEXT,
    error TEXT,
    PRIMARY KEY (owner, id)
)
"""


def canonical_json(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)


class RejectedSubmission(ValueError):
    """An operation explicitly declined before it accepted any work."""


class ChatSubmissions:
    def __init__(self, path):
        self.path = path
        self.instance = uuid4().hex
        try:
            handle = os.open(self.path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        except FileExistsError:
            pass
        else:
            os.close(handle)
        with closing(self._connect()) as db, db:
            db.execute(_SCHEMA)

    def _connect(self):
        db = sqlite3.connect(self.path, timeout=5)
        db.row_factory = sqlite3.Row
        return db

    def _receipt(self, submission_id, row):
        if row is None:
            return {"submission_id": submission_id, "status": "not_found"}
        receipt = {"submission_id": submission_id, "action": row["action"], "status": row["status"]}
        if row["status"] == "submitting" and row["instance"] != self.instance:
            receipt.update(status="unknown", error=_UNKNOWN)
        if row["result_json"] is not None:
            receipt["result"] = json.loads(row["result_json"])
        if row["error"] is not None:
            receipt["error"] = row["error"]
        return receipt

    def get(self, owner, submission_id):
        with closing(self._connect()) as db:
            row = db.execute(
                "SELECT * FROM chat_submissions WHERE owner = ? AND id = ?", (owner, submission_id)
            ).fetchone()
        return self._receipt(submission_id, row)

    def submit(self, owner, submission_id, action, arguments, execute):
        # Account secrets are neither stored nor fingerprinted. An account
        # confirmation binds the identity and expiry; the first password wins.
        bound_arguments = {key: value for key, value in arguments.items() if
                           action not in ACCOUNT_ACTIONS or key != "password"}
        fingerprint = hashlib.sha256(canonical_json(bound_arguments).encode("utf-8")).hexdigest()
        with closing(self._connect()) as db, db:
            claimed = db.execute(
                """INSERT INTO chat_submissions (owner, id, action, fingerprint, instance, status)
                   VALUES (?, ?, ?, ?, ?, 'submitting') ON CONFLICT (owner, id) DO NOTHING""",
                (owner, submission_id, action, fingerprint, self.instance),
            ).rowcount
            if not claimed:
                row = db.execute(
                    "SELECT * FROM chat_submissions WHERE owner = ? AND id = ?", (owner, submission_id)
                ).fetchone()
                if row["action"] != action or row["fingerprint"] != fingerprint:
                    raise RejectedSubmission("This submission ID is already bound to a different confirmation.")
                return self._receipt(submission_id, row)

        result_json = error = None
        try:
            result = execute()
            if not isinstance(result, dict):
                raise TypeError("The confirmed operation did not return a structured result.")
            result_json = canonical_json(result)
            status = "accepted"
        except RejectedSubmission as exc:
            status, error = "rejected", str(exc)[:300]
        except Exception as exc:
            status, error = "unknown", _UNKNOWN
            LOG.warning("Confirmed Chat operation %s has an uncertain outcome (%s).",
                        action, type(exc).__name__)
        with closing(self._connect()) as db, db:
            db.execute(
                """UPDATE chat_submissions SET status = ?, result_json = ?, error = ?
                   WHERE owner = ? AND id = ? AND instance = ?""",
                (status, result_json, error, owner, submission_id, self.instance),
            )
        return self.get(owner, submission_id)
