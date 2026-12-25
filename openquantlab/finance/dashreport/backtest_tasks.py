"""Run isolated backtests in on-demand Python processes."""

import hashlib
import json
import logging
import os
import pickle
import re
import shutil
import sqlite3
import stat
import subprocess
import sys
from contextlib import closing, nullcontext
from functools import partial
from pathlib import Path
from tempfile import gettempdir
from threading import Thread
from time import time
from uuid import uuid4

import psutil

from finance import FINANCE_ROOT
from finance.dashreport.chat_state import ChatState
from finance.utility.app_config import get_task_limits
from finance.utility.db import open_database
from finance.utility.fileinfo import FileInfo


LOG = logging.getLogger(__name__)
_RESULT_TTL = 24 * 60 * 60
_TASK_ID = re.compile(r"[0-9a-f]{32}")
_NAMESPACE = hashlib.sha256(str(FINANCE_ROOT.resolve()).encode()).hexdigest()[:16]
_UID = os.getuid() if hasattr(os, "getuid") else "local"
_TASK_DIR = Path(gettempdir()) / f"openquantlab-backtest-v1-{_UID}-{_NAMESPACE}"
_DB = _TASK_DIR / "tasks.sqlite3"


def read_backtest_snapshot(stocks, trade_date, market):
    import pandas as pd

    columns = ["symbol", "name", "total_value", "pe", "close"]
    day = str(trade_date).replace("-", "")
    if market not in ("cn", "us") or not re.fullmatch(r"[0-9]{8}", day):
        return pd.DataFrame(columns=columns)
    try:
        snapshot = pd.read_csv(FileInfo(day, market).get_file_path_latest, usecols=columns, dtype=str)
    except FileNotFoundError:
        return pd.DataFrame(columns=columns)
    snapshot = snapshot[snapshot["symbol"].isin(stocks)].copy()
    snapshot["total_value"] = (pd.to_numeric(snapshot["total_value"], errors="coerce") / 100000000).round(2)
    snapshot["pe"] = pd.to_numeric(snapshot["pe"], errors="coerce").round(2)
    return snapshot


def snapshot_valuations(snapshot):
    fields = snapshot[["symbol", "total_value", "pe"]].drop_duplicates("symbol")
    return fields.set_index("symbol").fillna("-").to_dict("index")


def backtest_valuations(result):
    valuations = result.get("stock_valuations")
    if valuations is not None:
        return valuations
    # Results saved before valuations were embedded still use their own cutoff date.
    return snapshot_valuations(read_backtest_snapshot(
        result.get("s", []), result.get("date"), result.get("market", "cn"),
    ))


def _connect():
    return open_database(_DB, timeout=5)


def _prepare_storage():
    _TASK_DIR.mkdir(mode=0o700, exist_ok=True)
    info = _TASK_DIR.lstat()
    if not stat.S_ISDIR(info.st_mode) or (
        os.name == "posix" and (info.st_uid != _UID or info.st_mode & 0o077)
    ):
        raise RuntimeError("Backtest state directory must be private to the service user")


def _process_is_running(task):
    try:
        process = psutil.Process(task["pid"])
        return (
            process.create_time() == task["process_started"]
            and process.status() != psutil.STATUS_ZOMBIE
        )
    except psutil.NoSuchProcess:
        return False
    except psutil.AccessDenied:
        return True


def _record_lost_worker(db, task_id):
    db.execute(
        """
        UPDATE tasks SET status='failed', error=?, finished_at=?, request=NULL
        WHERE id=? AND status='running'
        """,
        ("The backtest worker exited before saving a result.", time(), task_id),
    )


def _ensure_tasks_table(db):
    db.execute(
        """
        CREATE TABLE IF NOT EXISTS tasks (
            id TEXT PRIMARY KEY,
            status TEXT NOT NULL,
            pid INTEGER NOT NULL,
            process_started REAL NOT NULL,
            request TEXT,
            error TEXT,
            finished_at REAL,
            account TEXT
        )
        """
    )
    # Databases created before runs became account-owned gain the column in place,
    # and a worker from the previous release simply leaves it NULL.
    if "account" not in {row["name"] for row in db.execute("PRAGMA table_info(tasks)")}:
        db.execute("ALTER TABLE tasks ADD COLUMN account TEXT")


def _active_tasks(db):
    active = []
    for task in db.execute("SELECT * FROM tasks WHERE status='running'").fetchall():
        if _process_is_running(task):
            active.append(task)
        else:
            _record_lost_worker(db, task["id"])
    return active


def any_backtest_running():
    """Check every reservation, including when a different worker has exited."""
    if not _DB.is_file():
        return False
    _prepare_storage()
    with closing(_connect()) as db, db:
        db.execute("BEGIN IMMEDIATE")
        _ensure_tasks_table(db)
        return bool(_active_tasks(db))


def backtest_log_dir(task_id):
    """Resolve a run's artifact directory from its ID, never a client-supplied path."""
    if not isinstance(task_id, str) or not _TASK_ID.fullmatch(task_id):
        raise ValueError("A valid backtest task ID is required.")
    return _TASK_DIR / task_id


def _request_tab_id(task):
    request = json.loads(task["request"] or "null")
    return request.get("tab_id") if isinstance(request, dict) else None


def start_backtest_task(
    stocks, date, market, *, configuration=None, previous_task_id=None, tab_id=None, account=None,
    start_date=None,
):
    """Reserve a run for the owning account, then for the global worker pool.

    The per-account ceiling comes from the shared task quota, so it also counts the
    account's AI analysis jobs and cannot be widened by opening another browser,
    device or tab. ``tab_id`` only keeps a single tab from losing track of its own
    run, and ``global_backtest_concurrency`` protects the server itself.
    ``start_date`` (optional ISO date) bounds the backtest window's first bar;
    ``date`` remains the end date. Omit ``start_date`` for the full available range.
    """
    request = {"arguments": [stocks, date, market], "configuration": configuration,
               "tab_id": tab_id, "start_date": start_date}
    payload = json.dumps(request, allow_nan=False)
    limits = get_task_limits()
    _prepare_storage()
    task_id = uuid4().hex
    quota = ChatState() if account else None
    reserved = False
    process = None
    try:
        if quota is not None:
            claim = quota.reserve_task(
                account, task_id, "backtest", limit=limits["per_account_concurrency"],
            )
            if not claim["reserved"]:
                return None
            reserved = True

        with closing(_connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            _ensure_tasks_table(db)
            active = _active_tasks(db)

            def tab_busy(task):
                if tab_id is None or _request_tab_id(task) != tab_id:
                    return False
                # A tab belongs to one account, so it can only block that account's
                # own runs. Without an account the tab id is the only owner we have.
                return account is None or task["account"] == account

            if len(active) >= limits["global_backtest_concurrency"] or any(
                task["id"] == previous_task_id or tab_busy(task)
                for task in active
            ):
                return None

            for expired in db.execute(
                "SELECT id FROM tasks WHERE finished_at < ?", (time() - _RESULT_TTL,)
            ).fetchall():
                expired_id = expired["id"]
                try:
                    (_TASK_DIR / f"{expired_id}.pkl").unlink(missing_ok=True)
                    (_TASK_DIR / f"{expired_id}.tmp").unlink(missing_ok=True)
                    (_TASK_DIR / f"{expired_id}.progress.json").unlink(missing_ok=True)
                    (_TASK_DIR / f"{expired_id}.progress.tmp").unlink(missing_ok=True)
                    log_dir = backtest_log_dir(expired_id)
                    if log_dir.exists():
                        shutil.rmtree(log_dir)
                except OSError:
                    continue
                db.execute("DELETE FROM tasks WHERE id=?", (expired_id,))

            process = subprocess.Popen(
                [sys.executable, "-m", "finance.dashreport.backtest_tasks", task_id],
                stdin=subprocess.DEVNULL,
            )
            db.execute(
                """
                INSERT INTO tasks (id, status, pid, process_started, request, account)
                VALUES (?, 'running', ?, ?, ?, ?)
                """,
                (
                    task_id,
                    process.pid,
                    psutil.Process(process.pid).create_time(),
                    payload,
                    account,
                ),
            )
    finally:
        if reserved and process is None:
            # A refusal or a failed spawn must not strand the account's slot.
            quota.release_task(task_id)
        if process is not None:
            Thread(target=process.wait, name="backtest-reaper", daemon=True).start()
    return task_id


def backtest_capacity_detail(account=None):
    """Report which ceiling a refused submission hit, for user-facing wording."""
    limits = get_task_limits()
    detail = {
        "per_account": limits["per_account_concurrency"],
        "global_backtest": limits["global_backtest_concurrency"],
        "account_active": 0,
        "pool_active": 0,
        "tasks": [],
    }
    if account:
        try:
            state = ChatState()
            detail["account_active"] = state.active_task_count(account)
            detail["tasks"] = state.list_active_tasks(account)
        except (sqlite3.Error, OSError, PermissionError):
            # Capacity wording must never block a submission.
            LOG.warning("Could not read the task quota for capacity details", exc_info=True)
    if _DB.is_file():
        _prepare_storage()
        with closing(_connect()) as db, db:
            _ensure_tasks_table(db)
            detail["pool_active"] = len(_active_tasks(db))
    return detail


def get_backtest_task(task_id):
    """Return an owned task's status and load a completed result on demand."""
    if not isinstance(task_id, str) or not _TASK_ID.fullmatch(task_id):
        return {}
    if not _DB.is_file():
        return {}
    _prepare_storage()

    with closing(_connect()) as db, db:
        task = db.execute("SELECT * FROM tasks WHERE id=?", (task_id,)).fetchone()
        if task is None:
            return {}
        if task["finished_at"] is not None and task["finished_at"] < time() - _RESULT_TTL:
            return {}
        if task["status"] == "running" and not _process_is_running(task):
            _record_lost_worker(db, task_id)
            task = db.execute("SELECT * FROM tasks WHERE id=?", (task_id,)).fetchone()

    if task["status"] == "done":
        try:
            with (_TASK_DIR / f"{task_id}.pkl").open("rb") as result:
                value = pickle.load(result)
                return {"status": "done", "result": {**value, "run_id": task_id}}
        except (OSError, EOFError, pickle.UnpicklingError, ImportError):
            return {"status": "failed", "error": "The saved backtest result could not be read."}
    state = {"status": task["status"], "error": task["error"]}
    if task["status"] == "running":
        try:
            state["progress"] = json.loads(
                (_TASK_DIR / f"{task_id}.progress.json").read_text(encoding="utf-8")
            )
        except FileNotFoundError:
            pass
    return state


async def stream_backtest(task_id):
    from finance.utility.task_stream import stream_state

    if not isinstance(task_id, str) or not _TASK_ID.fullmatch(task_id) or not _DB.is_file():
        yield {}
        return
    filenames = {_DB.name, f"{_DB.name}-wal", f"{task_id}.progress.json"}
    async for state in stream_state(
        _TASK_DIR, partial(get_backtest_task, task_id),
        active={"running"}, matches=lambda path: Path(path).name in filenames,
    ):
        yield state


def _run_worker(task_id):
    _prepare_storage()
    with closing(_connect()) as db, db:
        # The launcher holds this lock until the job reservation is committed.
        db.execute("BEGIN IMMEDIATE")
        task = db.execute(
            "SELECT request FROM tasks WHERE id=? AND pid=? AND status='running'",
            (task_id, os.getpid()),
        ).fetchone()
    if task is None:
        return

    status = "done"
    error = None
    temporary = _TASK_DIR / f"{task_id}.tmp"
    progress_enabled = True

    def report_progress(message):
        nonlocal progress_enabled
        if not progress_enabled:
            return
        pending = _TASK_DIR / f"{task_id}.progress.tmp"
        try:
            pending.write_text(json.dumps(message, ensure_ascii=False), encoding="utf-8")
            pending.replace(_TASK_DIR / f"{task_id}.progress.json")
        except OSError as exc:
            # Progress is observational. A failed snapshot must not abort the run.
            progress_enabled = False
            print(f"Could not publish backtest progress: {exc}", file=sys.stderr)

    try:
        request = json.loads(task["request"])
        # Earlier requests store just the original positional arguments.
        configuration = request.get("configuration") if isinstance(request, dict) else None
        arguments = request["arguments"] if isinstance(request, dict) else request
        start_date = request.get("start_date") if isinstance(request, dict) else None
        log_dir = backtest_log_dir(task_id)
        log_dir.mkdir(mode=0o700, exist_ok=True)
        scope = nullcontext()
        if configuration:
            from finance.utility.toolkit import use_config_snapshot

            scope = use_config_snapshot(configuration["snapshot"])

        with scope:
            from finance.dashreport.pages.backtest_page import run_bt_task

            outcome = run_bt_task(*arguments, on_progress=report_progress, log_dir=log_dir,
                                  start_date=start_date)
        if configuration:
            outcome.update(
                parameter_overrides=configuration["parameter_overrides"],
                base_config_revision=configuration["base_config_revision"],
            )
        with temporary.open("wb") as result:
            pickle.dump(outcome, result)
        temporary.replace(_TASK_DIR / f"{task_id}.pkl")
    except Exception as exc:
        temporary.unlink(missing_ok=True)
        status = "failed"
        error = str(exc) or type(exc).__name__
        import traceback

        traceback.print_exc()

    with closing(_connect()) as db, db:
        db.execute(
            """
            UPDATE tasks SET status=?, error=?, finished_at=?, request=NULL
            WHERE id=? AND status='running'
            """,
            (status, error, time(), task_id),
        )

    # Free the account's shared slot the moment this worker is done so a follow-up
    # submission does not wait for the quota TTL. The quota is best-effort: losing
    # this write must not turn a finished backtest into a failure.
    try:
        ChatState().release_task(task_id)
    except (sqlite3.Error, OSError, PermissionError):
        LOG.warning("Could not release the task quota for %s", task_id, exc_info=True)


if __name__ == "__main__":
    if len(sys.argv) != 2 or not _TASK_ID.fullmatch(sys.argv[1]):
        raise SystemExit("A valid backtest task ID is required.")
    _run_worker(sys.argv[1])
