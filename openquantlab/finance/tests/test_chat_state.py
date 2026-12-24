from contextlib import closing
import json
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
from threading import Barrier, Thread
from time import time as clock
import unittest
from unittest.mock import patch

from finance.dashreport.chat_context import ConversationStore
from finance.dashreport.chat_state import ChatState
from finance.utility.db import BUSY_TIMEOUT_MS, open_database


class ChatStatePersistenceTest(unittest.TestCase):
    def setUp(self):
        self.temporary = TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.entered = patch(
            "finance.dashreport.chat_state.database_path",
            return_value=self.root / "accounts.sqlite3",
        )
        self.entered.start()
        self.addCleanup(self.entered.stop)
        self.store = ChatState()

    def test_legacy_and_missing_field_conversation_payloads_restore(self):
        old_payload = {
            "instrument_set": {
                "market": "us",
                "terms": ["NVIDIA"],
                "symbols": ["NVDA"],
                "id": "a" * 32,
            },
            "listed_group_ids": ["a" * 32],
        }
        self.store.save_conversation("owner", "tab", old_payload, ttl=60)
        restored_payload = self.store.load_conversation("owner", "tab")
        restored = ConversationStore._deserialize(restored_payload)
        self.assertEqual(restored.instrument_set.symbols, ("NVDA",))
        self.assertEqual(restored.listed_group(1).market, "us")

    def test_corrupt_and_unsupported_conversation_payloads_degrade_cleanly(self):
        with closing(sqlite3.connect(self.store.path)) as connection, connection:
            connection.execute(
                "INSERT INTO conversations (owner, conversation_id, payload, expires_at) VALUES (?, ?, ?, ?)",
                ("owner", "corrupt", "{not-json", 9999999999),
            )
            connection.execute(
                "INSERT INTO conversations (owner, conversation_id, payload, expires_at) VALUES (?, ?, ?, ?)",
                ("owner", "future", json.dumps({"schema_version": 99, "data": {}}), 9999999999),
            )
        self.assertIsNone(self.store.load_conversation("owner", "corrupt"))
        self.assertIsNone(self.store.load_conversation("owner", "future"))
        restored = ConversationStore._deserialize({"schema_version": 1, "results": {"bad": {}}})
        self.assertEqual(restored.results, {})

    def test_conversation_payloads_are_versioned_and_capacity_is_enforced(self):
        for index in range(4):
            self.store.save_conversation(
                "owner", f"tab-{index}", {"listed_group_ids": []}, ttl=60, limit=2,
            )
        with closing(sqlite3.connect(self.store.path)) as connection, connection:
            payload = connection.execute(
                "SELECT payload FROM conversations WHERE owner = ? LIMIT 1", ("owner",),
            ).fetchone()[0]
            count = connection.execute(
                "SELECT count(*) FROM conversations WHERE owner = ?", ("owner",),
            ).fetchone()[0]
        self.assertEqual(json.loads(payload)["schema_version"], 1)
        self.assertLessEqual(count, 2)

    def test_capacity_cleanup_uses_bounded_batches_until_within_limit(self):
        expires_at = clock() + 10
        with closing(sqlite3.connect(self.store.path)) as connection, connection:
            connection.executemany(
                "INSERT INTO conversations (owner, conversation_id, payload, expires_at) VALUES (?, ?, ?, ?)",
                [("owner", f"old-{index}", "{}", expires_at) for index in range(140)],
            )
            connection.executemany(
                """INSERT INTO artifacts (owner, artifact_id, kind, payload, observed_at, expires_at)
                   VALUES (?, ?, ?, ?, ?, ?)""",
                [("owner", f"old-{index}", "query_result", "{}", index, expires_at) for index in range(140)],
            )
        self.store.save_conversation("owner", "new", {}, ttl=60, limit=3)
        self.store.save_artifact(
            "owner", "new", "query_result", {}, observed_at=141, ttl=60, limit=3,
        )
        with closing(sqlite3.connect(self.store.path)) as connection, connection:
            conversations = connection.execute(
                "SELECT count(*) FROM conversations WHERE owner = ?", ("owner",),
            ).fetchone()[0]
            artifacts = connection.execute(
                "SELECT count(*) FROM artifacts WHERE owner = ?", ("owner",),
            ).fetchone()[0]
        self.assertEqual(conversations, 3)
        self.assertEqual(artifacts, 3)

    def test_artifact_records_are_generic_ttl_scoped_and_capacity_bounded(self):
        with patch("finance.dashreport.chat_state.time", return_value=100):
            for index in range(3):
                self.store.save_artifact(
                    "owner", f"artifact-{index}", "query_result", {"value": index},
                    observed_at=index, ttl=10, limit=2,
                )
        with patch("finance.dashreport.chat_state.time", return_value=105):
            artifacts = self.store.list_artifacts("owner")
        self.assertEqual([item.id for item in artifacts], ["artifact-2", "artifact-1"])
        with patch("finance.dashreport.chat_state.time", return_value=105):
            self.assertEqual(self.store.load_artifact("owner", "artifact-2").payload, {"value": 2})
        with patch("finance.dashreport.chat_state.time", return_value=111):
            self.assertEqual(self.store.list_artifacts("owner"), [])

    def test_chat_state_database_waits_for_the_write_lock_instead_of_failing(self):
        with self.store._connect() as connection:
            self.assertEqual(connection.execute("PRAGMA journal_mode").fetchone()[0].lower(), "wal")
            self.assertEqual(connection.execute("PRAGMA busy_timeout").fetchone()[0], BUSY_TIMEOUT_MS)
            # Chat state is rebuildable, so it trades durability for write throughput.
            self.assertEqual(connection.execute("PRAGMA synchronous").fetchone()[0], 1)

    def test_durable_databases_keep_full_synchronous(self):
        with closing(open_database(self.root / "durable.sqlite3")) as connection:
            self.assertEqual(connection.execute("PRAGMA journal_mode").fetchone()[0].lower(), "wal")
            self.assertEqual(connection.execute("PRAGMA synchronous").fetchone()[0], 2)

    def test_concurrent_writers_from_separate_connections_all_commit(self):
        # The Dash process, the MCP process and every backtest worker reach these
        # databases from different processes at the same time.
        errors = []

        def write(owner):
            try:
                for step in range(20):
                    self.store.save_artifact(
                        owner, f"artifact-{step}", "query_result", {"value": step},
                        observed_at=step, ttl=60, limit=5,
                    )
            except Exception as exc:
                errors.append(exc)

        writers = [Thread(target=write, args=(f"owner-{index}",)) for index in range(4)]
        for writer in writers:
            writer.start()
        for writer in writers:
            writer.join(timeout=120)
        self.assertEqual(errors, [])
        with self.store._connect() as connection:
            owners = connection.execute("SELECT count(DISTINCT owner) FROM artifacts").fetchone()[0]
        self.assertEqual(owners, 4)

    def test_account_task_quota_is_shared_bounded_and_releasable(self):
        self.assertTrue(self.store.reserve_task("acct-a", "task-1", "backtest", limit=2)["reserved"])
        self.assertTrue(self.store.reserve_task("acct-a", "task-2", "analysis", limit=2)["reserved"])
        refused = self.store.reserve_task("acct-a", "task-3", "analysis", limit=2)
        self.assertFalse(refused["reserved"])
        self.assertEqual((refused["active"], refused["limit"]), (2, 2))
        self.assertEqual({item["task_id"] for item in refused["tasks"]}, {"task-1", "task-2"})
        # A different account keeps its own ceiling, and a resubmitted task reuses
        # the slot it already holds instead of consuming a second one.
        self.assertTrue(self.store.reserve_task("acct-b", "task-4", "backtest", limit=2)["reserved"])
        self.assertTrue(self.store.reserve_task("acct-a", "task-1", "backtest", limit=2)["reserved"])
        self.assertEqual(self.store.active_task_count("acct-a"), 2)
        self.assertEqual(self.store.active_task_count("acct-b"), 1)
        self.assertEqual(
            [item["kind"] for item in self.store.list_active_tasks("acct-a")], ["backtest", "analysis"],
        )
        self.assertTrue(self.store.release_task("task-1"))
        self.assertTrue(self.store.reserve_task("acct-a", "task-5", "analysis", limit=2)["reserved"])
        self.assertEqual(self.store.active_task_count("acct-a"), 2)
        self.assertFalse(self.store.release_task("task-1"))

    def test_account_task_quota_recovers_a_stranded_slot(self):
        # A worker killed by an OOM must not hold the account hostage forever.
        with patch("finance.dashreport.chat_state.time", return_value=1000):
            self.assertTrue(self.store.reserve_task("acct-a", "crashed", "backtest", limit=1, ttl=60)["reserved"])
            self.assertFalse(self.store.reserve_task("acct-a", "queued", "backtest", limit=1)["reserved"])
        with patch("finance.dashreport.chat_state.time", return_value=1061):
            self.assertEqual(self.store.active_task_count("acct-a"), 0)
            self.assertTrue(self.store.reserve_task("acct-a", "queued", "backtest", limit=1)["reserved"])

    def test_concurrent_reservations_never_exceed_the_account_ceiling(self):
        # Dash and MCP can submit for the same account in the same instant.
        barrier = Barrier(5, timeout=30)
        reserved = []

        def claim(index):
            barrier.wait()
            reserved.append(self.store.reserve_task("acct-a", f"task-{index}", "backtest", limit=2)["reserved"])

        writers = [Thread(target=claim, args=(index,)) for index in range(5)]
        for writer in writers:
            writer.start()
        for writer in writers:
            writer.join(timeout=90)
        self.assertEqual(len(reserved), 5)
        self.assertEqual(reserved.count(True), 2)
        self.assertEqual(self.store.active_task_count("acct-a"), 2)


if __name__ == "__main__":
    unittest.main()
