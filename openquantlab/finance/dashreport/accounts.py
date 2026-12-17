"""Private account provisioning and revocable Dash login sessions."""

import argparse
import configparser
from contextlib import closing, contextmanager
from datetime import datetime, timezone
import getpass
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import sqlite3
import stat
import sys
import time
import unicodedata
from uuid import uuid4
import warnings

from argon2 import PasswordHasher, Type
from argon2.exceptions import InvalidHashError, VerificationError
from finance.utility.app_config import get_positive_config_int
from werkzeug.security import check_password_hash


SESSION_SECONDS = get_positive_config_int("retention", "login_session_seconds", 24 * 60 * 60)
ADMIN_USERNAME = "superadmin"
_PASSWORDS = PasswordHasher(type=Type.ID)
_SESSION_TOKEN = re.compile(r"[A-Za-z0-9_-]{43}")
_WERKZEUG_SCRYPT = re.compile(
    r"scrypt:(\d{1,8}):(\d{1,4}):(\d{1,4})\$[A-Za-z0-9]{1,128}\$[0-9a-f]{128}"
)
_SCHEMA = (
    """CREATE TABLE IF NOT EXISTS users (
        id TEXT PRIMARY KEY,
        username TEXT NOT NULL,
        username_key TEXT NOT NULL UNIQUE,
        password_hash TEXT NOT NULL,
        role TEXT NOT NULL,
        expires_at REAL,
        enabled INTEGER NOT NULL CHECK (enabled IN (0, 1)),
        CHECK (
            (role = 'admin' AND username = 'superadmin' AND username_key = 'superadmin'
                AND enabled = 1 AND expires_at IS NULL)
            OR (role = 'user' AND username_key <> 'superadmin')
        )
    )""",
    """CREATE TABLE IF NOT EXISTS sessions (
        token_hash TEXT PRIMARY KEY,
        user_id TEXT NOT NULL REFERENCES users (id),
        expires_at REAL NOT NULL,
        revoked_at REAL
    )""",
    "CREATE INDEX IF NOT EXISTS sessions_user ON sessions (user_id)",
    "CREATE TABLE IF NOT EXISTS metadata (key TEXT PRIMARY KEY, value TEXT NOT NULL)",
)


def database_path():
    override = os.getenv("OPENQUANT_DASH_AUTH_DB")
    if override:
        return Path(override).expanduser()
    if sys.platform.startswith("linux") and os.geteuid() == 0:
        return Path("/var/lib/openquantlab-dash/auth.sqlite3")
    data = os.getenv("XDG_DATA_HOME") if sys.platform != "darwin" else None
    directory = Path(data).expanduser() if data else Path.home() / ".local" / "share"
    return directory / "openquantlab-dash" / "auth.sqlite3"


def _username(value):
    if not isinstance(value, str):
        raise ValueError("Enter a username.")
    name = value.strip()
    if not 1 <= len(name) <= 128 or not name.isprintable():
        raise ValueError("Enter a username of 1 to 128 printable characters.")
    return name, unicodedata.normalize("NFC", name.casefold())


def _ordinary_username(value):
    name, key = _username(value)
    if key == ADMIN_USERNAME:
        raise ValueError("This username is reserved for the administrator.")
    return name, key


def _password_hash(password):
    if not isinstance(password, str) or not 1 <= len(password) <= 1024:
        raise ValueError("Enter a non-empty password of up to 1024 characters.")
    return _PASSWORDS.hash(password)


def _legacy_hash(digest):
    match = _WERKZEUG_SCRYPT.fullmatch(digest)
    if not match:
        return False
    cost, block, parallel = map(int, match.groups())
    return (
        cost >= 2 and cost & (cost - 1) == 0
        and block > 0 and parallel > 0
        and cost * block * parallel <= 2**20
    )


def _verify_password(digest, password):
    if _legacy_hash(digest):
        return check_password_hash(digest, password), True
    try:
        return _PASSWORDS.verify(digest, password), _PASSWORDS.check_needs_rehash(digest)
    except (InvalidHashError, VerificationError):
        return False, False


def _timestamp(value):
    if value is None:
        return None
    if not isinstance(value, datetime) or value.utcoffset() is None:
        raise ValueError("Provide an expiration date with a time zone.")
    return value.timestamp()


def _iso_utc(timestamp):
    if timestamp is None:
        return None
    return datetime.fromtimestamp(timestamp, timezone.utc).isoformat()


def _token_hash(token):
    if not isinstance(token, str) or not _SESSION_TOKEN.fullmatch(token):
        return None
    return hashlib.sha256(token.encode("ascii")).hexdigest()


def _claims(account, token, expires_at):
    return {
        "sid": token,
        "role": account["role"],
        "user_id": account["id"],
        "username": account["username"],
        "session_expires_at": expires_at,
    }


def _public_user(account):
    return {
        "id": account["id"],
        "username": account["username"],
        "expires_at": _iso_utc(account["expires_at"]),
        "enabled": bool(account["enabled"]),
    }


def _active(account, now):
    return account and account["enabled"] and (
        account["expires_at"] is None or account["expires_at"] > now
    )


def _revoke_user_sessions(conn, user_id, now):
    conn.execute(
        "UPDATE sessions SET revoked_at = ? WHERE user_id = ? AND revoked_at IS NULL",
        (now, user_id),
    )


class AccountStore:
    def __init__(self, path=None):
        self.path = (Path(path).expanduser() if path is not None else database_path()).absolute()

    def _check_directory(self):
        info = self.path.parent.lstat()
        if not stat.S_ISDIR(info.st_mode) or stat.S_IMODE(info.st_mode) != 0o700:
            raise PermissionError("The account database directory must have permissions 0700.")

    def _create_file(self):
        self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        self._check_directory()
        try:
            fd = os.open(self.path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        except FileExistsError:
            return
        with os.fdopen(fd, "wb"):
            os.fchmod(fd, 0o600)

    @contextmanager
    def _connect(self, *, setup=False):
        if setup:
            self._create_file()
        try:
            info = self.path.lstat()
        except FileNotFoundError:
            yield None
            return
        self._check_directory()
        if not stat.S_ISREG(info.st_mode) or stat.S_IMODE(info.st_mode) != 0o600:
            raise PermissionError("The account database must be a file with permissions 0600.")
        with closing(sqlite3.connect(f"{self.path.as_uri()}?mode=rw", uri=True)) as conn:
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA foreign_keys = ON")
            version = conn.execute("PRAGMA user_version").fetchone()[0]
            if version not in (0, 1):
                raise ValueError("The account database schema is not supported.")
            with conn:
                if setup:
                    conn.execute("BEGIN IMMEDIATE")
                    for statement in _SCHEMA:
                        conn.execute(statement)
                    conn.execute("PRAGMA user_version = 1")
                yield conn if setup or version == 1 else None

    def authenticate(self, username, password):
        if not isinstance(password, str) or not 1 <= len(password) <= 1024:
            return None
        try:
            _, key = _username(username)
        except ValueError:
            return None
        for _ in range(2):
            with self._connect() as conn:
                if conn is None:
                    return None
                account = conn.execute("SELECT * FROM users WHERE username_key = ?", (key,)).fetchone()
                if not _active(account, time.time()):
                    return None
                verified, needs_rehash = _verify_password(account["password_hash"], password)
                if not verified:
                    return None
                # Rehash verified legacy passwords using the current Argon2id parameters.
                upgraded = _PASSWORDS.hash(password) if needs_rehash else None

                conn.execute("BEGIN IMMEDIATE")
                current = conn.execute("SELECT * FROM users WHERE id = ?", (account["id"],)).fetchone()
                now = time.time()
                if not _active(current, now) or current["username_key"] != key:
                    return None
                if current["password_hash"] != account["password_hash"]:
                    # A concurrent login can upgrade the same hash. Verify the new value outside the write lock.
                    continue
                if upgraded is not None:
                    conn.execute("UPDATE users SET password_hash = ? WHERE id = ?", (upgraded, current["id"]))
                token = secrets.token_urlsafe(32)
                expires_at = now + SESSION_SECONDS
                if current["expires_at"] is not None:
                    expires_at = min(expires_at, current["expires_at"])
                conn.execute("DELETE FROM sessions WHERE expires_at <= ?", (now,))
                conn.execute(
                    "INSERT INTO sessions (token_hash, user_id, expires_at) VALUES (?, ?, ?)",
                    (_token_hash(token), current["id"], expires_at),
                )
                return _claims(current, token, expires_at)
        return None

    def session(self, sid):
        token_hash = _token_hash(sid)
        if token_hash is None:
            return {}
        with self._connect() as conn:
            if conn is None:
                return {}
            now = time.time()
            account = conn.execute(
                """SELECT users.id, users.username, users.role, sessions.expires_at AS session_expires_at
                   FROM sessions JOIN users ON users.id = sessions.user_id
                   WHERE sessions.token_hash = ? AND sessions.revoked_at IS NULL
                       AND sessions.expires_at > ? AND users.enabled = 1
                       AND (users.expires_at IS NULL OR users.expires_at > ?)""",
                (token_hash, now, now),
            ).fetchone()
            return _claims(account, sid, account["session_expires_at"]) if account else {}

    def revoke_session(self, sid):
        token_hash = _token_hash(sid)
        if token_hash is None:
            return
        with self._connect() as conn:
            if conn is not None:
                conn.execute(
                    "UPDATE sessions SET revoked_at = ? WHERE token_hash = ? AND revoked_at IS NULL",
                    (time.time(), token_hash),
                )

    def list_users(self):
        with self._connect() as conn:
            if conn is None:
                return []
            return [_public_user(account) for account in conn.execute(
                "SELECT id, username, expires_at, enabled FROM users WHERE role = 'user' ORDER BY username_key"
            )]

    def create_user(self, username, password, expires_at):
        name, key = _ordinary_username(username)
        expiry = _timestamp(expires_at)
        digest = _password_hash(password)
        with self._connect() as conn:
            if conn is None:
                raise ValueError("The account database has not been initialized.")
            try:
                cursor = conn.execute(
                    """INSERT INTO users (id, username, username_key, password_hash, role, expires_at, enabled)
                       VALUES (?, ?, ?, ?, 'user', ?, 1) RETURNING id, username, expires_at, enabled""",
                    (uuid4().hex, name, key, digest, expiry),
                )
                return _public_user(cursor.fetchone())
            except sqlite3.IntegrityError:
                raise ValueError("That username is already in use.") from None

    def update_user(self, user_id, *, username, expires_at, enabled, password=None):
        name, key = _ordinary_username(username)
        expiry = _timestamp(expires_at)
        if type(enabled) is not bool:
            raise ValueError("Select whether this account is enabled.")
        digest = _password_hash(password) if password is not None else None
        with self._connect() as conn:
            if conn is None:
                raise LookupError("User account not found.")
            conn.execute("BEGIN IMMEDIATE")
            try:
                cursor = conn.execute(
                    """UPDATE users SET username = ?, username_key = ?, expires_at = ?, enabled = ?,
                           password_hash = COALESCE(?, password_hash)
                       WHERE id = ? AND role = 'user' RETURNING id, username, expires_at, enabled""",
                    (name, key, expiry, enabled, digest, user_id),
                )
                account = cursor.fetchone()
            except sqlite3.IntegrityError:
                raise ValueError("That username is already in use.") from None
            if account is None:
                raise LookupError("User account not found.")
            now = time.time()
            if digest is not None or not _active(account, now):
                _revoke_user_sessions(conn, user_id, now)
            elif expiry is not None:
                # Keep the original cutoff on sessions if this account is renewed later.
                conn.execute(
                    "UPDATE sessions SET expires_at = MIN(expires_at, ?) WHERE user_id = ? AND revoked_at IS NULL",
                    (expiry, user_id),
                )
            return _public_user(account)

    def reset_user_password(self, username, password):
        _, key = _ordinary_username(username)
        digest = _password_hash(password)
        with self._connect() as conn:
            if conn is None:
                raise LookupError("User account not found.")
            conn.execute("BEGIN IMMEDIATE")
            account = conn.execute(
                """UPDATE users SET password_hash = ? WHERE username_key = ? AND role = 'user'
                   RETURNING id, username, expires_at, enabled""",
                (digest, key),
            ).fetchone()
            if account is None:
                raise LookupError("User account not found.")
            _revoke_user_sessions(conn, account["id"], time.time())
            return _public_user(account)

    def delete_user(self, user_id):
        with self._connect() as conn:
            if conn is None:
                raise LookupError("User account not found.")
            conn.execute("BEGIN IMMEDIATE")
            conn.execute(
                """DELETE FROM sessions WHERE user_id IN (
                       SELECT id FROM users WHERE id = ? AND role = 'user'
                   )""",
                (user_id,),
            )
            if not conn.execute("DELETE FROM users WHERE id = ? AND role = 'user'", (user_id,)).rowcount:
                raise LookupError("User account not found.")

    def init_admin(self, password):
        digest = _password_hash(password)
        with self._connect(setup=True) as conn:
            try:
                conn.execute(
                    """INSERT INTO users (id, username, username_key, password_hash, role, enabled)
                       VALUES (?, ?, ?, ?, 'admin', 1)""",
                    (uuid4().hex, ADMIN_USERNAME, ADMIN_USERNAME, digest),
                )
            except sqlite3.IntegrityError:
                raise ValueError("The administrator is already configured.") from None

    def reset_admin_password(self, password):
        digest = _password_hash(password)
        with self._connect() as conn:
            if conn is None:
                raise LookupError("The administrator has not been initialized.")
            conn.execute("BEGIN IMMEDIATE")
            cursor = conn.execute(
                "UPDATE users SET password_hash = ? WHERE role = 'admin' RETURNING id", (digest,),
            )
            admin = cursor.fetchone()
            if admin is None:
                raise LookupError("The administrator has not been initialized.")
            _revoke_user_sessions(conn, admin["id"], time.time())

    def migrate_ini(self, path):
        accounts = _read_legacy_accounts(Path(path).expanduser())
        fingerprint = hashlib.sha256(
            json.dumps(accounts, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        ).hexdigest()
        with self._connect(setup=True) as conn:
            migrated = conn.execute("SELECT value FROM metadata WHERE key = 'legacy_ini'").fetchone()
            if migrated:
                if migrated["value"] != fingerprint:
                    raise ValueError("A different legacy account set has already been migrated.")
                return 0
            if conn.execute("SELECT 1 FROM users LIMIT 1").fetchone():
                raise ValueError("The account database already contains configured accounts.")
            conn.executemany(
                """INSERT INTO users (id, username, username_key, password_hash, role, enabled)
                   VALUES (?, ?, ?, ?, ?, 1)""",
                [(uuid4().hex, *account) for account in accounts],
            )
            conn.execute("INSERT INTO metadata (key, value) VALUES ('legacy_ini', ?)", (fingerprint,))
            return len(accounts)


def _read_legacy_accounts(path):
    config = configparser.ConfigParser(interpolation=None)
    config.optionxform = str
    try:
        with path.open(encoding="utf-8") as file:
            config.read_file(file)
    except (OSError, UnicodeError, configparser.Error):
        raise ValueError("Could not read the legacy account file.") from None
    if config.defaults() or not config.has_section("superadmin"):
        raise ValueError("The legacy account file must contain a superadmin section.")
    admins = list(config["superadmin"].items())
    if len(admins) != 1 or admins[0][0] != ADMIN_USERNAME:
        raise ValueError("The legacy file must have exactly one administrator named superadmin.")
    accounts = [(ADMIN_USERNAME, ADMIN_USERNAME, admins[0][1], "admin")]
    names = {ADMIN_USERNAME}
    if config.has_section("credentials"):
        for raw_name, digest in config["credentials"].items():
            name, key = _ordinary_username(raw_name)
            if key in names:
                raise ValueError("The legacy file contains duplicate usernames.")
            names.add(key)
            accounts.append((name, key, digest, "user"))
    if any(not _legacy_hash(digest) for _, _, digest, _ in accounts):
        raise ValueError("The legacy file contains an unsupported or malformed password hash.")
    return sorted(accounts, key=lambda account: account[1])


def _ask_password():
    with warnings.catch_warnings():
        warnings.simplefilter("error", getpass.GetPassWarning)
        try:
            password = getpass.getpass("New password: ")
            confirmation = getpass.getpass("Repeat password: ")
        except (EOFError, getpass.GetPassWarning):
            raise ValueError("Enter the password in an interactive terminal.") from None
    if password != confirmation:
        raise ValueError("The passwords do not match.")
    return password


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("init-admin", help="Create the superadmin account")
    migrate = commands.add_parser("migrate-ini", help="Import the existing Dash accounts")
    migrate.add_argument("path")
    commands.add_parser("reset-admin-password", help="Reset the superadmin password and revoke its sessions")
    args = parser.parse_args()
    store = AccountStore()
    try:
        if args.command == "migrate-ini":
            print(f"Migrated {store.migrate_ini(args.path)} accounts.")
        elif args.command == "init-admin":
            store.init_admin(_ask_password())
            print("Administrator initialized.")
        else:
            store.reset_admin_password(_ask_password())
            print("Administrator password reset.")
    except (ValueError, LookupError, PermissionError) as error:
        parser.exit(1, f"{error}\n")
    except (OSError, sqlite3.Error):
        parser.exit(1, "Could not access the account database.\n")


if __name__ == "__main__":
    main()
