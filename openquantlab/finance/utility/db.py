"""One shared SQLite connection policy for the account, chat, quota and task databases."""

import sqlite3
from pathlib import Path


BUSY_TIMEOUT_MS = 3000


def open_database(path, *, timeout=3.0, durable=True, must_exist=False):
    """Open *path* with the pragmas that make cross-process writes survivable.

    The Dash service, the MCP service and every backtest worker open these
    databases from different processes, so a bare ``sqlite3.connect`` is not
    enough:

    * ``journal_mode=WAL`` lets readers run while a writer is committing. The
      setting is persistent (stored in the database header), so the first
      successful call is enough for every later connection.
    * ``busy_timeout`` is mandatory beside it. Without a wait a second writer
      gets ``database is locked`` immediately instead of retrying.
    * ``synchronous`` stays ``FULL`` for rows that cannot be rebuilt (accounts,
      submission receipts, task reservations). Expiring chat state uses
      ``NORMAL``, where an OS crash costs at most a recent cache write.

    WAL requires shared-memory support, so a network or FUSE mount falls back
    to the rollback journal instead of refusing to start.
    """
    if must_exist:
        connection = sqlite3.connect(f"{Path(path).absolute().as_uri()}?mode=rw", uri=True, timeout=timeout)
    else:
        connection = sqlite3.connect(str(path), timeout=timeout)
    connection.row_factory = sqlite3.Row
    # sqlite3's timeout argument already sets busy_timeout; state it explicitly so
    # the value survives any later reconfiguration of the connection.
    connection.execute(f"PRAGMA busy_timeout = {int(timeout * 1000)}")
    try:
        connection.execute("PRAGMA journal_mode = WAL")
        connection.execute("PRAGMA synchronous = FULL" if durable else "PRAGMA synchronous = NORMAL")
    except sqlite3.Error:
        connection.execute("PRAGMA journal_mode = DELETE")
        connection.execute("PRAGMA synchronous = FULL")
    return connection
